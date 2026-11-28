#!/usr/bin/env python3
"""dsh-monitor-agent — сбор состояния Linux-хоста и отправка на коллектор.

Только стандартная библиотека: на целевом сервере нечего ставить через pip.

Инженерные решения, которые важны на парке в сотни хостов:
  * у хоста есть стабильный `host_id` из /etc/machine-id — hostname меняется при
    переезде и не может служить ключом;
  * веб-проверки идут параллельно с жёстким общим бюджетом, иначе один зависший
    сайт съедает весь цикл и метрики начинают отставать;
  * тяжёлый journalctl за сессиями кешируется на TTL, а не запускается каждые 60 с;
  * интервал с джиттером ±15% — после падения коллектора парк не бьёт по нему
    синхронной волной;
  * очередь при недоступности коллектора пишется атомарно (tmp + rename), иначе
    обрыв питания оставляет половину строки и портит весь файл;
  * открытый http:// допустим только для localhost — иначе токен и метрики уходят
    в сеть незашифрованными, и агент падает на старте с понятной ошибкой.

Запуск:   python3 agent.py --config /etc/dsh-monitor/agent.json
Проверка: python3 agent.py --config ... --once --dry-run
Тест:     python3 agent.py --simulate --dry-run
"""

from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import hashlib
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

VERSION = "1.8.1"
SPOOL_LIMIT = 500
WEB_WORKERS = 8
WEB_BUDGET_S = 25.0
ACCESS_TTL_S = 60.0
LOOPBACK = {"127.0.0.1", "::1", "localhost"}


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


def stable_host_id(hostname: str) -> str:
    """machine-id переживает смену hostname; иначе — детерминированный хеш."""
    machine = read("/etc/machine-id").strip() or read("/var/lib/dbus/machine-id").strip()
    if machine:
        return machine
    return "h-" + hashlib.sha256(hostname.encode()).hexdigest()[:24]


def boot_id() -> str:
    return read("/proc/sys/kernel/random/boot_id").strip()


# ------------------------------------------------------------------- host metrics
def cpu_times(stat_text: str | None = None) -> tuple[int, int]:
    """(busy, total) в тиках; busy = total - idle - iowait."""
    text = stat_text if stat_text is not None else read("/proc/stat")
    first = text.splitlines()[0] if text else ""
    parts = [int(x) for x in first.split()[1:] if x.isdigit()]
    if len(parts) < 4:
        return 0, 0
    idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
    total = sum(parts)
    return total - idle, total


def net_totals(text: str | None = None) -> tuple[int, int]:
    rx = tx = 0
    source = text if text is not None else read("/proc/net/dev")
    for line in source.splitlines()[2:]:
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
    out = []
    for mnt in mounts or ["/"]:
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
    for name in watched or []:
        raw = run(["systemctl", "show", name, "-p", "ActiveState", "-p", "SubState",
                   "-p", "NRestarts"], timeout=5)
        fields = {line.split("=", 1)[0]: line.split("=", 1)[1]
                  for line in raw.splitlines() if "=" in line}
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


def tls_days(host: str, port: int = 443, timeout: float = 6.0, ca_file: str | None = None) -> int | None:
    ctx = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                cert = tls.getpeercert()
                if not cert or "notAfter" not in cert:
                    return None
                return int((ssl.cert_time_to_seconds(cert["notAfter"]) - time.time()) // 86400)
    except (OSError, ssl.SSLError, ValueError):
        return None


def check_one(target: dict, timeout: float = 8.0, ca_file: str | None = None) -> dict:
    url = str(target.get("url", "")).strip()
    expect_status = int(target.get("expect_status", 200))
    expect_text = str(target.get("expect_text", ""))
    started = time.monotonic()
    entry = {"url": url, "ok": False, "status": None, "ms": None, "error": "", "tls_days": None}
    try:
        ctx = ssl.create_default_context(cafile=ca_file) if (ca_file and url.startswith("https")) else None
        req = urllib.request.Request(url, headers={"User-Agent": f"dsh-monitor/{VERSION}"})
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx)) if ctx else None
        fetch = opener.open if opener else urllib.request.urlopen
        with fetch(req, timeout=timeout) as resp:
            body = resp.read(65536).decode("utf-8", "replace")
            entry["status"] = resp.status
            entry["ms"] = int((time.monotonic() - started) * 1000)
            entry["ok"] = resp.status == expect_status and (not expect_text or expect_text in body)
            if not entry["ok"]:
                entry["error"] = (f"status {resp.status} != {expect_status}"
                                  if not expect_text else "ожидаемый текст не найден")
    except urllib.error.HTTPError as exc:
        # 4xx/5xx приходит исключением: ожидаемый код (например 401 за basic-auth)
        # — это нормальное состояние сайта, а не сбой проверки.
        entry["status"] = exc.code
        entry["ms"] = int((time.monotonic() - started) * 1000)
        body = ""
        try:
            body = exc.read(65536).decode("utf-8", "replace")
        except (OSError, ValueError):
            pass
        entry["ok"] = exc.code == expect_status and (not expect_text or expect_text in body)
        if not entry["ok"]:
            entry["error"] = (f"HTTP {exc.code}"
                              if not expect_text else "ожидаемый текст не найден")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        entry["ms"] = int((time.monotonic() - started) * 1000)
        entry["error"] = str(getattr(exc, "reason", exc))[:200]
    if url.startswith("https://"):
        host = urllib.parse.urlsplit(url).hostname or ""
        if host:
            entry["tls_days"] = tls_days(host, timeout=timeout, ca_file=ca_file)
    return entry


