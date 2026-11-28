#!/usr/bin/env python3
"""dsh-monitor-collector — приём снимков, хранение, сайт и SSH-доступ.

Только стандартная библиотека. Данные:
    <data>/<host>/<YYYY-MM-DD>.jsonl   снимки агента
    <data>/keys/<host>.key             приватные SSH-ключи (0600)
    <data>/keys.json                   реестр: пользователь, адрес, порт
    <data>/audit.jsonl                 журнал SSH-команд

Маршруты:
    POST /ingest                        снимок от агента (Bearer-токен)
    GET  /                              сводка по хостам
    GET  /host/<host>                   детали хоста + история
    GET  /host/<host>/ssh               консоль SSH (выполнение команд)
    GET  /keys                          управление ключами + журнал
    POST /api/keys                      добавить/заменить ключ
    DELETE /api/keys/<host>             удалить ключ
    POST /api/ssh/<host>/run            выполнить команду по ssh
    GET  /api/audit?limit=N             журнал
    GET  /api/hosts, /api/hosts/<host>, /api/hosts/<host>/history?hours=N
    GET  /healthz

Доступ: Bearer-токен в заголовке (API/агент) либо cookie, которая ставится при
открытии страницы с ?token=<токен>. Для продакшена держите коллектор за VPN или
reverse-proxy с нормальной аутентификацией: токен — один общий секрет.
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import pages
import ssh as sshmod

VERSION = "1.1.0"
SAFE_HOST = re.compile(r"[^A-Za-z0-9._-]+")
COOKIE_NAME = "dsh_mon_token"

LATEST: dict[str, dict] = {}
LOCK = threading.Lock()


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def safe_host(name: str) -> str:
    return SAFE_HOST.sub("_", str(name or "unknown"))


def day_file(data_dir: Path, host: str, when: datetime | None = None) -> Path:
    day = (when or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    return data_dir / host / f"{day}.jsonl"


def store(data_dir: Path, payload: dict) -> str:
    host = safe_host((payload.get("host") or {}).get("hostname"))
    payload.setdefault("received_at", now_iso())
    path = day_file(data_dir, host)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n")
    with LOCK:
        LATEST[host] = payload
    return host


def known_hosts(data_dir: Path) -> list[str]:
    return sorted(p.name for p in data_dir.iterdir() if p.is_dir()) if data_dir.is_dir() else []


def load_latest(data_dir: Path, host: str) -> dict | None:
    with LOCK:
        if host in LATEST:
            return LATEST[host]
    folder = data_dir / host
    if not folder.is_dir():
        return None
    for path in sorted(folder.glob("*.jsonl"), reverse=True):
        for line in reversed(path.read_text(encoding="utf-8", errors="replace").splitlines()):
            if line.strip():
                try:
                    return json.loads(line)
                except ValueError:
                    continue
    return None


def load_history(data_dir: Path, host: str, hours: float) -> list[dict]:
    horizon = datetime.now(timezone.utc) - timedelta(hours=hours)
    out: list[dict] = []
    folder = data_dir / host
    if not folder.is_dir():
        return out
    for path in sorted(folder.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            stamp = item.get("received_at") or item.get("sent_at")
            try:
                when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            except ValueError:
                continue
            if when >= horizon:
                out.append(item)
    return out


def hosts_with_snapshots(data_dir: Path) -> list[dict]:
    result = []
    for host in known_hosts(data_dir):
        snap = load_latest(data_dir, host)
        if snap:
            result.append({"host": host, "snapshot": snap})
    return result


class Handler(BaseHTTPRequestHandler):
    server_version = f"dsh-monitor/{VERSION}"
    data_dir: Path
    token: str
    stale_seconds: float
    refresh_seconds: float

    def log_message(self, fmt: str, *args) -> None:
        pass

    # ------------------------------------------------------------------ helpers
    def _token_from_request(self) -> str:
        header = self.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            return header[7:].strip()
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE_NAME:
                return value.strip()
        query = parse_qs(urlsplit(self.path).query)
        return (query.get("token") or [""])[0]

    def _authorized(self) -> bool:
        if not self.token:
            return True
        return self._token_from_request() == self.token

    def _send(self, status: int, body: bytes, ctype: str, headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _html(self, status: int, markup: str, headers: dict | None = None) -> None:
        self._send(status, markup.encode(), "text/html; charset=utf-8", headers)

    def _json(self, status: int, payload) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode(),
                   "application/json; charset=utf-8")

    def _read_body(self, limit: int = 512 * 1024) -> bytes | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length <= 0 or length > limit:
            return None
        raw = self.rfile.read(length)
        if (self.headers.get("Content-Encoding") or "").lower() == "gzip":
            try:
                raw = gzip.decompress(raw)
            except OSError:
                return None
        return raw

    def _deny_page(self) -> None:
        self._html(401, pages.page("нужен токен", """
