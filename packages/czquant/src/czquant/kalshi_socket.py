"""WebSocket client that reads on the caller's thread.

websockets' threaded client receives on its own thread and wakes the caller for every message.
At a few thousand messages a second that handover costs more CPU than the messages do. This
drives the same library's protocol state machine directly on a blocking socket.
"""

from __future__ import annotations

import socket
import ssl
import time
from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext, suppress

from websockets.client import ClientProtocol
from websockets.extensions.permessage_deflate import ClientPerMessageDeflateFactory
from websockets.frames import Frame, Opcode
from websockets.protocol import State
from websockets.uri import parse_uri

_READ_BYTES = 262144  # a backlog is taken in few reads
_IO_TIMEOUT = 10.0  # connecting, the opening handshake and each send
_PING_SECONDS = 20.0  # ping this often, and give up when nothing at all arrives for this long afterwards


class DirectSocket:
    """An open connection. Use from one thread. Failures raise ConnectionClosed or ConnectionError."""

    def __init__(self, sock: socket.socket, protocol: ClientProtocol):
        self._sock, self._protocol = sock, protocol
        self._ready: deque[str] = deque()
        self._parts: list[bytes] = []
        self._pinged = self._heard = time.monotonic()

    def _flush(self) -> None:
        try:
            self._sock.settimeout(_IO_TIMEOUT)
            for data in self._protocol.data_to_send():
                if data:  # an empty chunk only marks the end of the stream
                    self._sock.sendall(data)
        except OSError as exc:  # also a timeout: part of a frame may have been sent
            raise ConnectionError("connection lost while sending") from exc

    def _read(self, timeout: float) -> None:
        """Take in one read. Raises TimeoutError when nothing arrives."""
        self._sock.settimeout(timeout)
        data = self._sock.recv(_READ_BYTES)
        if data:
            self._heard = time.monotonic()
            self._protocol.receive_data(data)
        else:
            self._protocol.receive_eof()
        for event in self._protocol.events_received():
            if isinstance(event, Frame) and event.opcode in (Opcode.TEXT, Opcode.BINARY, Opcode.CONT):
                self._parts.append(bytes(event.data))
                if event.fin:
                    self._ready.append(b"".join(self._parts).decode())
                    self._parts.clear()
        with suppress(ConnectionError) if self._protocol.state is not State.OPEN else nullcontext():
            self._flush()  # a peer that closed may not read the reply

    def handshake(self, headers: Mapping[str, str]) -> None:
        request = self._protocol.connect()
        for name, value in headers.items():
            request.headers[name] = value
        self._protocol.send_request(request)
        self._flush()
        deadline = time.monotonic() + _IO_TIMEOUT
        while self._protocol.state is State.CONNECTING:
            self._read(max(0.001, deadline - time.monotonic()))
            if self._protocol.handshake_exc is not None:
                raise self._protocol.handshake_exc

    def _keep_alive(self) -> None:
        now = time.monotonic()
        if self._protocol.state is not State.OPEN or now - self._pinged < _PING_SECONDS:
            return
        if self._heard < self._pinged:
            raise ConnectionError("connection is silent: no data or pong since the last ping")
        self._protocol.send_ping(b"")
        self._pinged = now
        self._flush()

    def send(self, message: str) -> None:
        if self._protocol.state is State.OPEN:
            self._protocol.send_text(message.encode())
            self._flush()

    def recv(self, timeout: float) -> str:
        """Return the next message, or raise TimeoutError. Messages received before a close come first."""
        if self._ready:
            return self._ready.popleft()
        deadline = time.monotonic() + timeout
        while True:
            if self._protocol.state is not State.OPEN:
                self._protocol.receive_eof()
                raise self._protocol.close_exc
            try:
                self._read(max(0.0001, deadline - time.monotonic()))
                self._keep_alive()
            except TimeoutError:
                self._keep_alive()  # after reading: data that waited out a local stall is not silence
                raise
            except ConnectionError:
                raise
            except OSError as exc:  # including ssl.SSLError
                raise ConnectionError("connection lost while receiving") from exc
            if self._ready:
                return self._ready.popleft()

    def close(self) -> None:
        with suppress(OSError):
            if self._protocol.state is State.OPEN:
                self._protocol.send_close(1000)
                self._flush()
        self._sock.close()


@contextmanager
def connect(url: str, *, additional_headers: Mapping[str, str], max_size: int) -> Iterator[DirectSocket]:
    """Open a ws:// or wss:// URL, verifying the server's certificate for wss."""
    uri = parse_uri(url)
    try:
        sock = socket.create_connection((uri.host, uri.port), timeout=_IO_TIMEOUT)
    except OSError as exc:
        raise ConnectionError("cannot reach the server") from exc
    try:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if uri.secure:
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=uri.host)
            stream = DirectSocket(sock, ClientProtocol(uri, max_size=max_size, extensions=[
                ClientPerMessageDeflateFactory(compress_settings={"memLevel": 5})]))
            stream.handshake(additional_headers)
        except OSError as exc:
            raise ConnectionError("opening handshake failed") from exc
    except BaseException:
        sock.close()
        raise
    try:
        yield stream
    finally:
        stream.close()