def web_checks(targets: list[dict], timeout: float = 8.0, ca_file: str | None = None,
               budget: float = WEB_BUDGET_S) -> list[dict]:
    """Параллельно, с общим бюджетом: зависший сайт не должен тормозить цикл."""
    if not targets:
        return []
    deadline = time.monotonic() + budget
    results: dict[int, dict] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(WEB_WORKERS, len(targets))) as pool:
        futures = {pool.submit(check_one, t, timeout, ca_file): i for i, t in enumerate(targets)}
        for future, index in futures.items():
            try:
                results[index] = future.result(timeout=max(0.1, deadline - time.monotonic()))
            except (concurrent.futures.TimeoutError, Exception) as exc:  # noqa: BLE001
                results[index] = {"url": str(targets[index].get("url", "")), "ok": False,
                                  "status": None, "ms": None,
                                  "error": f"бюджет проверок исчерпан ({type(exc).__name__})",
                                  "tls_days": None}
    return [results[i] for i in range(len(targets))]


def sessions() -> dict:
    active = []
    for line in run(["who", "-u"], timeout=5).splitlines():
        cols = line.split()
        if len(cols) >= 6:
            active.append({"user": cols[0], "tty": cols[1], "since": f"{cols[2]} {cols[3]}",
                           "from": cols[5], "pid": cols[6] if len(cols) > 6 else ""})
    pattern = re.compile(r"Failed password|Invalid user|authentication failure", re.I)
    journal = run(["journalctl", "-u", "ssh", "-u", "sshd", "--since", "-24 hours",
                   "-o", "cat", "--no-pager"], timeout=15)
    source = journal
    if not source.strip():
        for path in ("/var/log/auth.log", "/var/log/secure"):
            source += read(path)[-2_000_000:]
    return {"active": active, "active_count": len(active), "failed_24h": len(pattern.findall(source))}


def host_info() -> dict:
    os_release = {}
    for line in read("/etc/os-release").splitlines():
        key, _, value = line.partition("=")
        if key and value:
            os_release[key] = value.strip().strip('"')
    hostname = socket.gethostname()
    uptime_s = int(float((read("/proc/uptime", "0").split() or ["0"])[0] or 0))
    return {
        "id": stable_host_id(hostname),
        "hostname": hostname,
        "kernel": platform.release(),
        "os": os_release.get("PRETTY_NAME", platform.platform()),
        "arch": platform.machine(),
        "uptime_s": uptime_s,
        "boot": datetime.fromtimestamp(time.time() - uptime_s, timezone.utc)
                        .replace(microsecond=0).isoformat(),
        "boot_id": boot_id(),
        "agent_version": VERSION,
    }


def parse_du(text: str) -> list[dict]:
    """Разбирает вывод `du -x -d1 -B1`: строки вида «<байты>\t<путь>»."""
    entries: list[dict] = []
    for line in text.splitlines():
        size, _, path = line.partition("\t")
        size = size.strip()
        path = path.strip()
        if not path or not size.isdigit():
            continue
        entries.append({"path": path, "bytes": int(size)})
    entries.sort(key=lambda e: e["bytes"], reverse=True)
    return entries


def parse_journal(text: str) -> int | None:
    match = re.search(r"take up\s+([\d.,]+)\s*([KMGTP]?)", text or "", re.I)
    if not match:
        return None
    value = float(match.group(1).replace(",", "."))
    scale = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4, "P": 1024**5}
    return int(value * scale.get(match.group(2).upper(), 1))


