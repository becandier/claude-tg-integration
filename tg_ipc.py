#!/usr/bin/env python3
"""Zero-latency local Unix domain socket wakeup & event bus for tg-integration."""

from __future__ import annotations

import json
import os
import selectors
import socket
import threading
from typing import Any

STATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state")
SOCK_PATH = os.path.join(STATE_DIR, "events.sock")


def notify_watcher(event: str, **payload: Any) -> bool:
    """Fire-and-forget datagram wakeup to the running watcher (<1ms, never blocks CLI hooks)."""
    path = SOCK_PATH
    if not path or len(path.encode("utf-8")) >= 100 or not os.path.exists(path):
        return False
    body = json.dumps({"event": event, **payload}, ensure_ascii=False).encode("utf-8")[:8192]
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        sock.setblocking(False)
        sock.sendto(body, path)
        return True
    except OSError:
        return False
    finally:
        sock.close()


class EventBus:
    """Receives local hook datagrams and thread wakeups so the supervisor never polls blindly."""

    def __init__(self, path: str = SOCK_PATH):
        self.path = path
        self._sock: socket.socket | None = None
        self._r_fd, self._w_fd = os.pipe()
        os.set_blocking(self._r_fd, False)
        os.set_blocking(self._w_fd, False)
        self._selector = selectors.DefaultSelector()
        self._selector.register(self._r_fd, selectors.EVENT_READ, "pipe")
        self._lock = threading.Lock()
        self._closed = False

    def start(self) -> None:
        if not self.path or len(self.path.encode("utf-8")) >= 100:
            return
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        except OSError:
            return
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            sock.bind(self.path)
            os.chmod(self.path, 0o600)
            sock.setblocking(False)
            self._selector.register(sock, selectors.EVENT_READ, "sock")
            self._sock = sock
        except OSError:
            sock.close()

    def wake(self) -> None:
        """Thread-safe in-process wakeup (e.g., when TelegramPoller enqueues an update)."""
        with self._lock:
            if self._closed:
                return
            try:
                os.write(self._w_fd, b"\x01")
            except BlockingIOError:
                pass
            except OSError:
                pass

    def wait(self, timeout: float = 1.0) -> list[dict[str, Any]]:
        """Block up to `timeout` seconds and drain all pending IPC events."""
        events: list[dict[str, Any]] = []
        ready = self._selector.select(timeout=max(0.0, timeout))
        for key, _ in ready:
            if key.data == "pipe":
                while True:
                    try:
                        if not os.read(self._r_fd, 4096):
                            break
                    except (BlockingIOError, OSError):
                        break
            elif key.data == "sock" and self._sock is not None:
                while True:
                    try:
                        raw, _ = self._sock.recvfrom(16384)
                    except (BlockingIOError, OSError):
                        break
                    try:
                        parsed = json.loads(raw.decode("utf-8", "replace"))
                        if isinstance(parsed, dict):
                            events.append(parsed)
                    except ValueError:
                        continue
        return events

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._selector.close()
        except OSError:
            pass
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
            try:
                os.unlink(self.path)
            except OSError:
                pass
        for fd in (self._r_fd, self._w_fd):
            try:
                os.close(fd)
            except OSError:
                pass
