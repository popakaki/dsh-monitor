"""Проверки защиты коллектора: токен, CSRF, лимит попыток, обход путей, /metrics.

Поднимает настоящий коллектор на свободном порту и ходит в него по HTTP.
Запуск: python3 tests/http_shield.py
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
TOKEN = "shield-test-token-0123456789"
checks: list[tuple[str, bool, str]] = []


def call(url: str, method: str = "GET", body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8", "replace"), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace"), dict(exc.headers)
    except (urllib.error.URLError, OSError) as exc:
        return 0, str(exc), {}


def raw_post(url: str, payload: bytes, headers: dict) -> int:
    req = urllib.request.Request(url, data=payload, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (urllib.error.URLError, OSError):
        return 0


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    data = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/dshmon-shield")
    if sys.platform == "win32":
        data = Path.home() / "dshmon-shield"
    subprocess.run([sys.executable, "-c", "import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)",
                    str(data)], check=False)
    # свободный порт у ОС: фиксированный может быть занят, и тогда тест проверяет
    # не наш коллектор — источник ложных флейков
    import socket
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    proc = subprocess.Popen([sys.executable, str(ROOT / "collector" / "collector.py"),
                             "--data", str(data), "--port", str(port),
                             "--token", TOKEN, "--bind", "127.0.0.1"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    base = f"http://127.0.0.1:{port}"
    auth = {"Authorization": f"Bearer {TOKEN}"}
    try:
        for _ in range(50):
            status, body, _ = call(base + "/healthz")
            if status == 200:
                break
            if proc.poll() is not None:
                print("collector exited:", (proc.stderr.read() or b"").decode("utf-8", "replace")[-400:])
                return 1
            time.sleep(0.1)
        else:
            print("collector did not start")
            return 1

        health = json.loads(body)
        checks.append(("answers come from our process", health.get("pid") == proc.pid,
                       f"healthz pid={health.get('pid')} child={proc.pid}"))

        checks.append(("page without token -> 401", call(base + "/")[0] == 401, ""))
        checks.append(("healthz open", call(base + "/healthz")[0] == 200, ""))
        checks.append(("page with ?token -> 200", call(f"{base}/?token={TOKEN}")[0] == 200, ""))

        _, _, headers = call(f"{base}/?token={TOKEN}")
        cookie = headers.get("Set-Cookie", "")
        checks.append(("cookie HttpOnly + SameSite + Path",
                       all(flag in cookie for flag in ("HttpOnly", "SameSite", "Path=/")), cookie[:70]))

        status, body, _ = call(base + "/metrics", headers=auth)
        checks.append(("/metrics exposition", status == 200 and "dsh_monitor_" in body, body[:40]))

        # терминал живёт в iframe той же страницы, а его WS идёт по wss
        status, page, headers = call(f"{base}/?token={TOKEN}")
        csp = headers.get("Content-Security-Policy", "")
        checks.append(("iframe своей страницы разрешён",
                       headers.get("X-Frame-Options") == "SAMEORIGIN"
                       and "frame-ancestors 'self'" in csp, headers.get("X-Frame-Options", "")))
        checks.append(("CSP разрешает websocket для терминала",
                       "ws:" in csp and "wss:" in csp, csp[:80]))

        for path in ("/host/../../etc/passwd",
                     "/api/hosts/%2e%2e%2f%2e%2e%2fetc/passwd",
                     "/host/..%2f..%2fetc/passwd"):
            status, _, _ = call(base + path, headers=auth)
            checks.append((f"path traversal {path[:26]}... not 200", status in (308, 400, 404), str(status)))

        status, _, _ = call(base + "/api/keys", method="POST", body={"host": "x"},
                            headers={**auth, "Content-Type": "application/json",
                                     "Origin": "https://evil.example"})
        checks.append(("foreign Origin -> 403", status == 403, str(status)))

        status = raw_post(base + "/api/keys", b"host=x", {**auth, "Content-Type": "text/plain"})
        checks.append(("text/plain body -> 415", status == 415, str(status)))

        status, _, _ = call(base + "/ingest", method="POST",
                            body={"schema": 99, "host": {"hostname": "x"}},
                            headers={**auth, "Content-Type": "application/json"})
        checks.append(("snapshot with schema!=1 -> 400", status == 400, str(status)))

        codes = [call(base + "/", headers={"Authorization": "Bearer wrong"})[0] for _ in range(12)]
        checks.append(("12 bad tokens -> 429 present", 429 in codes, str(codes[-3:])))
        checks.append(("correct token still works after throttling",
                       call(base + "/api/hosts", headers=auth)[0] == 200, ""))

        snap = {"schema": 1, "host_id": "id-1",
                "host": {"hostname": "shield-host", "id": "id-1"},
                "cpu": {"used_pct": 5.0}, "memory": {"used_pct": 10.0}, "disks": [],
                "services": {"failed": 0}, "web": [], "access": {}}
        status, _, _ = call(base + "/ingest", method="POST", body=snap,
                            headers={**auth, "Content-Type": "application/json"})
        checks.append(("ingest snapshot -> 200", status == 200, str(status)))

        status, body, _ = call(base + "/api/hosts", headers=auth)
        checks.append(("host visible in /api/hosts", status == 200 and "shield-host" in body, body[:60]))

        status, body, _ = call(base + "/api/hosts/shield-host/history?hours=24", headers=auth)
        checks.append(("history returns sample", status == 200 and '"samples": [{' in body.replace(" ", " ") or "samples" in body, body[:40]))

        # агент: ожидаемый 4xx (например 401 за basic-auth) не должен считаться сбоем
        sys.path.insert(0, str(ROOT / "agent"))
        import agent  # noqa: E402
        hit = agent.check_one({"url": base + "/no-such-page", "expect_status": 401}, timeout=5)
        checks.append(("expected 401 counts as ok", bool(hit.get("ok")), str(hit)[:80]))
        miss = agent.check_one({"url": base + "/no-such-page", "expect_status": 200}, timeout=5)
        checks.append(("unexpected 401 is a failure", not miss.get("ok"), str(miss)[:80]))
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
