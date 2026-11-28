#!/usr/bin/env python3
"""dsh-monitor-agent — сбор состояния Linux-хоста и отправка на коллектор.

Только стандартная библиотека: на целевом сервере нечего устанавливать через pip.
Собирает: нагрузку, CPU/RAM/диск/сеть, состояние служб systemd, проверки сайтов
(код ответа, задержка, срок TLS), активные сессии и неудачные SSH-входы, аптайм.

Отправка: POST JSON на коллектор с Bearer-токеном. Если коллектор недоступен —
снимок складывается в локальную очередь (JSONL) и уходит позже, поэтому падение
сети на хосте не теряет данные.

Запуск:   python3 agent.py --config /etc/dsh-monitor/agent.json
Проверка: python3 agent.py --config ... --once --dry-run   (собрать и показать)
Симуляция: python3 agent.py --simulate                      (payload без /proc)
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import platform
import random
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

VERSION = "1.0.0"
SPOOL_LIMIT = 500


# --------------------------------------------------------------------------- util
def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def read(path: str, default: str = "") -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return default


def run(cmd: list[str], timeout: float = 10.0) -> str:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return (out.stdout or "") + (out.stderr or "")
    except (OSError, subprocess.SubprocessError):
        return ""


# ------------------------------------------------------------------- host metrics
def cpu_times() -> tuple[int, int]:
    """(busy, total) в тиках из /proc/stat; busy = total - idle - iowait."""
    line = read("/proc/stat").splitlines()[0] if read("/proc/stat") else ""
    parts = [int(x) for x in line.split()[1:] if x.isdigit()]
    if len(parts) < 4:
        return 0, 0
    idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
    total = sum(parts)
    return total - idle, total


def net_totals() -> tuple[int, int]:
    rx = tx = 0
    for line in read("/proc/net/dev").splitlines()[2:]:
        if ":" not in line:
            continue
        iface, data = line.split(":", 1)
        if iface.strip() == "lo":
            continue
        cols = data.split()
        if len(cols) >= 9:
            rx += int(cols[0])
            tx += int(cols[8])
    return rx, tx


def mem_info() -> dict:
    info: dict[str, int] = {}
    for line in read("/proc/meminfo").splitlines():
        key, _, rest = line.partition(":")
        if rest:
            num = rest.strip().split()[0]
            if num.isdigit():
                info[key] = int(num) * 1024
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    swap_total = info.get("SwapTotal", 0)
    swap_free = info.get("SwapFree", 0)
    return {
        "total_bytes": total,
        "used_bytes": max(0, total - avail),
        "used_pct": round((total - avail) / total * 100, 1) if total else 0.0,
        "swap_used_pct": round((swap_total - swap_free) / swap_total * 100, 1) if swap_total else 0.0,
    }


def disks(mounts: list[str] | None = None) -> list[dict]:
    targets = mounts or ["/"]
    out = []
    for mnt in targets:
        try:
            usage = shutil.disk_usage(mnt)
        except OSError:
            continue
        out.append({
            "mount": mnt,
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "used_pct": round(usage.used / usage.total * 100, 1) if usage.total else 0.0,
        })
    return out


def loadavg() -> dict:
    parts = read("/proc/loadavg").split()
    return {
        "1m": float(parts[0]) if parts else 0.0,
        "5m": float(parts[1]) if len(parts) > 1 else 0.0,
        "15m": float(parts[2]) if len(parts) > 2 else 0.0,
        "procs": parts[3] if len(parts) > 3 else "",
    }


def services(watched: list[str] | None, include_failed: bool = True) -> dict:
    """Состояние служб: явный список из конфига + все упавшие."""
    result: list[dict] = []
    if watched:
        for name in watched:
            raw = run(["systemctl", "show", name, "-p", "ActiveState", "-p", "SubState",
                       "-p", "NRestarts", "-p", "ActiveEnterTimestampMonotonic"], timeout=5)
            fields = dict(
                line.split("=", 1) for line in raw.splitlines() if "=" in line
            )
            result.append({
                "name": name,
                "active": fields.get("ActiveState", "unknown"),
                "sub": fields.get("SubState", ""),
                "restarts": int(fields.get("NRestarts", "0") or 0),
            })
    if include_failed:
        raw = run(["systemctl", "list-units", "--state=failed", "--type=service",
                   "--no-legend", "--plain", "--no-pager"], timeout=8)
        known = {s["name"] for s in result}
        for line in raw.splitlines():
            name = line.split()[0] if line.split() else ""
            if name and name not in known:
                result.append({"name": name, "active": "failed", "sub": "failed", "restarts": 0})
    return {
        "total": len(result),
        "failed": sum(1 for s in result if s["active"] == "failed"),
        "items": result,
    }


def tls_days(host: str, port: int = 443, timeout: float = 6.0) -> int | None:
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                cert = tls.getpeercert()
                if not cert or "notAfter" not in cert:
                    return None
                expires = ssl.cert_time_to_seconds(cert["notAfter"])
                return int((expires - time.time()) // 86400)
    except (OSError, ssl.SSLError, ValueError):
        return None


def web_checks(targets: list[dict], timeout: float = 8.0) -> list[dict]:
    """HTTP(S)-проверки: код, задержка, ожидаемый код/подстрока, срок сертификата."""
    out = []
    for target in targets:
        url = str(target.get("url", "")).strip()
        if not url:
            continue
        expect_status = int(target.get("expect_status", 200))
        expect_text = target.get("expect_text", "")
        started = time.monotonic()
        entry = {"url": url, "ok": False, "status": None, "ms": None, "error": "",
                 "tls_days": None}
        try:
            req = urllib.request.Request(url, headers={"User-Agent": f"dsh-monitor/{VERSION}"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read(65536).decode("utf-8", "replace")
                entry["status"] = resp.status
                entry["ms"] = int((time.monotonic() - started) * 1000)
                entry["ok"] = resp.status == expect_status and (not expect_text or expect_text in body)
                if not entry["ok"] and not expect_text:
                    entry["error"] = f"status {resp.status} != {expect_status}"
                elif not entry["ok"]:
                    entry["error"] = "ожидаемый текст не найден"
        except urllib.error.HTTPError as exc:
            entry["status"] = exc.code
            entry["ms"] = int((time.monotonic() - started) * 1000)
            entry["error"] = f"HTTP {exc.code}"
        except (urllib.error.URLError, OSError, ValueError) as exc:
            entry["ms"] = int((time.monotonic() - started) * 1000)
            entry["error"] = str(getattr(exc, "reason", exc))[:200]
        if url.startswith("https://"):
            host = urllib.parse.urlsplit(url).hostname or ""
            if host:
                entry["tls_days"] = tls_days(host, timeout=timeout)
        out.append(entry)
    return out


def sessions() -> dict:
    """Активные сессии (who -u) и неудачные SSH-входы за окно."""
    active = []
    for line in run(["who", "-u"], timeout=5).splitlines():
        cols = line.split()
        if len(cols) >= 6:
            active.append({"user": cols[0], "tty": cols[1], "since": f"{cols[2]} {cols[3]}",
                           "from": cols[5], "pid": cols[6] if len(cols) > 6 else ""})
    failed = 0
    pattern = re.compile(r"Failed password|Invalid user|authentication failure", re.I)
    journal = run(["journalctl", "-u", "ssh", "-u", "sshd", "--since", "-24 hours",
                   "-o", "cat", "--no-pager"], timeout=15)
    source = journal
    if not source.strip():
        for path in ("/var/log/auth.log", "/var/log/secure"):
            source += read(path)[-2_000_000:]
    failed = len(pattern.findall(source))
    return {"active": active, "active_count": len(active), "failed_24h": failed}


def host_info() -> dict:
    os_release = {}
    for line in read("/etc/os-release").splitlines():
        key, _, value = line.partition("=")
        if key and value:
            os_release[key] = value.strip().strip('"')
    return {
        "hostname": socket.gethostname(),
        "kernel": platform.release(),
        "os": os_release.get("PRETTY_NAME", platform.platform()),
        "arch": platform.machine(),
        "uptime_s": int(float(read("/proc/uptime", "0").split()[0] or 0)),
        "boot": datetime.fromtimestamp(
            time.time() - float(read("/proc/uptime", "0").split()[0] or 0), timezone.utc
        ).replace(microsecond=0).isoformat(),
        "agent_version": VERSION,
    }


# ------------------------------------------------------------------------ collect
class Collector:
    """Считает дельты между опросами, чтобы CPU и сеть были осмысленными."""

    def __init__(self, config: dict):
        self.config = config
        self.prev_cpu = cpu_times()
        self.prev_net = net_totals()
        self.prev_at = time.monotonic()

    def snapshot(self) -> dict:
        cfg = self.config
        busy, total = cpu_times()
        rx, tx = net_totals()
        now = time.monotonic()
        elapsed = max(0.001, now - self.prev_at)

        busy_delta = busy - self.prev_cpu[0]
        total_delta = total - self.prev_cpu[1]
        rx_delta = max(0, rx - self.prev_net[0])
        tx_delta = max(0, tx - self.prev_net[1])
        self.prev_cpu, self.prev_net, self.prev_at = (busy, total), (rx, tx), now

        services_cfg = cfg.get("services", {})
        return {
            "schema": 1,
            "sent_at": now_iso(),
            "host": host_info(),
            "cpu": {
                "used_pct": round(busy_delta / total_delta * 100, 1) if total_delta else 0.0,
                "cores": os.cpu_count() or 0,
            },
            "load": loadavg(),
            "memory": mem_info(),
            "disks": disks(cfg.get("disks")),
            "network": {
                "rx_bytes": rx,
                "tx_bytes": tx,
                "rx_bps": int(rx_delta / elapsed),
                "tx_bps": int(tx_delta / elapsed),
            },
            "services": services(services_cfg.get("watch"), services_cfg.get("include_failed", True)),
            "web": web_checks(cfg.get("web", [])),
            "access": sessions() if cfg.get("collect_access", True) else {},
            "tags": cfg.get("tags", []),
        }


def simulated_snapshot() -> dict:
    return {
        "schema": 1,
        "sent_at": now_iso(),
        "host": {"hostname": "simulated-host", "kernel": "6.8.0-sim", "os": "Ubuntu 24.04 (sim)",
                 "arch": "x86_64", "uptime_s": 86400, "boot": now_iso(), "agent_version": VERSION},
        "cpu": {"used_pct": round(random.uniform(1, 90), 1), "cores": 4},
        "load": {"1m": 0.5, "5m": 0.4, "15m": 0.3, "procs": "1/100"},
        "memory": {"total_bytes": 8 << 30, "used_bytes": 3 << 30, "used_pct": 37.5, "swap_used_pct": 0.0},
        "disks": [{"mount": "/", "total_bytes": 50 << 30, "used_bytes": 20 << 30, "used_pct": 40.0}],
        "network": {"rx_bytes": 1234567, "tx_bytes": 765432, "rx_bps": 1200, "tx_bps": 800},
        "services": {"total": 2, "failed": 1, "items": [
            {"name": "nginx.service", "active": "active", "sub": "running", "restarts": 0},
            {"name": "cron.service", "active": "failed", "sub": "failed", "restarts": 3},
        ]},
        "web": [{"url": "https://example.com", "ok": True, "status": 200, "ms": 120,
                 "error": "", "tls_days": 60}],
        "access": {"active": [{"user": "root", "tty": "pts/0", "since": "10:00", "from": "1.2.3.4", "pid": "42"}],
                   "active_count": 1, "failed_24h": 7},
        "tags": ["simulated"],
    }


# -------------------------------------------------------------------------- send
def post(url: str, token: str, payload: dict, timeout: float, compress: bool) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode()
    headers = {"Content-Type": "application/json", "User-Agent": f"dsh-monitor/{VERSION}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if compress:
        body = gzip.compress(body)
        headers["Content-Encoding"] = "gzip"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status >= 300:
            raise OSError(f"collector answered {resp.status}")


def spool_path(config: dict) -> Path:
    return Path(config.get("spool", "/var/lib/dsh-monitor/queue.jsonl"))


def spool_append(config: dict, payload: dict) -> None:
    path = spool_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, separators=(",", ":")) + "\n")
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) > SPOOL_LIMIT:
        path.write_text("\n".join(lines[-SPOOL_LIMIT:]) + "\n", encoding="utf-8")


def spool_flush(config: dict) -> int:
    """Отправить накопленное. Возвращает число успешно отправленных снимков."""
    path = spool_path(config)
    if not path.exists():
        return 0
    sent = 0
    remaining = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            post(config["url"], config.get("token", ""), json.loads(line),
                 float(config.get("timeout", 10)), bool(config.get("gzip", True)))
            sent += 1
        except (OSError, ValueError, urllib.error.URLError):
            remaining.append(line)
    if remaining:
        path.write_text("\n".join(remaining) + "\n", encoding="utf-8")
    else:
        path.unlink(missing_ok=True)
    return sent


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        config = json.load(fh)
    if not config.get("url"):
        raise SystemExit("config: поле url обязательно (адрес коллектора)")
    config.setdefault("interval", 60)
    config.setdefault("timeout", 10)
    config.setdefault("gzip", True)
    return config


def main() -> int:
    ap = argparse.ArgumentParser(description="dsh-monitor-agent")
    ap.add_argument("--config", default="/etc/dsh-monitor/agent.json")
    ap.add_argument("--once", action="store_true", help="один цикл и выход")
    ap.add_argument("--dry-run", action="store_true", help="не отправлять, напечатать JSON")
    ap.add_argument("--simulate", action="store_true", help="payload без /proc (для тестов)")
    ap.add_argument("--version", action="version", version=VERSION)
    args = ap.parse_args()

    config = load_config(args.config) if not args.simulate else {
        "url": "http://127.0.0.1:18080/ingest", "token": "", "interval": 60, "timeout": 5, "gzip": True,
    }
    collector = Collector(config)

    def cycle() -> None:
        payload = simulated_snapshot() if args.simulate else collector.snapshot()
        if args.dry_run:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return
        try:
            post(config["url"], config.get("token", ""), payload,
                 float(config["timeout"]), bool(config["gzip"]))
            spool_flush(config)
        except (OSError, urllib.error.URLError) as exc:
            print(f"collector unavailable ({exc}); спрятал снимок в очередь", file=sys.stderr)
            spool_append(config, payload)

    if args.once or args.dry_run:
        cycle()
        return 0
    while True:
        cycle()
        time.sleep(float(config["interval"]))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
