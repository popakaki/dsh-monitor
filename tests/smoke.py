"""Смоук-тест без сети: сбор снимка, валидация конфига, построение ssh-команды.

Запуск (с любой ОС, где есть python3.10+):
    python3 tests/smoke.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "collector"))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, ValueError):
    pass

import agent  # noqa: E402
import ssh as sshmod  # noqa: E402


def main() -> int:
    checks: list[tuple[str, bool, str]] = []

    collector = agent.Collector({"web": [], "disks": None, "collect_access": False})
    snap = collector.snapshot()
    required = {"schema", "host_id", "sent_at", "host", "cpu", "load", "memory", "disks",
                "network", "services", "web", "access"}
    checks.append(("snapshot has required keys", required <= set(snap), str(required - set(snap))))
    checks.append(("host_id not empty", bool(snap["host_id"]), snap["host_id"]))
    checks.append(("host.id equals host_id", snap["host_id"] == snap["host"]["id"], ""))

    # Первый снимок может быть без дельты CPU: честный null лучше фальшивого нуля.
    cpu_first = snap["cpu"]["used_pct"]
    checks.append(("cpu.used_pct is number or null",
                   cpu_first is None or isinstance(cpu_first, (int, float)), repr(cpu_first)))
    time.sleep(0.15)
    second = collector.snapshot()
    if Path("/proc/stat").exists():  # вне Linux дельты CPU нет, проверка неприменима
        checks.append(("second snapshot has cpu number",
                       isinstance(second["cpu"]["used_pct"], (int, float)),
                       repr(second["cpu"]["used_pct"])))
    checks.append(("services.items is a list", isinstance(snap["services"]["items"], list), ""))

    sim = agent.simulated_snapshot()
    checks.append(("simulated snapshot valid",
                   required <= set(sim) and sim["services"]["failed"] == 1, ""))

    # Открытый http наружу запрещён: токен и метрики не должны идти текстом.
    for url, should_pass in (("https://mon.example.com/ingest", True),
                             ("http://127.0.0.1:18080/ingest", True),
                             ("http://mon.example.com/ingest", False),
                             ("ftp://mon.example.com/x", False)):
        try:
            agent.validate_config({"url": url})
            passed = True
        except SystemExit:
            passed = False
        checks.append((f"config {url}: {'accepted' if should_pass else 'rejected'}",
                       passed == should_pass, f"got {passed}"))

    target = {"key": "/tmp/k", "port": 2222, "user": "ops", "address": "10.0.0.5"}
    cmd = sshmod.build_command(target, "systemctl is-active nginx && echo 'ok'",
                               ROOT / "collector" / ".tmpdata")
    checks.append(("ssh: key and port present", "-i" in cmd and "2222" in cmd, " ".join(cmd[:6])))
    checks.append(("ssh: BatchMode + IdentitiesOnly",
                   "BatchMode=yes" in cmd and "IdentitiesOnly=yes" in cmd, ""))
    checks.append(("ssh: dedicated known_hosts", any("UserKnownHostsFile=" in c for c in cmd), ""))
    checks.append(("ssh: remote command quoted",
                   cmd[-1].startswith("sh -lc ") and "'" in cmd[-1], cmd[-1]))

    failed = 0
    for name, ok, detail in checks:
        print(("OK   " if ok else "FAIL ") + name + (f"  [{detail}]" if detail and not ok else ""))
        failed += 0 if ok else 1
    print(f"\n{len(checks) - failed}/{len(checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
