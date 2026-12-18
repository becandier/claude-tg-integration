#!/usr/bin/env python3
"""Single-process Stop hook for Claude Code and Codex with Keep-Alive & durable outbox."""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from tg_config import load_config
import tg_hook_dedupe
import tg_http
import tg_ipc
import tg_output
import tg_sessions


def _send_direct(bot_token: str, chat_id: str, text: str, *, topic_id=None, reply_to=None, parse_mode=None, silent=False) -> dict:
    params: dict[str, str] = {"chat_id": str(chat_id), "text": text}
    if topic_id:
        params["message_thread_id"] = str(topic_id)
    if reply_to:
        params["reply_to_message_id"] = str(reply_to)
        params["allow_sending_without_reply"] = "true"
    if parse_mode:
        params["parse_mode"] = parse_mode
    if silent:
        params["disable_notification"] = "true"
    body = urllib.parse.urlencode(params).encode("utf-8")
    path = f"/bot{bot_token}/sendMessage"

    for attempt in range(2):
        try:
            status, raw = tg_http.DEFAULT_CLIENT.post(path, body, timeout=15.0)
            payload = json.loads(raw.decode("utf-8", "replace"))
            if status == 429:
                retry_after = min(int((payload.get("parameters") or {}).get("retry_after") or 2), 10)
                if attempt == 0:
                    time.sleep(retry_after)
                    continue
            return payload if isinstance(payload, dict) else {"ok": False}
        except Exception as exc:
            if attempt == 0:
                time.sleep(0.5)
                continue
            return {"ok": False, "network_error": str(exc)}
    return {"ok": False}


def record_recent_stop(pane_id: str) -> None:
    """Timestamped turn-end record so Notification hook knows a turn just ended without sticky /tmp bugs."""
    if not pane_id:
        return

    def _mark(data):
        if pane_id in data.get("pane_to_topic", {}):
            data.setdefault("pane_to_last_stop_at", {})[pane_id] = time.time()

    tg_sessions._with_lock(_mark)


def _has_running_background_tasks(payload: dict) -> bool:
    """True if Claude/Codex Stop payload reports active background tasks or subagents."""
    bg = payload.get("background_tasks")
    if isinstance(bg, list) and bg:
        for item in bg:
            if isinstance(item, str) and item.strip():
                return True
            if isinstance(item, dict):
                st = str(item.get("status") or "running").lower()
                if st not in ("completed", "done", "failed", "error", "killed", "stopped", "cancelled", "canceled"):
                    return True
    return False


def main() -> int:
    if os.environ.get("CLAUDE_NO_TG"):
        return 0
    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0

    pane_id = os.environ.get("TMUX_PANE", "")
    in_tmux = bool(os.environ.get("TMUX")) and bool(pane_id)
    message = (payload.get("last_assistant_message") or "").strip()
    post_state = "working" if _has_running_background_tasks(payload) else "completed"
    post_detail = "background_tasks" if post_state == "working" else "completed"

    if not message:
        if in_tmux:
            record_recent_stop(pane_id)
            tg_sessions.save_runtime_state(pane_id, post_state, detail=post_detail)
            tg_ipc.notify_watcher("turn_completed", pane_id=pane_id, empty=True)
        return 0

    # Atomic turn_id deduplication (prevents Codex legacy notify + native Stop double-send)
    turn_id = payload.get("turn_id") or payload.get("turn-id") or ""
    session_id = payload.get("session_id") or payload.get("thread-id") or ""
    marker = tg_hook_dedupe.claim(payload)
    if marker is None:
        return 0

    cfg = load_config(optional=True)
    bot_token = cfg.get("TG_BOT_TOKEN", "")
    chat_id = cfg.get("TG_CHAT_ID", "")
    if not bot_token or not chat_id:
        return 0

    topic_id = tg_sessions.get_topic(pane_id) if in_tmux else ""
    reply_to = tg_sessions.get_reply_to(pane_id) if in_tmux else ""

    # Inside a dedicated project Forum Topic, omit the redundant `(project) ✅` prefix!
    # Keep project header only for unmanaged terminal runs routed to General.
    if topic_id:
        full_markdown = message
    else:
        project = os.path.basename(os.getcwd()) or "project"
        icon = "✅" if in_tmux else "⚠️"
        full_markdown = f"**({project})** {icon}\n\n{message}"

    if in_tmux:
        record_recent_stop(pane_id)
        tg_sessions.save_claude_permission(pane_id, None)
        tg_sessions.save_runtime_state(pane_id, post_state, detail=post_detail)
        if session_id and tg_sessions.get_session_id(pane_id) != str(session_id):
            tg_sessions.save_session_id(pane_id, str(session_id))

    parts = [
        {"text": chunk, "parse_mode": mode, "fallback": fallback}
        for chunk, mode, fallback in tg_output.telegram_parts(full_markdown)
    ]
    if not parts:
        return 0

    first_msg_id = None
    last_msg_id = None
    silent = not in_tmux

    for idx, spec in enumerate(parts):
        target_reply = reply_to if idx == 0 else (last_msg_id or reply_to)
        resp = _send_direct(
            bot_token, chat_id, spec["text"],
            topic_id=topic_id or None, reply_to=target_reply or None,
            parse_mode=spec["parse_mode"], silent=silent,
        )
        # Fallback to plain text ONLY on deterministic HTML entity parse error, NEVER on network blips!
        if (
            spec["parse_mode"]
            and resp.get("error_code") == 400
            and "can't parse entities" in str(resp.get("description", "")).lower()
        ):
            resp = _send_direct(
                bot_token, chat_id, spec["fallback"],
                topic_id=topic_id or None, reply_to=target_reply or None,
                parse_mode=None, silent=silent,
            )
        if not resp.get("ok"):
            # Stage remaining chunks into durable outbox so watcher finishes delivery when network returns!
            tg_http.enqueue_outbox({
                "dedupe_key": f"stop:{pane_id}:{session_id}:{turn_id}:{int(time.time())}",
                "pane_id": pane_id,
                "topic_id": int(topic_id) if topic_id else None,
                "reply_to": int(reply_to) if str(reply_to).isdigit() else None,
                "chunks": parts,
                "chunks_sent": idx,
                "first_msg_id": first_msg_id,
                "last_msg_id": last_msg_id,
            })
            tg_ipc.notify_watcher("outbox_queued", pane_id=pane_id)
            return 0

        msg_id = resp.get("result", {}).get("message_id")
        if msg_id:
            last_msg_id = msg_id
            if first_msg_id is None:
                first_msg_id = msg_id

    if in_tmux and first_msg_id:
        tg_sessions.save_route(first_msg_id, pane_id)
    if in_tmux:
        tg_ipc.notify_watcher("turn_completed", pane_id=pane_id, message_id=first_msg_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
