"""Настоящий терминал: PTY + WebSocket, без внешних зависимостей.

Как работает:
  * браузер открывает /term/<host>/ws, сервер отвечает 101 и спавнит процесс;
  * на POSIX процесс получает **настоящий pty** (pty.openpty + TIOCSWINSZ), поэтому
    работают vim, htop, less, цвета и управляющие последовательности;
  * байты гоняются в обе стороны: binary-кадр от клиента = нажатия, binary-кадр
    серверу = вывод; text-кадр = управление ({"t":"resize"});
  * для хостов команда — `ssh -tt` с ключом из реестра коллектора, для самого
    коллектора — локальный `$SHELL -l`;
  * на Windows pty нет: там используется pipe-режим (нужен только для тестов).

Терминал не логирует нажатия: в audit.jsonl попадает только факт открытия сессии
(хост, размер, длительность, код возврата).
"""

from __future__ import annotations

import json
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

import ssh as sshmod
import ws

HAVE_PTY = hasattr(os, "openpty")
if HAVE_PTY:  # pragma: no cover - зависит от ОС
    import fcntl
    import pty
    import termios


def shell_command() -> list[str]:
    return [os.environ.get("SHELL") or shutil.which("bash") or "/bin/sh", "-l"]


def build_ssh_command(data_dir: Path, host: str) -> list[str] | None:
    target = sshmod.target_of(data_dir, host)
    if not target:
        return None
    known = data_dir / "known_hosts"
    return [
        "ssh", "-tt", "-i", target["key"], "-p", str(target["port"]),
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"UserKnownHostsFile={known}",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=30",
        f"{target['user']}@{target['address']}",
    ]


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    if not HAVE_PTY:
        return
    cols = max(20, min(400, int(cols or 80)))
    rows = max(5, min(200, int(rows or 24)))
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except OSError:
        pass


def _serve_pipes(handler, proc: subprocess.Popen, stats: dict) -> None:
    """Без pty (Windows): select с пайпами не работает, поэтому потоки.

    Сокет держим блокирующим и читаем кадры в отдельном потоке: иначе таймаут
    посреди кадра рвёт синхронизацию парсера.
    """
    import queue
    import threading

    stop = threading.Event()
    inbound: queue.Queue[bytes] = queue.Queue()

    def pump_output() -> None:
        while not stop.is_set():
            try:
                chunk = proc.stdout.read(4096)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            if not ws.send_binary(handler.wfile, chunk):
                break
        stop.set()

    def pump_input() -> None:
        sock = handler.connection
        sock.settimeout(None)
        while not stop.is_set():
            try:
                frame = ws.recv_frame_sock(sock)
            except OSError:
                break
            if frame is None:
                break
            opcode, payload = frame
            if opcode == ws.OP_CLOSE:
                break
            if opcode == ws.OP_PING:
                ws.send_frame(handler.wfile, ws.OP_PONG, payload)
                continue
            if opcode == ws.OP_TEXT:
                try:
                    control = json.loads(payload.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if control.get("t") == "resize":
                    stats["cols"] = int(control.get("c", stats["cols"]))
                    stats["rows"] = int(control.get("r", stats["rows"]))
                continue
            if opcode in (ws.OP_BINARY, ws.OP_CONT) and payload:
                inbound.put(payload)
        stop.set()

    out_thread = threading.Thread(target=pump_output, daemon=True)
    in_thread = threading.Thread(target=pump_input, daemon=True)
    out_thread.start()
    in_thread.start()
    try:
        while not stop.is_set():
            try:
                payload = inbound.get(timeout=0.2)
            except queue.Empty:
                if proc.poll() is not None:
                    break
                continue
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
            except (OSError, ValueError):
                break
    finally:
        stop.set()
        out_thread.join(timeout=2)
        in_thread.join(timeout=2)


def serve(handler, data_dir: Path, host: str, command_override: list[str] | None = None) -> None:
    """Отдаёт одну терминальную сессию. Возвращается при закрытии сокета."""
    if not ws.handshake(handler):
        return

    if command_override:
        command = command_override
    elif host in ("local", "this"):
        command = shell_command()
    else:
        command = build_ssh_command(data_dir, host)
        if command is None:
            ws.send_json(handler.wfile, {"t": "error",
                                         "message": f"для хоста {host} не заведён SSH-ключ"})
            ws.send_close(handler.wfile, 1008, "no key")
            return

    stats = {"cols": 100, "rows": 30}
    started = time.time()
    code = None
    proc: subprocess.Popen | None = None
    try:
        if HAVE_PTY:
            master, slave = pty.openpty()
            _set_winsize(slave, stats["cols"], stats["rows"])
            proc = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave,
                                    preexec_fn=os.setsid, close_fds=True,
                                    env={**os.environ, "TERM": "xterm-256color"})
            os.close(slave)
            out_fd: int = master
            sock = handler.connection
            sock.setblocking(False)
            alive = True
            while alive:
                readable, _, error = select.select([sock, out_fd], [], [sock, out_fd], 0.5)
                if error:
                    break
                if out_fd in readable:
                    try:
                        chunk = os.read(out_fd, 65536)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        break
                    if not ws.send_binary(handler.wfile, chunk):
                        break
                if sock in readable:
                    frame = ws.recv_frame_sock(handler.connection)
                    if frame is None:
                        break
                    opcode, payload = frame
                    if opcode == ws.OP_CLOSE:
                        break
                    if opcode == ws.OP_PING:
                        ws.send_frame(handler.wfile, ws.OP_PONG, payload)
                        continue
                    if opcode == ws.OP_TEXT:
                        try:
                            control = json.loads(payload.decode("utf-8", "replace"))
                        except ValueError:
                            continue
                        if control.get("t") == "resize":
                            stats["cols"] = int(control.get("c", stats["cols"]))
                            stats["rows"] = int(control.get("r", stats["rows"]))
                            _set_winsize(out_fd, stats["cols"], stats["rows"])
                        continue
                    if opcode in (ws.OP_BINARY, ws.OP_CONT) and payload:
                        os.write(out_fd, payload)
                if proc.poll() is not None:
                    try:
                        while True:
                            chunk = os.read(out_fd, 65536)
                            if not chunk:
                                break
                            ws.send_binary(handler.wfile, chunk)
                    except OSError:
                        pass
                    break
        else:
            proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, bufsize=0,
                                    env={**os.environ, "TERM": "xterm-256color"})
            _serve_pipes(handler, proc, stats)
    except (OSError, ValueError):
        pass
    finally:
        try:
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except (OSError, ValueError):
            pass
        code = None if proc is None else proc.returncode
        ws.send_json(handler.wfile, {"t": "exit", "code": code})
        ws.send_close(handler.wfile)
        sshmod.audit(data_dir, {"event": "terminal.session", "host": host,
                                "cols": stats["cols"], "rows": stats["rows"], "code": code,
                                "seconds": round(time.time() - started, 1)})


ECHO_PROGRAM = (
    "import sys\n"
    "sys.stdout.write('TERM READY\\n')\n"
    "sys.stdout.flush()\n"
    "while True:\n"
    "    data = sys.stdin.buffer.read(1)\n"
    "    if not data:\n"
    "        break\n"
    "    sys.stdout.write(data.decode('utf-8', 'replace'))\n"
    "    sys.stdout.flush()\n"
)


def simulate_command() -> list[str]:
    """Команда для автотестов: печатает баннер и эхо.

    Одинаково на всех ОС: через pty (Linux) и через пайпы (Windows) должен
    приходить один и тот же ответ, иначе тест проверяет разное поведение.
    """
    return [sys.executable, "-c", ECHO_PROGRAM]
