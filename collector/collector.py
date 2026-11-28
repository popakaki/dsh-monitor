#!/usr/bin/env python3
"""dsh-monitor-collector — приём снимков, хранение, сайт и SSH-доступ.

Только стандартная библиотека. Данные:
    <data>/<host>/<YYYY-MM-DD>.jsonl   снимки агента
    <data>/keys/<host>.key             приватные SSH-ключи (0600)
    <data>/keys.json                   реестр: пользователь, адрес, порт
    <data>/audit.jsonl                 журнал SSH-команд

Безопасность, которая здесь не «на будущее», а включена:
  * сравнение токена постоянным временем (hmac.compare_digest) — нет утечки по таймингу;
  * без токена коллектор не поднимется на не-loopback адресе (fail closed);
  * state-changing запросы требуют Content-Type: application/json и совпадающий
    Origin — это отсекает CSRF-формы с чужого сайта, где cookie уйдёт автоматически;
  * ограничение попыток: 10 неудачных авторизаций с IP за минуту → 429;
  * заголовки CSP/X-Frame-Options/nosniff/Referrer-Policy на каждой странице;
  * cookie HttpOnly + SameSite=Strict (+ Secure за https);
  * снимки принимаются только с известным полем host и валидной схемой.

Маршруты: /ingest, /, /host/<h>, /host/<h>/ssh, /keys, /metrics, /healthz,
/api/hosts, /api/hosts/<h>, /api/hosts/<h>/history?hours=N, /api/keys,
/api/ssh/<h>/run, /api/audit?limit=N
"""

from __future__ import annotations

import argparse
import gzip
import hmac
import json
import os
import re
import shlex
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import pages
import terminal
import ssh as sshmod
import actions

VERSION = "1.8.1"
SAFE_HOST = re.compile(r"[^A-Za-z0-9._-]+")
COOKIE_NAME = "dsh_mon_token"
LOOPBACK_BINDS = {"127.0.0.1", "::1", "localhost"}
AUTH_WINDOW_S = 60
AUTH_MAX_FAILS = 10
DAY_FILE = re.compile(r"^\d{4}-\d{2}-\d{2}\.jsonl$")

LATEST: dict[str, dict] = {}
LATEST_AT: dict[str, float] = {}
HOST_IDS: dict[str, str] = {}
FAILS: dict[str, list[float]] = {}
LOCK = threading.Lock()


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def safe_host(name: str) -> str:
    return SAFE_HOST.sub("_", str(name or "unknown"))[:120]


def store(data_dir: Path, payload: dict) -> str:
    host = safe_host((payload.get("host") or {}).get("hostname"))
    host_id = str(payload.get("host_id") or (payload.get("host") or {}).get("id") or "")
    payload.setdefault("received_at", now_iso())
    path = data_dir / host / f"{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    with path.open("a", encoding="utf-8") as fh:  # o_append: одна запись = один write
        fh.write(line + "\n")
    with LOCK:
        previous = HOST_IDS.get(host)
        if host_id and previous and previous != host_id:
            payload["id_conflict"] = {"was": previous, "now": host_id}
        if host_id:
            HOST_IDS[host] = host_id
        LATEST[host] = payload
        LATEST_AT[host] = time.monotonic()
    return host


def known_hosts(data_dir: Path) -> list[str]:
    return sorted(p.name for p in data_dir.iterdir()
                  if p.is_dir() and p.name not in {"keys"}) if data_dir.is_dir() else []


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
                    payload = json.loads(line)
                except ValueError:
                    continue
                with LOCK:
                    LATEST.setdefault(host, payload)
                return payload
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


def prune(data_dir: Path, keep_days: int) -> int:
    """Ротация: удаляет дневные файлы старше keep_days. Возвращает число файлов."""
    if keep_days <= 0:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).date()
    removed = 0
    for folder in data_dir.iterdir():
        if not folder.is_dir() or folder.name == "keys":
            continue
        for path in folder.iterdir():
            if not DAY_FILE.match(path.name):
                continue
            try:
                day = datetime.strptime(path.name[:10], "%Y-%m-%d").date()
            except ValueError:
                continue
            if day < cutoff:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
    # аудит тоже не должен расти вечно
    audit_log = data_dir / "audit.jsonl"
    if audit_log.exists() and audit_log.stat().st_size > 64 * 1024 * 1024:
        lines = audit_log.read_text(encoding="utf-8", errors="replace").splitlines()[-200_000:]
        audit_log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return removed


