"""A very small WebSocket client (RFC 6455), standard library only.

WAHA can push its events over a WebSocket at /ws. Listening this way needs
no change on the WAHA server, which is why the connection uses it. Only what
is needed is here: connect, read text messages, answer pings, notice a dead
line. Nothing is ever sent to WAHA over this socket except ping and pong.
"""

from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct
import time
import urllib.parse

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MESSAGE_BYTES = 8 * 1024 * 1024


class WsError(Exception):
    """The WebSocket could not be opened or broke."""


def connect(url: str, headers: dict[str, str] | None = None, timeout: float = 20.0,
            max_idle_timeouts: int = 3) -> "WebSocket":
    """Open ws:// or wss://. Error texts never contain the URL (it may hold a key)."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("ws", "wss") or not parts.hostname:
        raise WsError("the WebSocket address must start with ws:// or wss://")
    port = parts.port or (443 if parts.scheme == "wss" else 80)
    try:
        sock = socket.create_connection((parts.hostname, port), timeout=timeout)
        if parts.scheme == "wss":
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=parts.hostname)
    except OSError as err:
        raise WsError(f"could not connect ({type(err).__name__})") from None
    ws = WebSocket(sock, max_idle_timeouts)
    try:
        ws._handshake(parts, headers or {})
    except BaseException:
        ws.close()
        raise
    return ws


class WebSocket:
    def __init__(self, sock: socket.socket, max_idle_timeouts: int = 3):
        self._sock, self._buffer, self._idle, self._max_idle = sock, b"", 0, max_idle_timeouts
        self.closed = False
        self.last_heard = time.time()  # when the server last sent anything at all
        self.on_idle = None  # called when the line is quiet but shown to be open (a timeout passed, or a ping/pong came)
        self.close_note = ""  # the code and reason the server gave when it closed

    def _handshake(self, parts: urllib.parse.SplitResult, headers: dict[str, str]) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
        host = parts.hostname + (f":{parts.port}" if parts.port else "")
        lines = [f"GET {path} HTTP/1.1", f"Host: {host}", "Upgrade: websocket", "Connection: Upgrade",
                 f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
        lines += [f"{name}: {value}" for name, value in headers.items()]
        self._sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        while b"\r\n\r\n" not in self._buffer:
            if len(self._buffer) > 65536:
                raise WsError("the answer to the WebSocket request was too long")
            self._more(ping_when_idle=False)
        head, self._buffer = self._buffer.split(b"\r\n\r\n", 1)
        rows = head.decode("latin-1").split("\r\n")
        status = rows[0].split(" ")
        if len(status) < 2 or status[1] != "101":
            raise WsError(f"the server refused the WebSocket ({status[1] if len(status) > 1 else 'no status'})")
        answer = {k.strip().lower(): v.strip() for k, _, v in (r.partition(":") for r in rows[1:])}
        expected = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
        if answer.get("sec-websocket-accept") != expected:
            raise WsError("the server's WebSocket answer did not match")

    def recv(self) -> str | None:
        """The next text message. None when the server closed the socket."""
        message, opcode = b"", None
        while True:
            first, second = self._read(2)
            fin, code, length = first & 0x80, first & 0x0F, second & 0x7F
            if second & 0x80:
                raise WsError("the server sent a masked frame")
            if length == 126:
                length = struct.unpack(">H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read(8))[0]
            if length + len(message) > MAX_MESSAGE_BYTES:
                raise WsError("a WebSocket message was too large")
            data = self._read(length)
            if code == 0x8:  # close
                if len(data) >= 2:
                    reason = data[2:].decode("utf-8", "replace")[:80]
                    self.close_note = f"code {struct.unpack('>H', data[:2])[0]}" + (f", {reason}" if reason else "")
                try:
                    self._send(0x8, data[:2])
                except WsError:
                    pass  # the server has already gone; that is fine
                self.close()
                return None
            if code == 0x9:  # ping -> pong
                self._send(0xA, data)
            if code in (0x9, 0xA):  # ping or pong: the server is alive and the line is open
                if self.on_idle is not None:
                    self.on_idle()
                continue
            if code in (0x1, 0x2):
                message, opcode = data, code
            elif code == 0x0 and opcode is not None:
                message += data
            else:
                raise WsError("the server sent a frame that makes no sense here")
            if fin:
                if opcode == 0x1:
                    return message.decode("utf-8", "replace")
                message, opcode = b"", None  # binary: not used by WAHA, skip

    def close(self) -> None:
        self.closed = True
        try:
            self._sock.close()
        except OSError:
            pass

    # --- plumbing ---------------------------------------------------------
    def _read(self, count: int) -> bytes:
        while len(self._buffer) < count:
            self._more()
        data, self._buffer = self._buffer[:count], self._buffer[count:]
        return data

    def _more(self, ping_when_idle: bool = True) -> None:
        try:
            chunk = self._sock.recv(65536)
        except (socket.timeout, TimeoutError):
            # Nothing arrived for a while. Ask the server for a sign of life;
            # after a few silent rounds the line is treated as dead.
            self._idle += 1
            if self._idle > self._max_idle or not ping_when_idle:
                raise WsError("the WebSocket went silent") from None
            self._send(0x9, b"")
            if self.on_idle is not None:
                self.on_idle()
            return
        except OSError as err:
            raise WsError(f"the WebSocket broke ({type(err).__name__})") from None
        if not chunk:
            raise WsError("the server dropped the WebSocket")
        self._idle = 0
        self.last_heard = time.time()
        self._buffer += chunk

    def _send(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        try:
            self._sock.sendall(bytes([0x80 | opcode, 0x80 | len(payload)]) + mask + masked)
        except OSError as err:
            raise WsError(f"the WebSocket broke ({type(err).__name__})") from None
