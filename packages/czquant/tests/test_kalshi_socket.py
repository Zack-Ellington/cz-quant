"""Drive the direct socket against the websockets library's own server on this machine."""

import socket
import time
from contextlib import contextmanager
from threading import Thread

import pytest
from czquant import kalshi_socket
from websockets.client import ClientProtocol
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.protocol import State
from websockets.sync.server import serve
from websockets.uri import parse_uri


@contextmanager
def client(handler, **options):
    with serve(handler, "127.0.0.1", 0, **options) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        port = server.socket.getsockname()[1]
        try:
            with kalshi_socket.connect(f"ws://127.0.0.1:{port}/path", additional_headers={"x-test": "signed"},
                                       max_size=2**20) as stream:
                yield stream
        finally:
            server.shutdown()


@pytest.mark.parametrize("compression", [None, "deflate"])
def test_messages_arrive_in_order_whole_and_before_the_close(compression):
    expected = [f'{{"seq":{i},"name":"é"}}' for i in range(5000)] + ["ab" * 40_000, "part one, part two"]

    def handler(ws):
        assert ws.request.path == "/path" and ws.request.headers["x-test"] == "signed"
        assert ws.recv() == "subscribe"
        for message in expected[:-1]:
            ws.send(message)
        ws.send(iter(["part one, ", "part two"]))
        ws.close(1011, "restart")

    with client(handler, compression=compression) as stream:
        stream.send("subscribe")
        assert [stream.recv(10) for _ in expected] == expected
        with pytest.raises(ConnectionClosed) as closed:
            stream.recv(10)
        assert closed.value.rcvd and closed.value.rcvd.code == 1011
        with pytest.raises(ConnectionClosed):
            stream.recv(10)


def test_quiet_wait_times_out_and_the_connection_stays_usable():
    with client(lambda ws: ws.send(ws.recv())) as stream:
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            stream.recv(0.05)
        assert time.monotonic() - start >= 0.04
        stream.send("hello")
        assert stream.recv(10) == "hello"


def test_server_pings_are_answered_and_own_pings_keep_a_quiet_connection(monkeypatch):
    monkeypatch.setattr(kalshi_socket, "_PING_SECONDS", 0.3)

    def handler(ws):
        assert ws.ping().wait(10)
        ws.send("ponged")
        ws.recv()

    with client(handler, ping_interval=None) as stream:
        assert stream.recv(10) == "ponged"
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            with pytest.raises(TimeoutError):
                stream.recv(0.05)


def test_silent_or_dropped_connection_raises(monkeypatch):
    monkeypatch.setattr(kalshi_socket, "_PING_SECONDS", 0.1)
    near, far = socket.socketpair()
    with near, far:
        protocol = ClientProtocol(parse_uri("ws://x/"), state=State.OPEN)
        stream = kalshi_socket.DirectSocket(near, protocol)
        with pytest.raises(ConnectionError, match="silent"):
            for _ in range(100):
                try:
                    stream.recv(0.05)
                except TimeoutError:
                    continue
    near, far = socket.socketpair()
    with near:
        protocol = ClientProtocol(parse_uri("ws://x/"), state=State.OPEN)
        far.close()
        with pytest.raises((ConnectionClosed, ConnectionError)):
            kalshi_socket.DirectSocket(near, protocol).recv(5)


def test_refused_and_rejected_connections_raise():
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
        with pytest.raises(ConnectionError), kalshi_socket.connect(
                f"ws://127.0.0.1:{port}/", additional_headers={}, max_size=1000):
            pass
    with pytest.raises(InvalidStatus), client(
            lambda ws: None, process_request=lambda ws, request: ws.respond(401, "no")):
        pass


def test_data_that_waited_out_a_local_stall_is_not_silence(monkeypatch):
    monkeypatch.setattr(kalshi_socket, "_PING_SECONDS", 0.1)
    near, far = socket.socketpair()
    with near, far:
        stream = kalshi_socket.DirectSocket(near, ClientProtocol(parse_uri("ws://x/"), state=State.OPEN))
        time.sleep(0.15)
        with pytest.raises(TimeoutError):
            stream.recv(0.01)  # sends a ping
        far.sendall(b"\x81\x02ok")
        time.sleep(0.15)
        assert stream.recv(1) == "ok"