def prometheus(hosts: list[dict], stale_seconds: float) -> str:
    def label(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"')

    out = ["# HELP dsh_monitor_age_seconds Возраст последнего снимка",
           "# TYPE dsh_monitor_age_seconds gauge",
           "# HELP dsh_monitor_cpu_pct Загрузка CPU", "# TYPE dsh_monitor_cpu_pct gauge",
           "# HELP dsh_monitor_mem_pct Занятая память", "# TYPE dsh_monitor_mem_pct gauge",
           "# HELP dsh_monitor_disk_pct Занятость диска", "# TYPE dsh_monitor_disk_pct gauge",
           "# HELP dsh_monitor_services_failed Упавшие службы", "# TYPE dsh_monitor_services_failed gauge",
           "# HELP dsh_monitor_web_ok Успешность проверки сайта", "# TYPE dsh_monitor_web_ok gauge",
           "# HELP dsh_monitor_ssh_failed_24h Неудачные SSH за 24 ч", "# TYPE dsh_monitor_ssh_failed_24h counter"]
    for item in hosts:
        host, snap = item["host"], item["snapshot"]
        name = label(host)
        stamp = snap.get("received_at") or snap.get("sent_at")
        try:
            when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - when).total_seconds()
        except ValueError:
            age = 0.0
        out.append(f'dsh_monitor_age_seconds{{host="{name}"}} {age:.0f}')
        out.append(f'dsh_monitor_up{{host="{name}"}} {1 if age <= stale_seconds else 0}')
        cpu = (snap.get("cpu") or {}).get("used_pct")
        if cpu is not None:
            out.append(f'dsh_monitor_cpu_pct{{host="{name}"}} {cpu}')
        out.append(f'dsh_monitor_mem_pct{{host="{name}"}} {(snap.get("memory") or {}).get("used_pct", 0)}')
        for disk in snap.get("disks") or []:
            out.append(f'dsh_monitor_disk_pct{{host="{name}",mount="{label(str(disk.get("mount")))}"}} '
                       f'{disk.get("used_pct", 0)}')
        out.append(f'dsh_monitor_services_failed{{host="{name}"}} '
                   f'{(snap.get("services") or {}).get("failed", 0)}')
        out.append(f'dsh_monitor_ssh_failed_24h{{host="{name}"}} '
                   f'{(snap.get("access") or {}).get("failed_24h", 0)}')
        for web in snap.get("web") or []:
            url = label(str(web.get("url")))
            out.append(f'dsh_monitor_web_ok{{host="{name}",url="{url}"}} {1 if web.get("ok") else 0}')
            if web.get("ms") is not None:
                out.append(f'dsh_monitor_web_ms{{host="{name}",url="{url}"}} {web["ms"]}')
            if web.get("tls_days") is not None:
                out.append(f'dsh_monitor_tls_days{{host="{name}",url="{url}"}} {web["tls_days"]}')
    return "\n".join(out) + "\n"


