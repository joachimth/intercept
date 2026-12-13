"""Make a simple-websocket connection safe to write from more than one place.

simple-websocket writes to its socket from two places: the caller's
``ws.send()`` and its own background thread, which answers pings and close
frames.  It writes with ``socket.send()`` and ignores the return value.

Under gunicorn's gevent worker that breaks as soon as the client reads slower
than the server writes (a waterfall over Wi-Fi or a VPN, a busy browser tab):

* ``send()`` on a full socket buffer writes only part of the frame.  The rest
  is dropped, the client sees a corrupt frame and closes with
  ``1002 WebSocket Protocol Error``.
* While one greenlet waits for the socket to become writable, a write from
  the other raises ``ConcurrentObjectUseError`` and kills the connection's
  background thread, leaving a dead connection that holds the receiver.

``serialize_writes(ws)`` wraps the socket so every write sends the whole
frame and writers take turns.
"""

from __future__ import annotations

import threading
import time
from typing import Any


class _SerializedSocket:
    """Socket proxy: ``send`` writes everything, one writer at a time."""

    def __init__(self, sock: Any) -> None:
        self._sock = sock
        self._write_lock = threading.Lock()

    def send(self, data: bytes, *args: Any) -> int:
        self.sendall(data, *args)
        return len(data)

    def sendall(self, data: bytes, *args: Any) -> None:
        with self._write_lock:
            self._sock.sendall(data, *args)
        # Let a waiting writer in: a sender in a tight loop would otherwise
        # take the lock straight back and starve the ping/close replies.
        time.sleep(0)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


def serialize_writes(ws: Any) -> Any:
    """Wrap ``ws.sock`` once; returns ``ws``.  Safe on anything without a socket."""
    sock = getattr(ws, "sock", None)
    if sock is None or isinstance(sock, _SerializedSocket) or not hasattr(sock, "sendall"):
        return ws
    try:
        ws.sock = _SerializedSocket(sock)
    except AttributeError:
        pass
    return ws
