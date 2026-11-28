"""Тест настоящего терминала: рукопожатие WebSocket, эхо через PTY/pipe, resize.

Работает на любой ОС: коллектор запускается с --terminal-command, поэтому вместо
ssh запускается эхо-команда. Проверяется весь путь: HTTP → WS → процесс → кадры.
Запуск: python3 tests/terminal_test.py
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "collector"))

TOKEN = "terminal-test-token-0123456789"
checks: list[tuple[str, bool, str]] = []


def http(url: str, headers: dict | None = None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as exc:
        return 0, str(exc)


def ws_connect(host: str, port: int, path: str, token: str):
    sock = socket.create_connection((host, port), timeout=10)
    key = base64.b64encode(os.urandom(16)).decode()
    request = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        f"Authorization: Bearer {token}\r\n\r\n"
    )
    sock.sendall(request.encode())
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = sock.recv(4096)
        if not chunk:
            break
        head += chunk
    status_line = head.split(b"\r\n", 1)[0].decode("utf-8", "replace")
    expected = base64.b64encode(
        hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
    ).decode()
    return sock, status_line, head.decode("utf-8", "replace"), expected


def send_client_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    mask = os.urandom(4)
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header += struct.pack("!H", length)
    else:
        header.append(0x80 | 127)
        header += struct.pack("!Q", length)
    header += mask
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def recv_frame(sock: socket.socket, timeout: float = 5.0):
    sock.settimeout(timeout)
    header = sock.recv(2)
    if len(header) < 2:
        return None, b""
    opcode = header[0] & 0x0F
    length = header[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", sock.recv(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", sock.recv(8))[0]
    payload = b""
    while len(payload) < length:
        chunk = sock.recv(length - len(payload))
        if not chunk:
            break
        payload += chunk
    return opcode, payload


def read_until(sock: socket.socket, marker: bytes, deadline: float = 8.0) -> bytes:
    end = time.time() + deadline
    data = b""
    while time.time() < end and marker not in data:
        try:
            opcode, payload = recv_frame(sock, timeout=1.0)
        except (TimeoutError, OSError):
            continue
        if opcode is None or opcode == 0x8:
            break
        if opcode in (0x2, 0x1, 0x0):
            data += payload
    return data


def drain(sock: socket.socket, quiet: float = 0.4) -> bytes:
    """Съесть всё, что уже прилетело: в PTY ввод эхо-отдаётся дважды (строковый
    режим + программа), и хвост может прийти уже после следующей отправки."""
    data = b""
    while True:
        try:
            opcode, payload = recv_frame(sock, timeout=quiet)
        except (TimeoutError, OSError):
            return data
        if opcode is None or opcode == 0x8:
            return data
        data += payload


def expect(sock: socket.socket, marker: bytes, deadline: float = 8.0) -> bytes:
    """Сначала собираем уже пришедшее, затем ждём маркер в остатке.

    Важно: слитые байты не выбрасываем — иначе первый же drain съест баннер
    и проверка «процесс стартовал» ложно провалится.
    """
    data = drain(sock)
    if marker in data:
        return data
    return data + read_until(sock, marker, deadline)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    import terminal  # noqa: E402

    data = Path.home() / "dshmon-terminal" if os.name == "nt" else Path("/tmp/dshmon-terminal")
    subprocess.run([sys.executable, "-c", "import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)",
                    str(data)], check=False)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    cmd = json.dumps(terminal.simulate_command())
    proc = subprocess.Popen([sys.executable, str(ROOT / "collector" / "collector.py"),
                             "--data", str(data), "--port", str(port), "--token", TOKEN,
                             "--bind", "127.0.0.1", "--simulate-ssh",
                             "--terminal-command", cmd],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    base = f"http://127.0.0.1:{port}"
    auth = {"Authorization": f"Bearer {TOKEN}"}
    sock = None
    try:
        for _ in range(60):
            if http(base + "/healthz")[0] == 200:
                break
            if proc.poll() is not None:
                print("collector exited:", (proc.stderr.read() or b"").decode("utf-8", "replace")[-500:])
                return 1
            time.sleep(0.1)
        else:
            print("collector did not start")
            return 1

        status, page = http(base + "/host/local/term", headers=auth)
        checks.append(("страница терминала подключает xterm.css", "xterm.css" in page, ""))
        checks.append(("страница терминала отдаётся",
                       status == 200 and "xterm.js" in page and "/term/" in page, str(status)))

        for asset, needle in (("xterm.js", "Terminal"), ("xterm.css", "xterm"), ("addon-fit.js", "FitAddon")):
            status, body = http(f"{base}/assets/{asset}")
            checks.append((f"ассет {asset} доступен", status == 200 and needle in body, str(status)))
        status, _ = http(f"{base}/assets/../collector.py")
        checks.append(("обход пути в ассетах закрыт", status in (400, 404), str(status)))

        sock, status_line, head, expected = ws_connect("127.0.0.1", port, "/term/local/ws", TOKEN)
        checks.append(("рукопожатие WS → HTTP/1.1 101", status_line.startswith("HTTP/1.1 101"), status_line))
        checks.append(("Sec-WebSocket-Accept корректен", expected in head, ""))

        wait = expect(sock, b"TERM READY")
        checks.append(("процесс стартовал и печатает", b"TERM READY" in wait, wait[:60].decode("utf-8", "replace")))

        send_client_frame(sock, 0x2, b"ping-42\n")
        echoed = expect(sock, b"ping-42")
        checks.append(("ввод доходит и возвращается", b"ping-42" in echoed, echoed[:80].decode("utf-8", "replace")))

        send_client_frame(sock, 0x1, json.dumps({"t": "resize", "c": 120, "r": 40}).encode())
        send_client_frame(sock, 0x2, b"after-resize\n")
        after = expect(sock, b"after-resize")
        checks.append(("resize не ломает сессию", b"after-resize" in after, after[:80].decode("utf-8", "replace")))

        sock2, status_line2, _, _ = ws_connect("127.0.0.1", port, "/term/local/ws", "wrong-token")
        checks.append(("WS без валидного токена отклонён",
                       "101" not in status_line2 and ("401" in status_line2 or "429" in status_line2),
                       status_line2))
        sock2.close()
    finally:
        if sock:
            try:
                sock.close()
            except OSError:
                pass
        # даём серверу дописать аудит после закрытия сокета
        audit = data / "audit.jsonl"
        for _ in range(40):
            if audit.exists() and "terminal.session" in audit.read_text(encoding="utf-8", errors="replace"):
                break
            time.sleep(0.1)
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    audit = data / "audit.jsonl"
    checks.append(("сессия записана в аудит",
                   audit.exists() and "terminal.session" in audit.read_text(encoding="utf-8", errors="replace"),
                   ""))

    failed = 0
    for name, ok, detail in checks:
        print(("OK   " if ok else "FAIL ") + name + (f"  [{detail}]" if not ok else ""))
        failed += 0 if ok else 1
    print(f"\n{len(checks) - failed}/{len(checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
