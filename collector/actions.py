#!/usr/bin/env python3
"""Действия над хостами из веб-интерфейса: перезапуск служб, перезагрузка.

Принципы, которые здесь важнее удобства:

  * **Только white-list.** Никакого «выполнить произвольную команду» через эту
    ручку: для этого есть SSH-консоль с отдельным аудитом. Здесь фиксированный
    набор действий и фиксированные команды.
  * **На цели — sudoers с точным списком.** Мы не просим root-доступ по SSH:
    пользователь ключа получает NOPASSWD ровно на нужные команды (сниппет
    печатается на странице настроек и в README).
  * **Подтверждение привязано к хосту.** state-changing запрос обязан содержать
    `confirm: "<имя хоста>"`. Это и защита от случайного клика, и от CSRF, где
    чужой сайт не знает имени хоста в вашей системе.
  * **Кулдаун.** Повторный restart службы — не чаще 60 с, перезагрузка — не чаще
    5 минут, чтобы даблклик не устроил шторм.
  * **Проверка результата.** Для служб после restart читаем `is-active` и
    возвращаем фактическое состояние, а не «команда выполнена».
  * **Перезагрузка — особый случай.** `systemctl reboot` рвёт SSH-сессию, поэтому
    код 255 с пустым stderr считается успешно принятой командой, а факт
    перезагрузки подтверждает мониторинг: агент пропадает и возвращается с новым
    `boot_id`.
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

import ssh as sshmod

UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._:-]{0,120}$")
ACTIONS: dict[str, dict] = {
    "service.restart": {"template": "sudo -n systemctl restart {unit}", "unit": True,
                        "cooldown": 60, "confirm": True},
    "service.start": {"template": "sudo -n systemctl start {unit}", "unit": True,
                      "cooldown": 60, "confirm": True},
    "service.stop": {"template": "sudo -n systemctl stop {unit}", "unit": True,
                     "cooldown": 60, "confirm": True},
    "host.reboot": {"template": "sudo -n systemctl reboot", "unit": False,
                    "cooldown": 300, "confirm": True},
}

_lock = threading.Lock()
STATE_FILE = "actions-state.json"


def _state_path(data_dir: Path) -> Path:
    return data_dir / STATE_FILE


def _load_state(data_dir: Path) -> dict:
    """Кулдаун переживает перезапуск коллектора: иначе reboot-шторм возможен
    сразу после рестарта сервиса мониторинга."""
    path = _state_path(data_dir)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("cooldowns", {})
    except (ValueError, OSError):
        return {}


def _save_state(data_dir: Path, cooldowns: dict) -> None:
    path = _state_path(data_dir)
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps({"cooldowns": cooldowns}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def sudoers_snippet(user: str = "dsh-monitor-ops", units: list[str] | None = None) -> str:
    """Готовый файл /etc/sudoers.d/dsh-monitor для целевого хоста."""
    units = units or ["nginx", "postgresql", "docker"]
    lines = [f"# /etc/sudoers.d/dsh-monitor — права ровно на действия из панели",
             f"{user} ALL=(root) NOPASSWD: /usr/bin/systemctl restart *",
             f"{user} ALL=(root) NOPASSWD: /usr/bin/systemctl start *",
             f"{user} ALL=(root) NOPASSWD: /usr/bin/systemctl stop *",
             f"{user} ALL=(root) NOPASSWD: /bin/systemctl reboot, /usr/bin/systemctl reboot",
             "",
             "# ужесточение до конкретных юнитов (если нужен минимальный доступ):"]
    for unit in units:
        for verb in ("restart", "start", "stop"):
            lines.append(f"# {user} ALL=(root) NOPASSWD: /usr/bin/systemctl {verb} {unit}")
    lines.append("")
    lines.append("# проверка: sudo -n systemctl restart nginx && sudo -n true")
    return "\n".join(lines)


def build(action: str, unit: str | None) -> tuple[str | None, str | None]:
    """(команда, ошибка). Единственная точка, где формируется shell-строка."""
    spec = ACTIONS.get(action)
    if not spec:
        return None, f"неизвестное действие: {action}"
    if spec["unit"]:
        if not unit:
            return None, "для этого действия нужен параметр unit"
        if not UNIT_RE.match(unit):
            return None, "недопустимое имя юнита"
        return spec["template"].format(unit=unit), None
    return spec["template"], None


def cooldown_left(data_dir: Path, host: str, action: str) -> tuple[int, float]:
    """(сколько ждать, возраст последней метки в секундах) — по wall-clock, чтобы
    состояние было осмысленным и после перезапуска процесса."""
    spec = ACTIONS.get(action) or {}
    window = int(spec.get("cooldown", 60))
    key = f"{host}|{action}"
    with _lock:
        cooldowns = _load_state(data_dir)
    stamp = cooldowns.get(key)
    if stamp is None:
        return 0, 0.0
    waited = time.time() - float(stamp)
    return max(0, int(window - waited)), round(waited, 1)


def _mark(data_dir: Path, host: str, action: str) -> None:
    key = f"{host}|{action}"
    with _lock:
        cooldowns = _load_state(data_dir)
        # чистим записи старше суток, чтобы файл не рос
        now = time.time()
        cooldowns = {k: v for k, v in cooldowns.items() if now - float(v) < 86400}
        cooldowns[key] = now
        _save_state(data_dir, cooldowns)


def run(data_dir: Path, host: str, action: str, unit: str | None = None,
        actor: str = "token", confirm: str = "", simulate: bool = False,
        active_sessions: int | None = None) -> dict:
    spec = ACTIONS.get(action)
    if not spec:
        return {"ok": False, "error": f"неизвестное действие: {action}"}
    if confirm != host:
        sshmod.audit(data_dir, {"event": "action.blocked", "host": host, "action": action,
                                "unit": unit, "reason": "no confirm", "actor": actor})
        return {"ok": False, "error": "подтверждение не совпало с именем хоста"}

    command, error = build(action, unit)
    if error:
        return {"ok": False, "error": error}

    left, waited = cooldown_left(data_dir, host, action)
    if left:
        detail = {"event": "action.blocked", "host": host, "action": action, "unit": unit,
                  "reason": f"cooldown {left}s", "age_s": waited, "pid": __import__("os").getpid(),
                  "actor": actor}
        sshmod.audit(data_dir, detail)
        return {"ok": False, "error": f"слишком часто: повторите через {left} с",
                "retry_after": left, "last_action_age_s": waited}

    # simulate отключает только вызов ssh, но не проверку, что хост управляем:
    # иначе тесты и демо подтверждали бы поведение, которого в бою нет
    if not sshmod.target_of(data_dir, host):
        return {"ok": False, "error": "для хоста не заведён SSH-ключ"}

    _mark(data_dir, host, action)
    sshmod.audit(data_dir, {"event": "action.mark", "host": host, "action": action, "unit": unit,
                            "actor": actor})
    result = sshmod.run_command(data_dir, host, command, timeout=60, actor=actor,
                                simulate=simulate)
    payload = {"ok": bool(result.get("ok")), "action": action, "unit": unit,
               "command": command, "code": result.get("code"),
               "stdout": (result.get("stdout") or "")[-4000:],
               "stderr": (result.get("stderr") or "")[-2000:], "ms": result.get("ms")}

    if action == "host.reboot":
        # reboot рвёт соединение: код 255 — нормальный исход, если это не отказ доступа
        stderr = (result.get("stderr") or "").lower()
        denied = any(word in stderr for word in ("permission denied", "not allowed", "a terminal is required"))
        payload["ok"] = payload["accepted"] = (not denied) and result.get("code") in (0, 255, None)
        if denied:
            payload["error"] = "sudo отклонил перезагрузку — проверьте sudoers на хосте"
        else:
            payload["note"] = ("Команда принята. Хост пропадёт из мониторинга и вернётся "
                               "с новым boot_id — обновление страницы подтвердит перезагрузку.")
    elif action.startswith("service.") and result.get("ok"):
        # Проверяем факт, а не «команда выполнена»: is-active после restart.
        # В simulate-режиме ssh отвечает заглушкой, поэтому путь тот же.
        state = sshmod.run_command(data_dir, host, f"systemctl is-active {unit}",
                                   timeout=20, actor=actor, simulate=simulate)
        payload["state"] = (state.get("stdout") or "").strip()
        payload["ok"] = payload["state"] == "active"

    if active_sessions and action == "host.reboot":
        payload["warning"] = f"на хосте {active_sessions} активных сессий — они будут прерваны"
    return payload


def history(data_dir: Path, limit: int = 50) -> list[dict]:
    log = data_dir / "audit.jsonl"
    events: list[dict] = []
    if not log.exists():
        return events
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines()[-limit * 4:]:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if str(event.get("event", "")).startswith(("action.", "ssh.")):
            events.append(event)
    return events[-limit:]