def parse_find_sizes(text: str) -> list[dict]:
    """Разбирает `find -printf '%s\\t%p\\n'`."""
    files: list[dict] = []
    for line in text.splitlines():
        size, _, path = line.partition("\t")
        if size.strip().isdigit() and path.strip():
            files.append({"path": path.strip(), "bytes": int(size.strip())})
    files.sort(key=lambda e: e["bytes"], reverse=True)
    return files


def parse_docker_df(text: str) -> list[dict]:
    """Строки `docker system df`: TYPE TOTAL ACTIVE SIZE RECLAIMABLE."""
    rows: list[dict] = []
    for line in (text or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4 or parts[0] == "TYPE":
            continue
        rows.append({"type": parts[0], "total": parts[1], "active": parts[2],
                     "size": parts[3], "reclaimable": " ".join(parts[4:-1]) if len(parts) > 5 else ""})
    return rows


def disk_analysis(config: dict, runner=run) -> dict:
    """Снимок занятого места: du по верхним каталогам, крупные файлы, журнал, docker.

    Запускается редко (интервал в конфиге): du по корню — тяжёлая операция.
    Без root часть каталогов не читается — это штатно, в ответе ставится partial.
    """
    cfg = config.get("disk_analysis") or {}
    paths = cfg.get("paths") or ["/"]
    use_sudo = bool(cfg.get("use_sudo", False))
    top = int(cfg.get("top", 12))
    prefix = ["sudo", "-n"] if use_sudo else []

    result: dict = {"at": now_iso(), "use_sudo": use_sudo, "paths": {},
                    "largest_files": [], "journal_bytes": None, "docker": [], "partial": False}

    for path in paths:
        text = runner(prefix + ["du", "-x", "-d", "1", "-B1", path], timeout=120)
        entries = parse_du(text)[:top]
        result["paths"][path] = entries
        if not entries:
            result["partial"] = True

    if cfg.get("largest_files", True):
        # Именно du, а не find: find через sudo даёт -exec и фактически root.
        # du только читает и умеет порог -t, что нам и нужно.
        threshold = str(cfg.get("largest_threshold", "200M"))
        root_path = str(cfg.get("largest_path", "/"))
        text = runner(prefix + ["du", "-x", "-a", "-B1", "-t", threshold, root_path], timeout=180)
        result["largest_files"] = parse_du(text)[: int(cfg.get("largest_count", 10))]

    result["journal_bytes"] = parse_journal(runner(prefix + ["journalctl", "--disk-usage"], timeout=20))

    docker_available = cfg.get("docker")
    if docker_available is None:
        docker_available = bool(shutil.which("docker"))
    if docker_available:
        result["docker"] = parse_docker_df(runner(["docker", "system", "df"], timeout=20))

    return result


# ------------------------------------------------------------------------ collect
class Collector:
    def __init__(self, config: dict):
        self.config = config
        self.prev_cpu = cpu_times()
        self.prev_net = net_totals()
        self.prev_at = time.monotonic()
        self._access: tuple[float, dict] | None = None
        self._analysis_path = Path(config.get("analysis_cache")
                                   or Path(config.get("spool", "/var/lib/dsh-monitor/queue.jsonl")).parent
                                   / "disk-analysis.json")

    def disk_analysis(self) -> dict | None:
        """Анализ занятого места с TTL: du по корню дорого гонять каждую минуту."""
        cfg = self.config.get("disk_analysis") or {}
        if cfg.get("enabled", False) is False:
            return None
        ttl = float(cfg.get("interval_hours", 6)) * 3600
        cached: dict | None = None
        try:
            cached = json.loads(self._analysis_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = None
        if cached:
            try:
                stamp = datetime.fromisoformat(str(cached.get("at")).replace("Z", "+00:00"))
                if (datetime.now(timezone.utc) - stamp).total_seconds() < ttl:
                    return cached
            except (TypeError, ValueError):
                pass
        # защита от параллельных циклов и от зависшего du: анализ только один раз
        if getattr(self, "_analysis_running", False):
            return cached
        self._analysis_running = True
        try:
            fresh = disk_analysis(self.config)
            self._analysis_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._analysis_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(fresh, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._analysis_path)
            return fresh
        except OSError:
            return cached
        finally:
            self._analysis_running = False

    def access(self) -> dict:
        if not self.config.get("collect_access", True):
            return {}
        # journalctl на большом логе стоит секунды — держим результат TTL
        if self._access and time.monotonic() - self._access[0] < ACCESS_TTL_S:
            return self._access[1]
        value = sessions()
        self._access = (time.monotonic(), value)
        return value

    def snapshot(self) -> dict:
        cfg = self.config
        stat_text = read("/proc/stat")
        net_text = read("/proc/net/dev")
        busy, total = cpu_times(stat_text)
        rx, tx = net_totals(net_text)
        now = time.monotonic()
        elapsed = max(0.001, now - self.prev_at)

        busy_delta = max(0, busy - self.prev_cpu[0])
        total_delta = max(0, total - self.prev_cpu[1])
        rx_delta = max(0, rx - self.prev_net[0])
        tx_delta = max(0, tx - self.prev_net[1])
        self.prev_cpu, self.prev_net, self.prev_at = (busy, total), (rx, tx), now

        services_cfg = cfg.get("services") or {}
        host = host_info()
        return {
            "schema": 1,
            "host_id": host["id"],
            "sent_at": now_iso(),
            "host": host,
            "cpu": {
                "used_pct": round(busy_delta / total_delta * 100, 1) if total_delta else None,
                "cores": os.cpu_count() or 0,
            },
            "load": loadavg(),
            "memory": mem_info(),
            "disks": disks(cfg.get("disks")),
            "network": {"rx_bytes": rx, "tx_bytes": tx,
                        "rx_bps": int(rx_delta / elapsed), "tx_bps": int(tx_delta / elapsed)},
            "services": services(services_cfg.get("watch"), services_cfg.get("include_failed", True)),
            "web": web_checks(cfg.get("web") or [], float(cfg.get("web_timeout", 8)),
                              cfg.get("ca_file")),
            "access": self.access(),
            "disk_analysis": self.disk_analysis(),
            "tags": cfg.get("tags", []),
        }


def simulated_snapshot() -> dict:
    return {
        "schema": 1, "host_id": "sim-machine-id", "sent_at": now_iso(),
        "host": {"id": "sim-machine-id", "hostname": "simulated-host", "kernel": "6.8.0-sim",
                 "os": "Ubuntu 24.04 (sim)", "arch": "x86_64", "uptime_s": 86400,
                 "boot": now_iso(), "boot_id": "sim-boot", "agent_version": VERSION},
        "cpu": {"used_pct": 23.4, "cores": 4},
        "load": {"1m": 0.5, "5m": 0.4, "15m": 0.3, "procs": "1/100"},
        "memory": {"total_bytes": 8 << 30, "used_bytes": 3 << 30, "used_pct": 37.5, "swap_used_pct": 0.0},
        "disks": [{"mount": "/", "total_bytes": 50 << 30, "used_bytes": 20 << 30, "used_pct": 40.0}],
        "network": {"rx_bytes": 1234567, "tx_bytes": 765432, "rx_bps": 1200, "tx_bps": 800},
        "services": {"total": 2, "failed": 1, "items": [
            {"name": "nginx.service", "active": "active", "sub": "running", "restarts": 0},
            {"name": "cron.service", "active": "failed", "sub": "failed", "restarts": 3}]},
        "web": [{"url": "https://example.com", "ok": True, "status": 200, "ms": 120,
                 "error": "", "tls_days": 60}],
        "access": {"active": [{"user": "root", "tty": "pts/0", "since": "10:00",
                               "from": "1.2.3.4", "pid": "42"}],
                   "active_count": 1, "failed_24h": 7},
        "tags": ["simulated"],
    }


# -------------------------------------------------------------------------- send
def is_loopback_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in LOOPBACK


def validate_config(config: dict) -> dict:
    url = str(config.get("url", "")).strip()
    if not url:
        raise SystemExit("config: поле url обязательно (адрес коллектора)")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise SystemExit(f"config: url должен быть http(s), получено {parts.scheme!r}")
    if parts.scheme == "http" and not is_loopback_url(url):
        raise SystemExit(
            "config: по http:// вне localhost отправлять нельзя — токен и метрики уйдут "
            "открытым текстом. Используйте https:// или туннель/VPN."
        )
    config["interval"] = max(10, int(config.get("interval", 60)))
    config.setdefault("timeout", 10)
    config.setdefault("gzip", True)
    return config


def post(config: dict, payload: dict, timeout: float) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode()
    headers = {"Content-Type": "application/json", "User-Agent": f"dsh-monitor/{VERSION}"}
    if config.get("token"):
        headers["Authorization"] = f"Bearer {config['token']}"
    if config.get("gzip", True):
        body = gzip.compress(body)
        headers["Content-Encoding"] = "gzip"
    ctx = None
    if config["url"].startswith("https") and config.get("ca_file"):
        ctx = ssl.create_default_context(cafile=config["ca_file"])
    req = urllib.request.Request(config["url"], data=body, headers=headers, method="POST")
    with (urllib.request.urlopen(req, timeout=timeout, context=ctx) if ctx
          else urllib.request.urlopen(req, timeout=timeout)) as resp:
        if resp.status >= 300:
            raise OSError(f"collector answered {resp.status}")


def spool_path(config: dict) -> Path:
    return Path(config.get("spool", "/var/lib/dsh-monitor/queue.jsonl"))


def spool_append(config: dict, payload: dict) -> None:
    path = spool_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    lines.append(json.dumps(payload, separators=(",", ":")))
    lines = lines[-SPOOL_LIMIT:]
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, path)  # атомарно: обрыв питания не оставит половину строки


def spool_flush(config: dict) -> int:
    path = spool_path(config)
    if not path.exists():
        return 0
    sent, remaining = 0, []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            post(config, json.loads(line), float(config.get("timeout", 10)))
            sent += 1
        except (OSError, ValueError):
            remaining.append(line)
    if remaining:
        tmp = path.with_suffix(".tmp")
        tmp.write_text("\n".join(remaining) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    else:
        path.unlink(missing_ok=True)
    return sent


def load_config(path: str, require_url: bool = True) -> dict:
    """Читает конфиг. Для --disk-probe url не нужен: режим не ходит в сеть.

    utf-8-sig: конфиг могли сохранить в Windows-редакторе с BOM.
    """
    with open(path, "r", encoding="utf-8-sig") as fh:
        config = json.load(fh)
    if require_url:
        return validate_config(config)
    config.setdefault("interval", 60)
    config.setdefault("timeout", 10)
    config.setdefault("gzip", True)
    return config


def write_analysis_file(config: dict, path: Path) -> dict:
    """Считает анализ и атомарно пишет его в файл (для отдельного root-таймера)."""
    analysis = disk_analysis(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(analysis, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return analysis


def main() -> int:
    ap = argparse.ArgumentParser(description="dsh-monitor-agent")
    ap.add_argument("--config", default="/etc/dsh-monitor/agent.json")
    ap.add_argument("--once", action="store_true", help="один цикл и выход")
    ap.add_argument("--dry-run", action="store_true", help="не отправлять, напечатать JSON")
    ap.add_argument("--simulate", action="store_true", help="payload без /proc (для тестов)")
    ap.add_argument("--disk-probe", action="store_true",
                    help="только анализ диска (запускается root-таймером, без сети)")
    ap.add_argument("--version", action="version", version=VERSION)
    args = ap.parse_args()

    if args.disk_probe:
        if args.simulate:
            config = {"disk_analysis": {"enabled": True, "paths": ["/"], "use_sudo": False}}
        else:
            config = load_config(args.config, require_url=False)
        # DSH_ANALYSIS_CACHE перебивает всё: так CI и root-таймер указывают файл явно
        override = os.environ.get("DSH_ANALYSIS_CACHE")
        cache = Path(override or config.get("analysis_cache")
                     or (Path(config.get("spool", "/var/lib/dsh-monitor/queue.jsonl")).parent
                         / "disk-analysis.json"))
        analysis = write_analysis_file(config, cache)
        print(json.dumps({"written": str(cache), "at": analysis["at"],
                          "paths": len(analysis["paths"]),
                          "files": len(analysis["largest_files"]),
                          "partial": analysis["partial"]}, ensure_ascii=False))
        return 0

    if args.simulate:
        config = {"url": "http://127.0.0.1:18080/ingest", "token": "", "interval": 60,
                  "timeout": 5, "gzip": True}
    else:
        config = load_config(args.config)
    collector = Collector(config)

    def cycle() -> None:
        payload = simulated_snapshot() if args.simulate else collector.snapshot()
        if args.dry_run:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return
        try:
            post(config, payload, float(config["timeout"]))
            spool_flush(config)
        except (OSError, urllib.error.URLError) as exc:
            print(f"collector unavailable ({exc}); снимок в очередь", file=sys.stderr)
            spool_append(config, payload)

    if args.once or args.dry_run:
        cycle()
        return 0
    while True:
        started = time.monotonic()
        cycle()
        # джиттер ±15%: парк не бьёт в коллектор синхронной волной после простоя
        wait = float(config["interval"]) * random.uniform(0.85, 1.15) - (time.monotonic() - started)
        time.sleep(max(1.0, wait))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
