"""Tests for the WebSocket write serializer."""

import threading

from utils.ws_socket import _SerializedSocket, serialize_writes


class PartialSocket:
    """Accepts at most ``chunk`` bytes per send(), like a full socket buffer."""

    def __init__(self, chunk=7):
        self.chunk = chunk
        self.written = bytearray()
        self.active = 0
        self.overlaps = 0

    def send(self, data):
        part = bytes(data[: self.chunk])
        self.written += part
        return len(part)

    def sendall(self, data):
        self.active += 1
        if self.active > 1:
            self.overlaps += 1
        view = memoryview(data)
        while view:
            view = view[self.send(view):]
        self.active -= 1

    def recv(self, n):
        return b"x" * n


class FakeWs:
    def __init__(self, sock):
        self.sock = sock


def test_send_writes_the_whole_frame():
    raw = PartialSocket()
    ws = serialize_writes(FakeWs(raw))
    assert ws.sock.send(b"a" * 100) == 100
    assert bytes(raw.written) == b"a" * 100


def test_other_socket_calls_pass_through():
    ws = serialize_writes(FakeWs(PartialSocket()))
    assert ws.sock.recv(3) == b"xxx"


def test_wrapping_twice_keeps_one_wrapper():
    ws = serialize_writes(FakeWs(PartialSocket()))
    first = ws.sock
    assert serialize_writes(ws).sock is first
    assert isinstance(first, _SerializedSocket)


def test_objects_without_a_socket_are_left_alone():
    class NoSock:
        pass

    obj = NoSock()
    assert serialize_writes(obj) is obj
    assert serialize_writes(FakeWs(None)).sock is None


def test_writers_take_turns_and_frames_stay_whole():
    raw = PartialSocket(chunk=3)
    ws = serialize_writes(FakeWs(raw))

    def writer(byte):
        for _ in range(200):
            ws.sock.send(bytes([byte]) * 30)

    threads = [threading.Thread(target=writer, args=(b,)) for b in (65, 66, 67)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert raw.overlaps == 0
    data = bytes(raw.written)
    assert len(data) == 3 * 200 * 30
    assert all(len(set(data[i:i + 30])) == 1 for i in range(0, len(data), 30))
