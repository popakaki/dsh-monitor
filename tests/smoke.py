"""Смоук-тест без сети: сбор снимка и построение ssh-команды.

Запуск (с любой ОС, где есть python3.10+):
    python3 tests/smoke.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "collector"))

import agent  # noqa: E402
import ssh as sshmod  # noqa: E402


def main() -> int:
    checks: list[tuple[str, bool, str]] = []

    snap = agent.Collector({"web": [], "disks": None}).snapshot()
    required = {"schema", "sent_at", "host", "cpu", "load", "memory", "disks",
                "network", "services", "web", "access"}
    checks.append(("снимок содержит обязательные ключи", required <= set(snap), str(required - set(snap))))
    checks.append(("hostname непустой", bool(snap["host"]["hostname"]), snap["host"]["hostname"]))
    checks.append(("cpu.used_pct — число", isinstance(snap["cpu"]["used_pct"], (int, float)), ""))
    checks.append(("services.items — список", isinstance(snap["services"]["items"], list), ""))

    sim = agent.simulated_snapshot()
    checks.append(("симуляция валидна", required <= set(sim) and sim["services"]["failed"] == 1, ""))

    target = {"key": "/tmp/k", "port": 2222, "user": "ops", "address": "10.0.0.5"}
    cmd = sshmod.build_command(target, "systemctl is-active nginx && echo 'ok'")
    checks.append(("ssh: ключ и порт в команде", "-i" in cmd and "2222" in cmd, " ".join(cmd[:6])))
    checks.append(("ssh: BatchMode без пароля", "BatchMode=yes" in cmd, ""))
    checks.append(("ssh: команда экранирована", cmd[-1].startswith("sh -lc ") and "'" in cmd[-1], cmd[-1]))

    failed = 0
    for name, ok, detail in checks:
        print(("OK   " if ok else "FAIL ") + name + (f"  [{detail}]" if detail and not ok else ""))
        failed += 0 if ok else 1
    print(f"\n{len(checks) - failed}/{len(checks)} проверок пройдено")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