class Handler(BaseHTTPRequestHandler):
    server_version = f"dsh-monitor/{VERSION}"
    # HTTP/1.1 обязателен: браузер отвергает WebSocket-handshake, если сервер
    # отвечает «HTTP/1.0 101». Все ответы отправляем с Content-Length.
    protocol_version = "HTTP/1.1"
    data_dir: Path
    token: str
    stale_seconds: float
    refresh_seconds: float
    keep_days: int
    simulate_ssh: bool = False
    assets_dir: Path = Path("assets")
    terminal_command: list[str] | None = None

    def log_message(self, fmt: str, *args) -> None:
        pass

    # ------------------------------------------------------------------ helpers
    def _client_ip(self) -> str:
        return self.client_address[0] if self.client_address else "?"

    def _limited(self) -> bool:
        now = time.monotonic()
        with LOCK:
            history = [t for t in FAILS.get(self._client_ip(), []) if now - t < AUTH_WINDOW_S]
            FAILS[self._client_ip()] = history
            return len(history) >= AUTH_MAX_FAILS

    def _note_failure(self) -> None:
        with LOCK:
            FAILS.setdefault(self._client_ip(), []).append(time.monotonic())

    def _token_from_request(self) -> str:
        header = self.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            return header[7:].strip()
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE_NAME:
                return value.strip()
        query = parse_qs(urlsplit(self.path).query)
        return (query.get("token") or [""])[0]

    def _authorized(self) -> bool:
        if not self.token:
            return True
        # Сначала проверяем сам токен: иначе чужие неудачные попытки с того же IP
        # (NAT, общий прокси) заблокировали бы владельца — это DoS на себя.
        if hmac.compare_digest(self._token_from_request(), self.token):
            with LOCK:
                FAILS.pop(self._client_ip(), None)
            return True
        if self._limited():
            return False
        self._note_failure()
        return False

    def _same_origin(self) -> bool:
        """Origin/Referer, если присланы, обязаны совпадать с Host: защита от CSRF."""
        for header in ("Origin", "Referer"):
            value = self.headers.get(header)
            if not value:
                continue
            host = urlsplit(value).netloc
            if host and host != self.headers.get("Host"):
                return False
        return True

    def _is_json_request(self) -> bool:
        return (self.headers.get("Content-Type") or "").split(";")[0].strip() == "application/json"

    def _send(self, status: int, body: bytes, ctype: str, headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                         "script-src 'self' 'unsafe-inline'; connect-src 'self' ws: wss:; frame-ancestors 'self'")
        if self.headers.get("X-Forwarded-Proto", "").lower() == "https":
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _html(self, status: int, markup: str, headers: dict | None = None) -> None:
        self._send(status, markup.encode(), "text/html; charset=utf-8", headers)

    def _json(self, status: int, payload, headers: dict | None = None) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode(),
                   "application/json; charset=utf-8", headers)

    def _read_body(self, limit: int = 512 * 1024) -> bytes | None:
        if (self.headers.get("Content-Length") or "").strip() in ("", "0"):
            return None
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

    def _deny_page(self, status: int = 401) -> None:
        retry = {"Retry-After": str(AUTH_WINDOW_S)} if status == 429 else None
        self._html(status, pages.page("доступ", f"""
<h1>{'Слишком много попыток' if status == 429 else 'Нужен токен'}</h1>
<p>{'Подождите минуту и обновите страницу.' if status == 429 else
     'Откройте страницу с параметром <code>?token=ВАШ_ТОКЕН</code> один раз — коллектор запомнит его в cookie.'}</p>
"""), retry)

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
            if not isinstance(payload, dict) or not isinstance(payload.get("host"), dict) \
                    or payload.get("schema") != 1:
                return self._json(400, {"error": "unsupported payload"})
            return self._json(200, {"ok": True, "host": store(self.data_dir, payload)})

        # ниже — только из своей страницы: cookie + JSON + тот же Origin
        if not self._authorized():
            return self._deny_page(429 if self._limited() else 401) \
                if not self._is_json_request() else self._json(401, {"error": "unauthorized"})
        if not self._same_origin():
            return self._json(403, {"error": "cross-origin rejected"})
        if not self._is_json_request():
            return self._json(415, {"error": "content-type must be application/json"})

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
            return self._json(200, sshmod.run_command(self.data_dir, host,
                                                       str(data.get("command", "")),
                                                       simulate=self.simulate_ssh))

        if path.startswith("/api/actions/") and path.endswith("/run"):
            host = safe_host(path[len("/api/actions/"):-len("/run")])
            raw = self._read_body()
            if raw is None:
                return self._json(400, {"error": "bad body"})
            try:
                data = json.loads(raw.decode("utf-8"))
            except ValueError:
                return self._json(400, {"error": "bad json"})
            snap = load_latest(self.data_dir, host) or {}
            sessions = (snap.get("access") or {}).get("active_count") or 0
            result = actions.run(self.data_dir, host,
                                 action=str(data.get("action", "")),
                                 unit=(str(data["unit"]) if data.get("unit") else None),
                                 confirm=str(data.get("confirm", "")),
                                 simulate=self.simulate_ssh,
                                 active_sessions=sessions)
            return self._json(200 if result.get("ok") else 400, result)

        return self._json(404, {"error": "not found"})

    # ------------------------------------------------------------------- DELETE
    def do_DELETE(self) -> None:
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if not self._authorized():
            return self._json(401, {"error": "unauthorized"})
        if not self._same_origin():
            return self._json(403, {"error": "cross-origin rejected"})
        if path.startswith("/api/keys/"):
            host = safe_host(path[len("/api/keys/"):])
            sshmod.audit(self.data_dir, {"event": "key.delete", "host": host, "actor": "token"})
            return self._json(200, {"ok": sshmod.remove_key(self.data_dir, host)})
        return self._json(404, {"error": "not found"})

    # ---------------------------------------------------------------------- GET
    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        path = parts.path.rstrip("/") or "/"
        query = parse_qs(parts.query)

        if path == "/healthz":
            return self._json(200, {"ok": True, "hosts": len(known_hosts(self.data_dir)),
                                    "version": VERSION, "at": now_iso(), "pid": os.getpid()})

        if path.startswith("/assets/"):
            name = path[len("/assets/"):]
            asset = self.assets_dir / name
            if name not in {"xterm.js", "xterm.css", "addon-fit.js"} or not asset.is_file():
                return self._html(404, pages.page("404", "<h1>Нет такого файла</h1>"))
            ctype = ("text/css; charset=utf-8" if name.endswith(".css")
                     else "text/javascript; charset=utf-8")
            return self._send(200, asset.read_bytes(), ctype,
                              {"Cache-Control": "public, max-age=86400"})
        if not self._authorized():
            return self._deny_page(429 if self._limited() else 401)

        extra_headers: dict[str, str] = {}
        if self.token and (query.get("token") or [""])[0] == self.token:
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "").lower() == "https" else ""
            extra_headers["Set-Cookie"] = (f"{COOKIE_NAME}={quote(self.token)}; Path=/; "
                                           f"HttpOnly; SameSite=Strict{secure}")

        if path == "/":
            return self._html(200, pages.summary_page(
                hosts_with_snapshots(self.data_dir), self.stale_seconds,
                int(self.refresh_seconds)), extra_headers)

        if path == "/keys":
            return self._html(200, pages.keys_page(sshmod.load_keys(self.data_dir),
                                                   actions.sudoers_snippet()), extra_headers)


        if path.startswith("/term/") and path.endswith("/ws"):
            host = safe_host(path[len("/term/"):-len("/ws")])
            if not self._authorized():
                return self._deny_page(429 if self._limited() else 401)
            terminal.serve(self, self.data_dir, host,
                           command_override=self.terminal_command)
            self.close_connection = True
            return

        if path == "/metrics":
            return self._send(200, prometheus(hosts_with_snapshots(self.data_dir),
                                              self.stale_seconds).encode(), "text/plain; version=0.0.4")

        if path.startswith("/host/"):
            rest = path[len("/host/"):]
            host, _, tail = rest.partition("/")
            host = safe_host(host)
            if tail == "term":
                return self._html(200, pages.terminal_page(host), extra_headers)
            if tail == "ssh":
                return self._html(200, pages.ssh_page(host, sshmod.target_of(self.data_dir, host)),
                                  extra_headers)
            if tail:
                return self._html(404, pages.page("404", "<h1>Нет такой страницы</h1>"))
            snap = load_latest(self.data_dir, host)
            if not snap:
                return self._html(404, pages.page("нет данных",
                                                  f"<h1>Нет данных по {pages.esc(host)}</h1>"))
            key_info = sshmod.target_of(self.data_dir, host)
            return self._html(200, pages.host_page(host, snap, load_history(self.data_dir, host, 24),
                                                   key_info is not None, key_info), extra_headers)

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
                    "host_id": snap.get("host_id"),
                    "received_at": snap.get("received_at"),
                    "cpu": (snap.get("cpu") or {}).get("used_pct"),
                    "memory": (snap.get("memory") or {}).get("used_pct"),
                    "failed_services": (snap.get("services") or {}).get("failed"),
                    "web_bad": sum(1 for w in snap.get("web") or [] if not w.get("ok")),
                    "ssh_key": sshmod.target_of(self.data_dir, item["host"]) is not None,
                    "id_conflict": "id_conflict" in snap,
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
            if tail == "disk":
                snap = load_latest(self.data_dir, host)
                if not snap:
                    return self._json(404, {"error": "unknown host"})
                analysis = snap.get("disk_analysis")
                if not analysis:
                    return self._json(404, {"error": "агент ещё не присылал анализ диска"})
                return self._json(200, analysis)
            if tail:
                return self._json(404, {"error": "not found"})
            snap = load_latest(self.data_dir, host)
            if not snap:
                return self._json(404, {"error": "unknown host"})
            return self._json(200, snap)

        return self._html(404, pages.page("404", "<h1>Нет такой страницы</h1>"))


