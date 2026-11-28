"""Минимальная реализация серверной стороны WebSocket (RFC 6455) на stdlib.

Зачем свой: коллектор принципиально без зависимостей, а тянуть aiohttp/websockets
ради одного терминала — против правила проекта. Здесь только то, что нужно:
рукопожатие, кадры text/binary, ping/pong, close, маскирование от клиента.
"""

from __future__ import annotations

import base64
import hashlib
import json
import struct

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
MAX_FRAME = 4 * 1024 * 1024


def accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key.strip() + GUID).encode()).digest()
    return base64.b64encode(digest).decode()


def is_upgrade(headers) -> bool:
    return (headers.get("Upgrade", "").lower() == "websocket"
            and "upgrade" in (headers.get("Connection", "").lower()))


def handshake(handler) -> bool:
    """Отвечает 101 Switching Protocols. Возвращает False, если запрос не WS."""
    key = handler.headers.get("Sec-WebSocket-Key")
    if not key or not is_upgrade(handler.headers):
        handler.send_response(400)
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return False
    handler.send_response(101, "Switching Protocols")
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", accept_key(key))
    handler.end_headers()
    handler.wfile.flush()
    return True


def _read_exactly(rfile, count: int) -> bytes | None:
    data = b""
    while len(data) < count:
        chunk = rfile.read(count - len(data))
        if not chunk:
            return None
        data += chunk
    return data


def recv_frame(rfile) -> tuple[int, bytes] | None:
    """Читает один кадр (без фрагментации: для терминала её хватает).

    Возвращает (opcode, payload) или None при закрытии/ошибке.
    """
    header = _read_exactly(rfile, 2)
    if header is None:
        return None
    fin = header[0] & 0x80
    opcode = header[0] & 0x0F
    masked = header[1] & 0x80
    length = header[1] & 0x7F
    if length == 126:
        extra = _read_exactly(rfile, 2)
        if extra is None:
            return None
        length = struct.unpack("!H", extra)[0]
    elif length == 127:
        extra = _read_exactly(rfile, 8)
        if extra is None:
            return None
        length = struct.unpack("!Q", extra)[0]
    if length > MAX_FRAME:
        return None
    mask = _read_exactly(rfile, 4) if masked else b""
    if masked and mask is None:
        return None
    payload = _read_exactly(rfile, length) if length else b""
    if payload is None:
        return None
    if masked:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    if fin:
        return opcode, payload
    return opcode, payload  # фрагментацию не собираем: терминал шлёт мелкими кадрами


def _recv_exactly_sock(sock, count: int) -> bytes | None:
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            return None
        data += chunk
    return data


def recv_frame_sock(sock) -> tuple[int, bytes] | None:
    """То же, что recv_frame, но читает прямо из сокета.

    Нужно там, где чередуются таймауты и чтение: буферизованный rfile на таймауте
    возвращает пустые байты и выглядит как EOF, из-за чего соединение закрывалось.
    """
    header = _recv_exactly_sock(sock, 2)
    if header is None:
        return None
    opcode = header[0] & 0x0F
    masked = header[1] & 0x80
    length = header[1] & 0x7F
    if length == 126:
        extra = _recv_exactly_sock(sock, 2)
        if extra is None:
            return None
        length = struct.unpack("!H", extra)[0]
    elif length == 127:
        extra = _recv_exactly_sock(sock, 8)
        if extra is None:
            return None
        length = struct.unpack("!Q", extra)[0]
    if length > MAX_FRAME:
        return None
    mask = _recv_exactly_sock(sock, 4) if masked else b""
    if masked and mask is None:
        return None
    payload = _recv_exactly_sock(sock, length) if length else b""
    if payload is None:
        return None
    if masked:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload


def send_frame(wfile, opcode: int, payload: bytes = b"") -> bool:
    header = bytearray()
    header.append(0x80 | opcode)
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header += struct.pack("!H", length)
    else:
        header.append(127)
        header += struct.pack("!Q", length)
    try:
        wfile.write(bytes(header) + payload)
        wfile.flush()
        return True
    except (OSError, ValueError):
        return False


def send_binary(wfile, payload: bytes) -> bool:
    return send_frame(wfile, OP_BINARY, payload)


def send_text(wfile, text: str) -> bool:
    return send_frame(wfile, OP_TEXT, text.encode())


def send_json(wfile, payload: dict) -> bool:
    return send_text(wfile, json.dumps(payload, separators=(",", ":")))


def send_close(wfile, code: int = 1000, reason: str = "") -> None:
    send_frame(wfile, OP_CLOSE, struct.pack("!H", code) + reason.encode()[:120])
