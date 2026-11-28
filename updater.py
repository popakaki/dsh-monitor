#!/usr/bin/env python3
"""dsh-monitor-updater — самообновление кода из git при выходе нового релиза.

Почему отдельный процесс, а не «агент сам себя перезапускает»:
  * перезапуск systemd-юнита требует прав root — держать их в сетевом демоне
    (коллектор с SSH-ключами) недопустимо;
  * обновление — редкое действие, ему нечего делать в горячем цикле метрик;
  * падение обновления не должно утаскивать за собой сбор данных.

Поэтому: systemd-таймер раз в 6 часов запускает этот скрипт от root. Скрипт
работает только с git-чекаутом, обновляется **только на теги** (`v1.2.3`), а
ветку `main` берёт лишь если явно попросили (channel=branch).

Гейты перед переключением (после любого — обновление отменяется, код не тронут):
  1. рабочее дерево чистое (никаких локальных правок — иначе чужие изменения
     будут молча перезаписаны);
  2. тег новее текущей версии по semver;
  3. (опционально) тег подписан и подпись проверяется `git verify-tag`;
  4. новый код проходит `py_compile` и `tests/smoke.py` в отдельном рабочем
     дереве — сломанный релиз не доедет до сервисов;
  5. только после этого checkout + `systemctl restart`, а если юнит не поднялся
     за 20 с — откат на предыдущую ревизию и повторный restart.

Запуск:
    python3 updater.py --check             # есть ли новый релиз (exit 0/10)
    python3 updater.py --apply             # обновить и перезапустить сервисы
    python3 updater.py --apply --no-restart  # только код (для тестов/ручного)
    python3 updater.py --status            # что установлено сейчас
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:  # POSIX-блокировка; на Windows файла-замка достаточно для защиты от гонки
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None


def is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0

VERSION = "1.6.0"
DEFAULT_UNITS = ("dsh-monitor-collector", "dsh-monitor-agent")
TAG_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$")
EXIT_NO_UPDATE = 0
EXIT_UPDATED = 0
EXIT_UPDATE_AVAILABLE = 10
EXIT_FAILED = 20
EXIT_SKIPPED = 30


def log(state: Path, event: dict) -> None:
    event = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **event}
    line = json.dumps(event, ensure_ascii=False)
    print(line, flush=True)
    try:
        state.mkdir(parents=True, exist_ok=True)
        with (state / "update.log").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def git(repo: Path, *args: str, timeout: float = 60) -> tuple[int, str]:
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                              text=True, timeout=timeout, check=False)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, str(exc)


def parse_semver(tag: str) -> tuple | None:
    match = TAG_RE.match(tag.strip())
    if not match:
        return None
    major, minor, patch, pre = match.groups()
    # релиз без суффикса старше любого пре-релиза той же версии
    return (int(major), int(minor), int(patch), 1 if pre is None else 0, pre or "")


def current_rev(repo: Path) -> tuple[str, str]:
    """(tag или '', commit) текущего состояния."""
    code, out = git(repo, "describe", "--tags", "--exact-match")
    tag = out.strip() if code == 0 else ""
    code, out = git(repo, "rev-parse", "--short", "HEAD")
    return tag, (out.strip() if code == 0 else "?")


def remote_tags(repo: Path) -> list[str]:
    code, out = git(repo, "ls-remote", "--tags", "--refs", "origin")
    if code != 0:
        raise RuntimeError(f"git ls-remote: {out.strip()[:200]}")
    tags = []
    for line in out.splitlines():
        _, _, ref = line.partition("\t")
        name = ref.strip().rsplit("/", 1)[-1]
        if parse_semver(name):
            tags.append(name)
    return sorted(tags, key=lambda t: parse_semver(t) or (), reverse=True)


def worktree_dirty(repo: Path) -> bool:
    code, out = git(repo, "status", "--porcelain", "--untracked-files=no")
    return code != 0 or bool(out.strip())


def validate_checkout(workdir: Path, python: str) -> tuple[bool, str]:
    """Гейт: новый код должен компилироваться и проходить смоук-тест."""
    files = sorted(str(p) for p in workdir.rglob("*.py")
                   if "__pycache__" not in p.parts and ".git" not in p.parts)
    if not files:
        return False, "в чекауте нет python-файлов"
    code = subprocess.run([python, "-m", "py_compile", *files], capture_output=True,
                          text=True, timeout=120, check=False)
    if code.returncode != 0:
        return False, f"py_compile: {(code.stderr or code.stdout).strip()[:300]}"
    smoke = workdir / "tests" / "smoke.py"
    if smoke.exists():
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        code = subprocess.run([python, str(smoke)], capture_output=True, text=True,
                              timeout=180, env=env, check=False, cwd=str(workdir))
        if code.returncode != 0:
            return False, f"smoke: {(code.stdout or code.stderr).strip()[-300:]}"
    return True, "ok"


def stage_and_validate(repo: Path, ref: str, python: str) -> tuple[bool, str, Path]:
    """Проверяем ref в отдельном рабочем дереве, не трогая текущее."""
    tmp = Path(tempfile.mkdtemp(prefix="dshmon-update-"))
    code, out = git(repo, "worktree", "add", "--detach", str(tmp), ref, timeout=120)
    if code != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        return False, f"worktree add: {out.strip()[:200]}", tmp
    try:
        ok, detail = validate_checkout(tmp, python)
        return ok, detail, tmp
    finally:
        git(repo, "worktree", "remove", "--force", str(tmp))
        shutil.rmtree(tmp, ignore_errors=True)


def unit_active(unit: str) -> bool:
    try:
        proc = subprocess.run(["systemctl", "is-active", unit], capture_output=True,
                              text=True, timeout=20, check=False)
        return proc.stdout.strip() == "active"
    except (OSError, subprocess.SubprocessError):
        return False


def restart_units(units: list[str], wait_s: float = 20) -> tuple[bool, str]:
    broken = []
    for unit in units:
        try:
            subprocess.run(["systemctl", "restart", unit], capture_output=True,
                           text=True, timeout=60, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            broken.append(f"{unit}: {exc}")
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if all(unit_active(u) for u in units):
            return True, "ok"
        time.sleep(1)
    for unit in units:
        if not unit_active(unit):
            broken.append(f"{unit}: не active")
    return False, "; ".join(broken)


def load_config(path: str | None) -> dict:
    config = {
        "channel": "tags",
        "branch": "main",
        "interval_hours": 6,
        "require_signed_tags": False,
        "units": list(DEFAULT_UNITS),
        "python": sys.executable,
    }
    if path and Path(path).exists():
        config.update(json.loads(Path(path).read_text(encoding="utf-8")))
    return config


def main() -> int:
    ap = argparse.ArgumentParser(description="dsh-monitor-updater")
    ap.add_argument("--repo", default="/opt/dsh-monitor", help="git-чекаут приложения")
    ap.add_argument("--state", default="/var/lib/dsh-monitor", help="каталог журнала обновлений")
    ap.add_argument("--config", default="/etc/dsh-monitor/updater.json")
    ap.add_argument("--check", action="store_true", help="только проверить, exit 10 если есть новее")
    ap.add_argument("--apply", action="store_true", help="обновить")
    ap.add_argument("--status", action="store_true", help="показать текущее состояние")
    ap.add_argument("--no-restart", action="store_true", help="не перезапускать сервисы")
    ap.add_argument("--version", action="version", version=VERSION)
    args = ap.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    repo = Path(args.repo).resolve()
    state = Path(args.state)
    config = load_config(args.config)
    units = [u for u in config.get("units", []) if u]
    python = config.get("python") or sys.executable

    if not (repo / ".git").exists():
        log(state, {"event": "skip", "reason": f"{repo} не git-чекаут"})
        return EXIT_SKIPPED
    if not shutil.which("git"):
        log(state, {"event": "skip", "reason": "git не установлен"})
        return EXIT_SKIPPED

    tag, rev = current_rev(repo)
    if args.status:
        print(json.dumps({"repo": str(repo), "tag": tag or None, "commit": rev,
                          "channel": config["channel"], "units": units}, ensure_ascii=False))
        return EXIT_NO_UPDATE

    # единственный экземпляр: два параллельных checkout'а — гарантированная каша
    state.mkdir(parents=True, exist_ok=True)
    lock_path = state / "update.lock"
    lock = lock_path.open("w")
    if fcntl is not None:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log(state, {"event": "skip", "reason": "уже выполняется другой updater"})
            return EXIT_SKIPPED

    current_tag = tag or "0.0.0"
    target = ""
    if config["channel"] == "branch":
        code, out = git(repo, "fetch", "--quiet", "origin", config["branch"])
        if code != 0:
            log(state, {"event": "failed", "stage": "fetch", "detail": out.strip()[:200]})
            return EXIT_FAILED
        code, out = git(repo, "rev-parse", f"origin/{config['branch']}")
        target = out.strip() if code == 0 else ""
        new_enough = target and target != git(repo, "rev-parse", "HEAD")[1].strip()
    else:
        try:
            tags = remote_tags(repo)
        except RuntimeError as exc:
            log(state, {"event": "failed", "stage": "ls-remote", "detail": str(exc)[:200]})
            return EXIT_FAILED
        if not tags:
            log(state, {"event": "noop", "reason": "в origin нет тегов-релизов"})
            return EXIT_NO_UPDATE
        target = tags[0]
        local = parse_semver(current_tag)
        new_enough = local is None or (parse_semver(target) or ()) > local

    if not new_enough:
        log(state, {"event": "noop", "current": current_tag, "latest": target})
        return EXIT_NO_UPDATE
    log(state, {"event": "available", "current": current_tag, "latest": target})

    if args.check:
        return EXIT_UPDATE_AVAILABLE

    if args.apply and worktree_dirty(repo):
        log(state, {"event": "skip", "reason": "рабочее дерево изменено локально", "latest": target})
        return EXIT_SKIPPED

    if config.get("require_signed_tags"):
        code, out = git(repo, "fetch", "--tags", "--quiet", "origin")
        code, out = git(repo, "verify-tag", target) if code == 0 else (code, out)
        if code != 0:
            log(state, {"event": "skip", "reason": "тег без проверенной подписи", "detail": out.strip()[:200]})
            return EXIT_SKIPPED

    code, out = git(repo, "fetch", "--tags", "--prune", "--quiet", "origin", timeout=120)
    if code != 0:
        log(state, {"event": "failed", "stage": "fetch", "detail": out.strip()[:200]})
        return EXIT_FAILED

    ok, detail, _ = stage_and_validate(repo, target, python)
    if not ok:
        log(state, {"event": "failed", "stage": "validate", "target": target, "detail": detail})
        return EXIT_FAILED

    previous = git(repo, "rev-parse", "HEAD")[1].strip()
    code, out = git(repo, "checkout", "--detach", "--quiet", target, timeout=120)
    if code != 0:
        log(state, {"event": "failed", "stage": "checkout", "detail": out.strip()[:200]})
        return EXIT_FAILED

    if args.no_restart or not is_root():
        log(state, {"event": "updated", "target": target, "restarted": False,
                    "reason": "no-restart или не root"})
        return EXIT_UPDATED

    restarted, detail = restart_units(units)
    if restarted:
        log(state, {"event": "updated", "from": previous[:7], "target": target, "restarted": True})
        return EXIT_UPDATED

    # откат: сломанный релиз не должен оставить сервисы лежать
    git(repo, "checkout", "--detach", "--quiet", previous, timeout=120)
    restart_units(units)
    log(state, {"event": "rolled_back", "target": target, "back_to": previous[:7], "detail": detail})
    return EXIT_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