def retention_loop(data_dir: Path, keep_days: int) -> None:
    while True:
        try:
            prune(data_dir, keep_days)
        except OSError:
            pass
        time.sleep(6 * 3600)


def main() -> int:
    ap = argparse.ArgumentParser(description="dsh-monitor-collector")
    ap.add_argument("--config", default="/etc/dsh-monitor/collector.json")
    ap.add_argument("--data")
    ap.add_argument("--port", type=int)
    ap.add_argument("--bind")
    ap.add_argument("--token")
    ap.add_argument("--simulate-ssh", action="store_true",
                    help="не вызывать ssh, отвечать как при успешной команде (тесты/демо)")
    ap.add_argument("--terminal-command",
                    help="переопределить команду терминала (тесты): вместо ssh запускать её")
    ap.add_argument("--version", action="version", version=VERSION)
    args = ap.parse_args()

    config: dict = {}
    if Path(args.config).exists():
        config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    data_dir = Path(args.data or config.get("data", "/var/lib/dsh-monitor/data"))
    port = args.port or int(config.get("port", 8443))
    token = args.token if args.token is not None else str(config.get("token", ""))
    bind = args.bind or config.get("bind", "127.0.0.1")
    keep_days = int(config.get("keep_days", 30))

    # fail closed: без токена наружу не выставляемся
    if not token and bind not in LOOPBACK_BINDS:
        raise SystemExit("отказ запуска: пустой token при bind=" + bind +
                         ". Задайте token в конфиге или слушайте 127.0.0.1 за прокси.")
    if token and len(token) < 16:
        print("предупреждение: токен короче 16 символов — сгенерируйте больше", flush=True)

    data_dir.mkdir(parents=True, exist_ok=True)
    Handler.data_dir = data_dir
    Handler.token = token
    Handler.stale_seconds = float(config.get("stale_seconds", 180))
    Handler.refresh_seconds = float(config.get("refresh_seconds", 15))
    Handler.keep_days = keep_days
    Handler.simulate_ssh = bool(args.simulate_ssh or config.get("simulate_ssh", False))
    Handler.assets_dir = Path(__file__).resolve().parent / "assets"
    if args.terminal_command:
        raw = args.terminal_command.strip()
        # JSON-список предпочтителен: shlex ломает windows-пути с обратными слэшами
        Handler.terminal_command = json.loads(raw) if raw.startswith("[") else shlex.split(raw)

    prune(data_dir, keep_days)
    threading.Thread(target=retention_loop, args=(data_dir, keep_days), daemon=True).start()

    server = ThreadingHTTPServer((bind, port), Handler)
    print(f"dsh-monitor-collector {VERSION} на {bind}:{port}, данные {data_dir}, "
          f"токен {'задан' if token else 'НЕ ЗАДАН (только loopback!)'}, "
          f"ключей: {len(sshmod.load_keys(data_dir))}, хранить {keep_days} дн", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
