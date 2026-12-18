#!/usr/bin/env python3
"""Persistent HTTPS Keep-Alive client, 429 rate-limit handling, and durable outbox."""

from __future__ import annotations

import fcntl
import http.client
import json
import os
import ssl
import tempfile
import threading
import time
import urllib.parse
from typing import Any

STATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state")
OUTBOX_FILE = os.path.join(STATE_DIR, "outbox.json")
TG_HOST = "api.telegram.org"


def strip_button_styles(reply_markup: Any) -> tuple[str | None, bool]:
    """Remove Bot API 9.4 `style` / `icon_custom_emoji_id` keys if an endpoint rejects them."""
    if not reply_markup:
        return None, False
    try:
        parsed = json.loads(reply_markup) if isinstance(reply_markup, str) else json.loads(json.dumps(reply_markup))
    except (TypeError, ValueError):
        return None, False
    if not isinstance(parsed, dict) or not isinstance(parsed.get("inline_keyboard"), list):
        return None, False
    changed = False
    for row in parsed["inline_keyboard"]:
        if not isinstance(row, list):
            continue
        for btn in row:
            if isinstance(btn, dict):
                for key in ("style", "icon_custom_emoji_id"):
                    if key in btn:
                        btn.pop(key, None)
                        changed = True
    return (json.dumps(parsed, ensure_ascii=False) if changed else None), changed


class KeepAliveClient:
    """Thread-local persistent TLS connection to api.telegram.org."""

    def __init__(self, host: str = TG_HOST):
        self.host = host
        self._local = threading.local()
        self._ssl_ctx = ssl.create_default_context()

    def _get_conn(self, timeout: float) -> http.client.HTTPSConnection:
        conn: http.client.HTTPSConnection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = http.client.HTTPSConnection(self.host, timeout=timeout, context=self._ssl_ctx)
            self._local.conn = conn
        else:
            conn.timeout = timeout
            if conn.sock is not None:
                try:
                    conn.sock.settimeout(timeout)
                except OSError:
                    self._reset_conn()
                    conn = http.client.HTTPSConnection(self.host, timeout=timeout, context=self._ssl_ctx)
                    self._local.conn = conn
        return conn

    def _reset_conn(self) -> None:
        conn: http.client.HTTPSConnection | None = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    def post(self, path: str, body: bytes | None, timeout: float) -> tuple[int, bytes]:
        headers = {"Connection": "keep-alive"}
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            headers["Content-Length"] = str(len(body))
        # If a pooled keep-alive socket was closed by Telegram while idle, transparently
        # reconnect once without counting it as an application-level failure.
        for stale_retry in range(2):
            conn = self._get_conn(timeout)
            try:
                conn.request("POST", path, body=body, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                if resp.will_close:
                    self._reset_conn()
                return resp.status, data
            except (
                http.client.RemoteDisconnected,
                http.client.CannotSendRequest,
                http.client.BadStatusLine,
                BrokenPipeError,
                ConnectionResetError,
            ):
                self._reset_conn()
                if stale_retry == 0:
                    continue
                raise
            except Exception:
                self._reset_conn()
                raise
        raise ConnectionError("keep-alive request failed")


DEFAULT_CLIENT = KeepAliveClient()


# ---------------------------------------------------------------------------
# Durable Outbox for hook/background messages when network is temporarily down
# ---------------------------------------------------------------------------

def _with_outbox_lock(fn):
    os.makedirs(os.path.dirname(OUTBOX_FILE), mode=0o700, exist_ok=True)
    lock_path = OUTBOX_FILE + ".lock"
    with open(lock_path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(OUTBOX_FILE, encoding="utf-8") as f:
                items = json.load(f)
                if not isinstance(items, list):
                    items = []
        except (FileNotFoundError, ValueError, OSError):
            items = []
        changed = fn(items)
        if changed:
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(OUTBOX_FILE), prefix="outbox_")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    json.dump(items, out, ensure_ascii=False)
                os.rename(tmp, OUTBOX_FILE)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise


def enqueue_outbox(item: dict[str, Any]) -> None:
    """Persist an undelivered Telegram message batch for automatic retry by the watcher."""
    def _add(items: list[dict[str, Any]]) -> bool:
        dedupe_key = item.get("dedupe_key")
        if dedupe_key and any(existing.get("dedupe_key") == dedupe_key for existing in items):
            return False
        items.append({**item, "queued_at": time.time(), "chunks_sent": int(item.get("chunks_sent", 0))})
        if len(items) > 100:
            del items[:-100]
        return True
    _with_outbox_lock(_add)


def drain_outbox(send_fn, save_route_fn=None) -> int:
    """Attempt to deliver queued outbox items; keeps remaining chunks on transient failure."""
    if not os.path.exists(OUTBOX_FILE):
        return 0
    try:
        with open(OUTBOX_FILE, encoding="utf-8") as f:
            snapshot = json.load(f)
    except (OSError, ValueError):
        return 0
    if not snapshot or not isinstance(snapshot, list):
        return 0

    delivered = 0
    updated: list[dict[str, Any]] = []
    changed = False
    for entry in snapshot:
        chunks = entry.get("chunks") or []
        sent_idx = int(entry.get("chunks_sent", 0))
        topic_id = entry.get("topic_id")
        reply_to = entry.get("reply_to")
        pane_id = entry.get("pane_id", "")
        first_msg_id = entry.get("first_msg_id")
        last_msg_id = entry.get("last_msg_id")
        failed = False

        for idx in range(sent_idx, len(chunks)):
            chunk_spec = chunks[idx]
            text = chunk_spec["text"]
            mode = chunk_spec.get("parse_mode")
            fallback = chunk_spec.get("fallback", text)
            target_reply = reply_to if idx == 0 else (last_msg_id or reply_to)
            resp = send_fn(text, topic_id=topic_id, reply_to=target_reply, parse_mode=mode, max_attempts=1)
            if (
                mode and resp.get("error_code") == 400
                and "can't parse entities" in str(resp.get("description", "")).lower()
            ):
                resp = send_fn(fallback, topic_id=topic_id, reply_to=target_reply, parse_mode=None, max_attempts=1)
            if not resp.get("ok"):
                entry = {
                    **entry,
                    "chunks_sent": idx,
                    "first_msg_id": first_msg_id,
                    "last_msg_id": last_msg_id,
                }
                updated.append(entry)
                if idx != sent_idx:
                    changed = True
                failed = True
                break
            msg_id = resp.get("result", {}).get("message_id")
            if msg_id:
                last_msg_id = msg_id
                if not first_msg_id:
                    first_msg_id = msg_id

        if not failed:
            if pane_id and first_msg_id and save_route_fn:
                try:
                    save_route_fn(first_msg_id, pane_id)
                except Exception:
                    pass
            delivered += 1
            changed = True

    if changed:
        def _replace(items: list[dict[str, Any]]) -> bool:
            items[:] = updated
            return True
        _with_outbox_lock(_replace)
    return delivered
