"""Тест самообновления на настоящем git: локальный bare-remote, теги, отказы.

Сценарии:
  1. новый тег есть → --check возвращает 10;
  2. --apply --no-restart переключает чекаут на новый тег;
  3. после обновления --check молчит (0);
  4. локальные правки в рабочем дереве → пропуск (30), код не тронут;
  5. релиз с синтаксической ошибкой → отказ (20), HEAD не сдвинулся;
  6. репозиторий без .git → пропуск (30).

Запуск: python3 tests/updater_test.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UPDATER = ROOT / "updater.py"
checks: list[tuple[str, bool, str]] = []


def git(cwd: Path, *args: str) -> tuple[int, str]:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          timeout=120, check=False)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def run_updater(repo: Path, state: Path, *args: str) -> tuple[int, str]:
    env = dict(os.environ, PYTHONIOENCODING="utf-8", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    proc = subprocess.run([sys.executable, str(UPDATER), "--repo", str(repo), "--state", str(state),
                           "--config", str(state / "nonexistent.json"), *args],
                          capture_output=True, text=True, timeout=300, env=env, check=False)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def copy_project(dest: Path) -> None:
    """Копия приложения без .git и без служебных каталогов."""
    for item in ROOT.iterdir():
        if item.name in {".git", "__pycache__", ".tmpdata"}:
            continue
        target = dest / item.name
        if item.is_dir():
            shutil.copytree(item, target, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(item, target)


def commit_all(repo: Path, message: str, tag: str | None = None) -> None:
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message)
    if tag:
        git(repo, "tag", tag)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    if not shutil.which("git"):
        print("SKIP: git не установлен")
        return 0

    base = Path(tempfile.mkdtemp(prefix="dshmon-updater-test-"))
    remote = base / "remote.git"
    work = base / "work"
    deployed = base / "deployed"
    state = base / "state"
    state.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True)
        copy_project(work)
        commit_all(work, "release 1.0.0", "v1.0.0")
        git(work, "push", "-q", "origin", "HEAD:main")
        git(work, "push", "-q", "origin", "v1.0.0")

        subprocess.run(["git", "clone", "-q", str(remote), str(deployed)], check=True)
        # ставим установленную копию на тег, как это делает install.sh
        git(deployed, "checkout", "--detach", "--quiet", "v1.0.0")

        code, _ = run_updater(deployed, state, "--check")
        checks.append(("нет нового релиза → 0", code == 0, f"exit {code}"))

        # выпускаем 1.1.0
        marker = work / "CHANGELOG.md"
        marker.write_text(marker.read_text(encoding="utf-8") + "\n## 1.1.0 (test)\n", encoding="utf-8")
        commit_all(work, "release 1.1.0", "v1.1.0")
        git(work, "push", "-q", "origin", "HEAD:main")
        git(work, "push", "-q", "origin", "v1.1.0")

        code, out = run_updater(deployed, state, "--check")
        checks.append(("новый тег → 10", code == 10, f"exit {code}: {out.strip()[:80]}"))

        code, out = run_updater(deployed, state, "--apply", "--no-restart")
        tag, _ = run_updater_status(deployed, state)
        checks.append(("apply переключил на v1.1.0", code == 0 and tag == "v1.1.0",
                       f"exit {code}, tag={tag}: {out.strip()[-120:]}"))

        code, _ = run_updater(deployed, state, "--check")
        checks.append(("после обновления новых нет → 0", code == 0, f"exit {code}"))

        # грязное дерево
        (work / "CHANGELOG.md").write_text("## 1.2.0\n", encoding="utf-8")
        commit_all(work, "release 1.2.0", "v1.2.0")
        git(work, "push", "-q", "origin", "HEAD:main")
        git(work, "push", "-q", "origin", "v1.2.0")
        dirty_file = deployed / "README.md"
        dirty_file.write_text(dirty_file.read_text(encoding="utf-8") + "\n<!-- local -->\n", encoding="utf-8")
        code, out = run_updater(deployed, state, "--apply", "--no-restart")
        tag_after, _ = run_updater_status(deployed, state)
        checks.append(("грязное дерево → 30, не обновился", code == 30 and tag_after == "v1.1.0",
                       f"exit {code}, tag={tag_after}"))
        git(deployed, "checkout", "--quiet", "--", "README.md")

        # сломанный релиз: синтаксис
        broken = deployed / "agent" / "agent.py"
        original = broken.read_text(encoding="utf-8")
        broken.write_text(original + "\nthis is not python(\n", encoding="utf-8")
        git(deployed, "checkout", "--quiet", "--", "agent/agent.py")
        (work / "agent" / "agent.py").write_text(
            (work / "agent" / "agent.py").read_text(encoding="utf-8") + "\nthis is not python(\n",
            encoding="utf-8")
        commit_all(work, "release 1.3.0 broken", "v1.3.0")
        git(work, "push", "-q", "origin", "HEAD:main")
        git(work, "push", "-q", "origin", "v1.3.0")
        code, out = run_updater(deployed, state, "--apply", "--no-restart")
        tag_after, _ = run_updater_status(deployed, state)
        checks.append(("сломанный релиз → 20, HEAD на v1.1.0", code == 20 and tag_after == "v1.1.0",
                       f"exit {code}, tag={tag_after}"))

        # не git-чекаут
        plain = base / "plain"
        plain.mkdir()
        code, _ = run_updater(plain, state, "--check")
        checks.append(("не git-чекаут → 30", code == 30, f"exit {code}"))

        log_file = state / "update.log"
        events = [json.loads(x) for x in log_file.read_text(encoding="utf-8").splitlines() if x.strip()]
        kinds = {e.get("event") for e in events}
        checks.append(("журнал обновлений ведётся", {"available", "updated", "skip", "failed"} <= kinds,
                       str(sorted(kinds))))
    finally:
        shutil.rmtree(base, ignore_errors=True)

    failed = 0
    for name, ok, detail in checks:
        print(("OK   " if ok else "FAIL ") + name + (f"  [{detail}]" if not ok else ""))
        failed += 0 if ok else 1
    print(f"\n{len(checks) - failed}/{len(checks)} checks passed")
    return 1 if failed else 0


def run_updater_status(repo: Path, state: Path) -> tuple[str, int]:
    code, out = run_updater(repo, state, "--status")
    try:
        return (json.loads(out.strip().splitlines()[-1]).get("tag") or ""), code
    except (ValueError, IndexError):
        return "", code


if __name__ == "__main__":
    raise SystemExit(main())
