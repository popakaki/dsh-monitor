"""Тест анализа занятого места: парсеры du/find/docker и сборка блока.

Парсеры проверяются на фикстурах (работает везде), сборка — с подставным
runner'ом, поэтому не зависит от наличия du и прав root.
Запуск: python3 tests/disk_test.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "collector"))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, ValueError):
    pass

import agent  # noqa: E402
import pages  # noqa: E402

checks: list[tuple[str, bool, str]] = []

DU = """\
161061273600\t/
88046829568\t/var
32212254720\t/opt
15032385536\t/home
8589934592\t/usr
0\t/proc
"""

FIND = """\
8589934592\t/swap.img
1610612736\t/var/lib/docker/volumes/x/message.bin
"""

DOCKER = """\
TYPE            TOTAL     ACTIVE    SIZE      RECLAIMABLE
Images          73        13        49.23GB   31.48GB (63%)
Containers      20        20        777.7MB   0B (0%)
Local Volumes   27        14        34.63GB   145.6kB (0%)
"""

JOURNAL = "Archived and active journals take up 3.9G in the file system.\n"


def main() -> int:
    entries = agent.parse_du(DU)
    checks.append(("du: строки разобраны", len(entries) == 6, str(len(entries))))
    checks.append(("du: сортировка по убыванию",
                   entries[0]["path"] == "/" and entries[0]["bytes"] == 161061273600,
                   str(entries[0])))
    checks.append(("du: нули не теряются", any(e["bytes"] == 0 for e in entries), ""))

    files = agent.parse_find_sizes(FIND)
    checks.append(("du -a: крупные файлы отсортированы",
                   files[0]["path"] == "/swap.img" and len(files) == 2, str(files[:1])))

    checks.append(("journal: 3.9G → байты",
                   agent.parse_journal(JOURNAL) == int(3.9 * 1024**3), str(agent.parse_journal(JOURNAL))))
    checks.append(("journal: мусор → None", agent.parse_journal("нет данных") is None, ""))

    docker = agent.parse_docker_df(DOCKER)
    checks.append(("docker df: строки образов/контейнеров/томов",
                   len(docker) == 3 and docker[0]["type"] == "Images" and docker[0]["size"] == "49.23GB",
                   str(docker[:1])))

    calls: list[list[str]] = []

    def runner(cmd, timeout=10):
        calls.append(cmd)
        if "du" in cmd:
            # -a -t = перечисление крупных файлов; обычный du даёт каталоги
            return FIND if "-a" in cmd else DU
        if "journalctl" in cmd:
            return JOURNAL
        if "docker" in cmd:
            return DOCKER
        return ""

    analysis = agent.disk_analysis(
        {"disk_analysis": {"paths": ["/"], "use_sudo": True, "docker": True}},
        runner=runner)
    checks.append(("анализ: пути собраны", "/" in analysis["paths"], str(list(analysis["paths"]))))
    checks.append(("анализ: use_sudo попал в команды",
                   any(cmd[:2] == ["sudo", "-n"] for cmd in calls), str(calls[:1])))
    checks.append(("анализ: крупные файлы и журнал на месте",
                   bool(analysis["largest_files"]) and analysis["journal_bytes"] > 0,
                   str(analysis["journal_bytes"])))
    checks.append(("анализ: docker разобран", len(analysis["docker"]) == 3, ""))

    # пустой вывод du → partial=True, а не падение
    empty = agent.disk_analysis({"disk_analysis": {"paths": ["/root"]}}, runner=lambda c, timeout=10: "")
    checks.append(("анализ: пустой du помечает partial", empty["partial"] is True, ""))
    checks.append(("анализ: без sudo команды без префикса",
                   agent.disk_analysis({"disk_analysis": {"paths": ["/"]}},
                                       runner=lambda c, timeout=10: "")["use_sudo"] is False, ""))

    # рендер секции
    snap = {"disk_analysis": analysis}
    html = pages.disk_section(snap)
    checks.append(("страница: секция содержит каталоги и файлы",
                   "Анализ занятого места" in html and "/swap.img" in html and "Docker" in html,
                   html[:60]))
    checks.append(("страница: без анализа — понятная подсказка",
                   "агент ещё не присылал разбивку" in pages.disk_section({}), ""))
    checks.append(("страница: partial предупреждает про root",
                   "use_sudo" in pages.disk_section({"disk_analysis": empty}), ""))
    checks.append(("human_bytes: 151 ГБ читается",
                   pages.human_bytes(161061273600).endswith("ГБ"), pages.human_bytes(161061273600)))

    failed = 0
    for name, ok, detail in checks:
        print(("OK   " if ok else "FAIL ") + name + (f"  [{detail}]" if not ok else ""))
        failed += 0 if ok else 1
    print(f"\n{len(checks) - failed}/{len(checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
