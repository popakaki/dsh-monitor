#!/usr/bin/env python3
"""SSH-слой коллектора: ключи на сервере, выполнения команд по ssh, аудит.

Модель безопасности (важно):
  * приватные ключи лежат ТОЛЬКО на коллекторе: <data>/keys/<host>.key, права 0600;
  * в браузер ключи никогда не отдаются — только имена хостов и результат команд;
  * каждая команда пишется в <data>/audit.jsonl (кто, что, когда, код возврата);
  * ssh запускается с BatchMode=yes и StrictHostKeyChecking=accept-new: без
    паролей и без интерактива, поэтому зависнуть на запросе ввода не может;
  * по умолчанию доступ только у владельца токена коллектора.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

SAFE = re.compile(r"[^A-Za-z0-9._-]+")
DEFAULT_TIMEOUT = 30


def keys_dir(data_dir: Path) -> Path:
    path = data_dir / "keys"
    path.mkdir(parents=True, exist_ok=True)
    return path


def registry_path(data_dir: Path) -> Path:
    return data_dir / "keys.json"


def load_keys(data_dir: Path) -> dict:
    path = registry_path(data_dir)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}


def save_keys(data_dir: Path, registry: dict) -> None:
    path = registry_path(data_dir)
    path.write_text(json.dumps(registry, indent=1, ensure_ascii=False), encoding="utf-8")
    os.chmod(path, 0o600)


def add_key(data_dir: Path, host: str, private_key: str, user: str = "root",
            port: int = 22, address: str = "") -> dict:
    """Сохранить ключ хоста. Открытый ключ в браузер отдавать не нужно, но вернём отпечаток."""
    key_name = SAFE.sub("_", host)
    target = keys_dir(data_dir) / f"{key_name}.key"
    if "PRIVATE KEY" not in private_key:
        raise ValueError("это не приватный ключ (нужен текст с BEGIN ... PRIVATE KEY)")
    target.write_text(private_key if private_key.endswith("\n") else private_key + "\n", encoding="utf-8")
    os.chmod(target, 0o600)
    registry = load_keys(data_dir)
    registry[key_name] = {"user": user, "port": int(port), "address": address or host,
                          "key": str(target), "added_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    save_keys(data_dir, registry)
    return registry[key_name]


def remove_key(data_dir: Path, host: str) -> bool:
    key_name = SAFE.sub("_", host)
    registry = load_keys(data_dir)
    entry = registry.pop(key_name, None)
    if not entry:
        return False
    try:
        Path(entry["key"]).unlink(missing_ok=True)
    except OSError:
        pass
    save_keys(data_dir, registry)
    return True


def target_of(data_dir: Path, host: str) -> dict | None:
    return load_keys(data_dir).get(SAFE.sub("_", host))


def audit(data_dir: Path, event: dict) -> None:
    event = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **event}
    try:
        with (data_dir / "audit.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        pass


def build_command(target: dict, command: str) -> list[str]:
    """Команда ssh. Remote-команда оборачивается в sh -lc, чтобы работали пайпы."""
    return [
        "ssh", "-i", target["key"], "-p", str(target["port"]),
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=15",
        f"{target['user']}@{target['address']}", "--",
        f"sh -lc {shlex.quote(command)}",
    ]


def run_command(data_dir: Path, host: str, command: str, timeout: int = DEFAULT_TIMEOUT,
                actor: str = "owner") -> dict:
    target = target_of(data_dir, host)
    if not target:
        return {"ok": False, "error": "для этого хоста не заведён SSH-ключ", "host": host}
    command = (command or "").strip()
    if not command:
        return {"ok": False, "error": "пустая команда", "host": host}
    if len(command) > 4000:
        return {"ok": False, "error": "команда слишком длинная", "host": host}

    started = time.monotonic()
    try:
        proc = subprocess.run(build_command(target, command), capture_output=True, text=True,
                              timeout=timeout, check=False)
        result = {
            "ok": proc.returncode == 0,
            "code": proc.returncode,
            "stdout": proc.stdout[-65536:],
            "stderr": proc.stderr[-16384:],
            "ms": int((time.monotonic() - started) * 1000),
            "host": host,
            "command": command,
        }
    except subprocess.TimeoutExpired:
        result = {"ok": False, "code": None, "stdout": "", "stderr": f"таймаут {timeout} с",
                  "ms": int((time.monotonic() - started) * 1000), "host": host, "command": command}
    except OSError as exc:
        result = {"ok": False, "code": None, "stdout": "", "stderr": f"ssh недоступен: {exc}",
                  "ms": int((time.monotonic() - started) * 1000), "host": host, "command": command}

    audit(data_dir, {"event": "ssh.run", "host": host, "actor": actor, "command": command,
                     "code": result.get("code"), "ok": result["ok"]})
    return result