<h1>Нужен токен</h1>
<p>Откройте страницу с параметром <code>?token=ВАШ_ТОКЕН</code> один раз — коллектор запомнит его в cookie.</p>
"""))

    # --------------------------------------------------------------------- POST
    def do_POST(self) -> None:
        path = urlsplit(self.path).path.rstrip("/") or "/"

        if path == "/ingest":
            if not self._authorized():
                return self._json(401, {"error": "unauthorized"})
            raw = self._read_body(4 * 1024 * 1024)
            if raw is None:
                return self._json(413, {"error": "payload size"})
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return self._json(400, {"error": "bad json"})
            if not isinstance(payload, dict) or not isinstance(payload.get("host"), dict):
                return self._json(400, {"error": "missing host"})
            return self._json(200, {"ok": True, "host": store(self.data_dir, payload)})

        if not self._authorized():
            return self._json(401, {"error": "unauthorized"})

        if path == "/api/keys":
            raw = self._read_body()
            if raw is None:
                return self._json(400, {"error": "bad body"})
            try:
                data = json.loads(raw.decode("utf-8"))
                entry = sshmod.add_key(
                    self.data_dir,
                    host=str(data.get("host", "")).strip(),
                    private_key=str(data.get("key", "")),
                    user=str(data.get("user") or "root"),
                    port=int(data.get("port") or 22),
                    address=str(data.get("address") or "").strip(),
                )
            except (ValueError, TypeError) as exc:
                return self._json(400, {"error": str(exc)})
            return self._json(200, {"ok": True, "host": safe_host(data.get("host", "")),
                                    "user": entry["user"], "address": entry["address"]})

        if path.startswith("/api/ssh/") and path.endswith("/run"):
            host = safe_host(path[len("/api/ssh/"):-len("/run")])
            raw = self._read_body()
            if raw is None:
                return self._json(400, {"error": "bad body"})
            try:
                data = json.loads(raw.decode("utf-8"))
            except ValueError:
                return self._json(400, {"error": "bad json"})
            result = sshmod.run_command(self.data_dir, host, str(data.get("command", "")))
            return self._json(200 if result.get("ok") else 200, result)

        return self._json(404, {"error": "not found"})

    # ------------------------------------------------------------------- DELETE
    def do_DELETE(self) -> None:
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if not self._authorized():
            return self._json(401, {"error": "unauthorized"})
        if path.startswith("/api/keys/"):
            host = safe_host(path[len("/api/keys/"):])
            return self._json(200, {"ok": sshmod.remove_key(self.data_dir, host)})
        return self._json(404, {"error": "not found"})

    # ---------------------------------------------------------------------- GET
    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        path = parts.path.rstrip("/") or "/"
        query = parse_qs(parts.query)

        if path == "/healthz":
            return self._json(200, {"ok": True, "hosts": len(known_hosts(self.data_dir)),
                                    "version": VERSION, "at": now_iso()})

        if not self._authorized():
            return self._deny_page()

        extra_headers = {}
        if self.token and (query.get("token") or [""])[0] == self.token:
            extra_headers["Set-Cookie"] = f"{COOKIE_NAME}={quote(self.token)}; Path=/; HttpOnly; SameSite=Lax"

        if path == "/":
            return self._html(200, pages.summary_page(
                hosts_with_snapshots(self.data_dir), self.stale_seconds,
                int(self.refresh_seconds)), extra_headers)

        if path == "/keys":
            return self._html(200, pages.keys_page(sshmod.load_keys(self.data_dir)), extra_headers)

        if path.startswith("/host/"):
            rest = path[len("/host/"):]
            host, _, tail = rest.partition("/")
            host = safe_host(host)
            if tail == "ssh":
                return self._html(200, pages.ssh_page(
                    host, sshmod.target_of(self.data_dir, host)), extra_headers)
            if tail:
                return self._html(404, pages.page("404", "<h1>Нет такой страницы</h1>"))
            snap = load_latest(self.data_dir, host)
            if not snap:
                return self._html(404, pages.page("нет данных", f"<h1>Нет данных по {pages.esc(host)}</h1>"))
            samples = load_history(self.data_dir, host, 24)
            return self._html(200, pages.host_page(
                host, snap, samples, sshmod.target_of(self.data_dir, host) is not None,
                sshmod.target_of(self.data_dir, host)), extra_headers)

        if path == "/api/audit":
            try:
                limit = max(1, min(500, int((query.get("limit") or ["50"])[0])))
            except ValueError:
                limit = 50
            log = self.data_dir / "audit.jsonl"
            events: list[dict] = []
            if log.exists():
                for line in log.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
                    try:
                        events.append(json.loads(line))
                    except ValueError:
                        continue
            return self._json(200, {"events": events})

        if path == "/api/keys":
            return self._json(200, {"keys": sshmod.load_keys(self.data_dir)})

        if path == "/api/hosts":
            result = []
            for item in hosts_with_snapshots(self.data_dir):
                snap = item["snapshot"]
                result.append({
                    "host": item["host"],
                    "received_at": snap.get("received_at"),
                    "cpu": (snap.get("cpu") or {}).get("used_pct"),
                    "memory": (snap.get("memory") or {}).get("used_pct"),
                    "failed_services": (snap.get("services") or {}).get("failed"),
                    "web_bad": sum(1 for w in snap.get("web") or [] if not w.get("ok")),
                    "ssh_key": sshmod.target_of(self.data_dir, item["host"]) is not None,
                })
            return self._json(200, {"hosts": result, "at": now_iso()})

        if path.startswith("/api/hosts/"):
            rest = path[len("/api/hosts/"):]
            host, _, tail = rest.partition("/")
            host = safe_host(host)
            if tail == "history":
                try:
                    hours = float((query.get("hours") or ["24"])[0])
                except ValueError:
                    return self._json(400, {"error": "hours"})
                return self._json(200, {"host": host, "hours": hours,
                                        "samples": load_history(self.data_dir, host, hours)})
            if tail:
                return self._json(404, {"error": "not found"})
            snap = load_latest(self.data_dir, host)
            if not snap:
                return self._json(404, {"error": "unknown host"})
            return self._json(200, snap)

        return self._html(404, pages.page("404", "<h1>Нет такой страницы</h1>"))


def main() -> int:
    ap = argparse.ArgumentParser(description="dsh-monitor-collector")
    ap.add_argument("--config", default="/etc/dsh-monitor/collector.json")
    ap.add_argument("--data")
    ap.add_argument("--port", type=int)
    ap.add_argument("--bind")
    ap.add_argument("--token")
    ap.add_argument("--version", action="version", version=VERSION)
    args = ap.parse_args()

    config: dict = {}
    if Path(args.config).exists():
        config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    data_dir = Path(args.data or config.get("data", "/var/lib/dsh-monitor/data"))
    port = args.port or int(config.get("port", 8443))
    token = args.token if args.token is not None else config.get("token", "")
    bind = args.bind or config.get("bind", "127.0.0.1")

    data_dir.mkdir(parents=True, exist_ok=True)
    Handler.data_dir = data_dir
    Handler.token = token
    Handler.stale_seconds = float(config.get("stale_seconds", 180))
    Handler.refresh_seconds = float(config.get("refresh_seconds", 15))

    server = ThreadingHTTPServer((bind, port), Handler)
    print(f"dsh-monitor-collector {VERSION} на {bind}:{port}, данные {data_dir}, "
          f"токен {'задан' if token else 'НЕ ЗАДАН (открытый доступ!)'}, "
          f"SSH-ключей: {len(sshmod.load_keys(data_dir))}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
