"""Тест управляющих действий: white-list, подтверждение, кулдаун, аудит.

Работает без ssh (коллектор поднимается с --simulate-ssh), поэтому проверяется
весь путь: HTTP → действия → аудит.
Запуск: python3 tests/actions_test.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "collector"))

TOKEN = "actions-test-token-0123456789"
checks: list[tuple[str, bool, str]] = []


def call(url: str, method: str = "GET", body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as exc:
        return 0, str(exc)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    import actions  # noqa: E402

    # 1. Построение команд: единственная точка формирования shell-строки
    cmd, err = actions.build("service.restart", "nginx.service")
    checks.append(("restart → точная команда", cmd == "sudo -n systemctl restart nginx.service" and err is None, str(cmd)))
    cmd, err = actions.build("host.reboot", None)
    checks.append(("reboot → точная команда", cmd == "sudo -n systemctl reboot" and err is None, str(cmd)))
    for bad in ("nginx; rm -rf /", "$(reboot)", "a b", "", "x|y"):
        _, err = actions.build("service.restart", bad)
        checks.append((f"юнит {bad!r} отклонён", bool(err), "принят!"))
    cmd, err = actions.build("os.shutdown", None)
    checks.append(("неизвестное действие отклонено", cmd is None and bool(err), ""))


    data = Path.home() / "dshmon-actions" if sys.platform == "win32" else Path("/tmp/dshmon-actions")
    subprocess.run([sys.executable, "-c", "import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)",
                    str(data)], check=False)

    # свободный порт берём у ОС: фиксированный номер может быть занят чужим
    # процессом, и тогда тест проверяет не свой коллектор — источник ложных флейков
    import socket
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    proc = subprocess.Popen([sys.executable, str(ROOT / "collector" / "collector.py"),
                             "--data", str(data), "--port", str(port), "--token", TOKEN,
                             "--bind", "127.0.0.1", "--simulate-ssh"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    base = f"http://127.0.0.1:{port}"
    auth = {"Authorization": f"Bearer {TOKEN}"}
    json_headers = {**auth, "Content-Type": "application/json"}
    try:
        for _ in range(50):
            status, body = call(base + "/healthz")
            if status == 200:
                break
            if proc.poll() is not None:
                print("collector exited:", (proc.stderr.read() or b"").decode("utf-8", "replace")[-500:])
                return 1
            time.sleep(0.1)
        else:
            print("collector did not start")
            return 1

        health = json.loads(body)
        checks.append(("на запросы отвечает именно наш процесс",
                       health.get("pid") == proc.pid, f"healthz pid={health.get('pid')} child={proc.pid}"))

        status, _ = call(base + "/api/actions/nokey/run", "POST",
                         {"action": "service.restart", "unit": "nginx.service", "confirm": "nokey"},
                         json_headers)
        checks.append(("действие без ключа хоста → 400", status == 400, str(status)))

        # заводим ключ и снимок, чтобы хост стал управляемым и отображаемым
        key = "-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n-----END OPENSSH PRIVATE KEY-----"
        status, _ = call(base + "/api/keys", "POST",
                         {"host": "h1", "key": key, "user": "ops", "address": "10.0.0.1", "port": 22},
                         json_headers)
        checks.append(("ключ заведён", status == 200, str(status)))
        snap = {"schema": 1, "host_id": "id-h1", "host": {"hostname": "h1", "id": "id-h1"},
                "cpu": {"used_pct": 1.0}, "memory": {"used_pct": 2.0}, "disks": [],
                "services": {"failed": 0, "total": 1,
                             "items": [{"name": "nginx.service", "active": "active",
                                        "sub": "running", "restarts": 0}]},
                "web": [], "access": {"active": [], "active_count": 0, "failed_24h": 0}}
        status, _ = call(base + "/ingest", "POST", snap, json_headers)
        checks.append(("снимок h1 принят", status == 200, str(status)))

        status, body = call(base + "/api/actions/h1/run", "POST",
                            {"action": "service.restart", "unit": "nginx.service", "confirm": "h1"},
                            json_headers)
        checks.append(("restart службы → 200 и state active",
                       status == 200 and '"state": "active"' in body.replace("'", '"'), body[:90]))

        status, body = call(base + "/api/actions/h1/run", "POST",
                            {"action": "service.restart", "unit": "nginx.service", "confirm": "h1"},
                            json_headers)
        checks.append(("повторный restart → кулдаун 400", status == 400 and "слишком часто" in body,
                       body[:90]))

        status, body = call(base + "/api/actions/h1/run", "POST",
                            {"action": "host.reboot", "confirm": "wrong-host"}, json_headers)
        checks.append(("неверное подтверждение → 400", status == 400 and "подтверждение" in body,
                       body[:80]))

        status, body = call(base + "/api/actions/h1/run", "POST",
                            {"action": "host.reboot", "confirm": "h1"}, json_headers)
        checks.append(("reboot принят → 200, accepted", status == 200 and '"accepted": true' in body,
                       body[:100]))

        status, body = call(base + "/api/actions/h1/run", "POST",
                            {"action": "service.restart", "unit": "nginx; rm -rf /", "confirm": "h1"},
                            json_headers)
        checks.append(("инъекция в unit → 400", status == 400, body[:70]))

        status, body = call(base + "/api/audit?limit=50", headers=auth)
        events = json.loads(body)["events"]
        kinds = {e.get("event") for e in events}
        checks.append(("в аудите есть action.blocked и ssh.run",
                       {"action.blocked", "ssh.run"} <= kinds, str(sorted(kinds))))

        status, page = call(base + "/host/h1", headers=auth)
        checks.append(("страница хоста не рвёт сессию meta refresh",
                       'http-equiv="refresh"' not in page, ""))
        checks.append(("страница хоста разбита на табы",
                       'class="tabs"' in page and "data-tab=" in page
                       and "panel-disk" in page and "panel-terminal" in page,
                       "нет разметки табов"))
        checks.append(("на странице хоста есть кнопка reboot и restart",
                       status == 200 and "Перезагрузить хост" in page and "service.restart" in page,
                       str(status)))

        status, page = call(base + "/keys", headers=auth)
        checks.append(("на странице ключей есть sudoers-сниппет",
                       status == 200 and "sudoers.d/dsh-monitor" in page, str(status)))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    failed = 0
    for name, ok, detail in checks:
        print(("OK   " if ok else "FAIL ") + name + (f"  [{detail}]" if not ok else ""))
        failed += 0 if ok else 1
    print(f"\n{len(checks) - failed}/{len(checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
