"""Minimal RFC 6455 WebSocket client (stdlib only) for Chrome DevTools on 127.0.0.1.

Only what CDP needs: ws:// to the loopback host, text frames, ping/pong, close,
fragmented messages. Client frames are masked as the RFC requires. No TLS, no proxies,
and no Origin header (Chrome 111+ rejects CDP sockets that carry an untrusted Origin).
"""
import base64
import hashlib
import os
import socket
import struct
from urllib.parse import urlsplit

from .config import LOOPBACK, ChromeAgentError

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MESSAGE = 64 * 1024 * 1024  # screenshots of big pages can be tens of MB


class WebSocketTimeout(ChromeAgentError):
    def __init__(self, message="websocket read timed out"):
        super().__init__(message, "timeout")


class WebSocketClosed(ChromeAgentError):
    def __init__(self, message="websocket closed"):
        super().__init__(message, "browser_gone")


def check_loopback_url(url):
    parts = urlsplit(url)
    if parts.scheme != "ws" or parts.hostname not in (LOOPBACK, "localhost"):
        raise ChromeAgentError("refusing non-loopback websocket url", "unsafe_host")
    return parts


class WebSocket(object):
    def __init__(self, url, timeout=30.0):
        parts = check_loopback_url(url)
        port = parts.port or 80
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        self.sock = socket.create_connection((LOOPBACK, port), timeout=timeout)
        self._buf = bytearray()
        self.closed = False
        try:
            self._handshake("%s:%d" % (LOOPBACK, port), path)
        except Exception:
            self.sock.close()
            raise

    # -- handshake ---------------------------------------------------------------------
    def _handshake(self, host, path):
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = ("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (path, host, key))
        self.sock.sendall(request.encode("ascii"))
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WebSocketClosed("connection closed during websocket handshake")
            head += chunk
            if len(head) > 65536:
                raise ChromeAgentError("websocket handshake header too large", "protocol")
        head, _, rest = head.partition(b"\r\n\r\n")
        self._buf = bytearray(rest)
        lines = head.decode("latin-1").split("\r\n")
        status = lines[0].split(" ", 2)
        if len(status) < 2 or not status[0].startswith("HTTP/1.") or status[1] != "101":
            raise ChromeAgentError("websocket upgrade refused: %s" % lines[0], "protocol")
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(hashlib.sha1((key + _GUID).encode("ascii")).digest()).decode("ascii")
        if headers.get("upgrade", "").lower() != "websocket" or headers.get("sec-websocket-accept") != expected:
            raise ChromeAgentError("websocket accept key mismatch", "protocol")

    # -- io ------------------------------------------------------------------------------
    def settimeout(self, seconds):
        self.sock.settimeout(seconds)

    def _recv_exact(self, n):
        while len(self._buf) < n:
            try:
                chunk = self.sock.recv(min(1 << 20, max(65536, n - len(self._buf))))
            except socket.timeout:
                raise WebSocketTimeout() from None
            except OSError as exc:
                raise WebSocketClosed("websocket read failed: %s" % exc) from None
            if not chunk:
                self.closed = True
                raise WebSocketClosed()
            self._buf += chunk  # bytearray: amortized O(1) append
        data = bytes(self._buf[:n])
        del self._buf[:n]
        return data

    def _send_frame(self, opcode, payload):
        header = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack("!Q", n)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload)) if n < 4096 else _xor(payload, mask)
        try:
            self.sock.sendall(header + mask + masked)
        except OSError as exc:
            self.closed = True
            raise WebSocketClosed("websocket send failed: %s" % exc) from None

    def send(self, text):
        if self.closed:
            raise WebSocketClosed()
        self._send_frame(0x1, text.encode("utf-8"))

    def recv(self):
        """Return the next complete text (or binary, decoded) message."""
        parts = []
        total = 0
        while True:
            b1, b2 = self._recv_exact(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            if b1 & 0x70 or opcode in (3, 4, 5, 6, 7) or opcode > 0xA:
                raise ChromeAgentError("malformed websocket frame (reserved bits or opcode)", "protocol")
            n = b2 & 0x7F
            if opcode >= 0x8 and (n > 125 or not fin):
                raise ChromeAgentError("malformed websocket control frame", "protocol")
            if n == 126:
                n = struct.unpack("!H", self._recv_exact(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if b2 & 0x80 else None
            if n > MAX_MESSAGE or total + n > MAX_MESSAGE:
                raise ChromeAgentError("websocket message too large", "protocol")
            payload = self._recv_exact(n)
            if mask:
                payload = _xor(payload, mask)
            if opcode == 0x8:
                try:
                    self._send_frame(0x8, payload[:2])  # echo the close (RFC 6455 5.5.1)
                except ChromeAgentError:
                    pass
                self.closed = True
                raise WebSocketClosed()
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            parts.append(payload)
            total += n
            if fin:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        if not self.closed:
            try:
                self._send_frame(0x8, struct.pack("!H", 1000))
            except Exception:
                pass
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass


def _xor(data, mask):
    # fast path: XOR as big integers
    n = len(data)
    if not n:
        return b""
    reps = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "little") ^ int.from_bytes(reps, "little")).to_bytes(n, "little")
