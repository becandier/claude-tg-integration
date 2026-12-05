#!/usr/bin/env python3
"""Read the native Antigravity status line without editing CLI settings."""

import json
import os
import re
import sys
import time

import tg_resume
import tg_sessions


_AGENT_STATES = {"idle", "working", "tool_use", "reviewing", "authenticating", "initializing", "error"}
_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
_PANE_RE = re.compile(r"%[0-9]+")
_SESSION_RE = re.compile(r"antigravity-[a-zA-Z0-9_-]+")
_CONVERSATION_RE = re.compile(r"[0-9a-fA-F][0-9a-fA-F-]{7,63}")


def _registered(data, pane_id, session_name):
    registration = data.get("pane_to_startup", {}).get(pane_id, {})
    return (
        registration.get("native") is True
        and registration.get("status_session", registration.get("session")) == session_name
        and data.get("pane_to_agent", {}).get(pane_id) == "antigravity"
        and bool(data.get("pane_to_topic", {}).get(pane_id))
    )


def native_status(pane_id):
    """Return the last report only if its pane still owns the same native session."""
    data = tg_sessions._load()
    status = data.get("pane_to_agy_status", {}).get(pane_id, {})
    if status and _registered(data, pane_id, status.get("session")):
        return status
    return {}


def _label(value):
    if isinstance(value, str) and len(value) <= 256 and value.isprintable():
        return value
    return ""


def _count(value):
    return value if type(value) is int and value >= 0 else 0


def _percentage(value):
    return value if type(value) in (float, int) and 0 <= value <= 100 else None


def _context_window(value):
    if not isinstance(value, dict) or "current_usage" not in value:
        return None
    size = _count(value.get("context_window_size"))
    if value["current_usage"] is None:
        return {"awaiting_response": True}
    if not 0 < size <= sys.maxsize or not isinstance(value["current_usage"], dict):
        return None

    used = _percentage(value.get("used_percentage"))
    remaining = _percentage(value.get("remaining_percentage"))
    if used is None and remaining is None:
        return None
    # The CLI's window gauge and its per-request / cumulative token counts
    # measure different things. Derive occupancy from the gauge itself.
    if used is None:
        used = 100 - remaining
    return {
        "size": size,
        "used_tokens_estimate": round(size * (used / 100)),
        "remaining_percentage": remaining if remaining is not None else 100 - used,
    }


def _normalize(session_name, payload):
    if not isinstance(payload, dict) or payload.get("product", "antigravity") != "antigravity":
        return {}
    model = payload.get("model")
    if not isinstance(model, dict):
        model = {}
    conversation_id = payload.get("conversation_id")
    if not isinstance(conversation_id, str) or not _CONVERSATION_RE.fullmatch(conversation_id):
        conversation_id = ""
    effort = _label(model.get("effort"))
    state = _label(payload.get("agent_state"))
    status = {
        "session": session_name,
        "model_id": _label(model.get("id")),
        "display_name": _label(model.get("display_name")),
        "effort": effort if effort in _EFFORTS else "",
        "conversation_id": conversation_id,
        "agent_state": state if state in _AGENT_STATES else "",
        "tool_confirmation_pending": payload.get("tool_confirmation_pending") is True,
        "pending_input_count": _count(payload.get("pending_input_count")),
        "task_count": _count(payload.get("task_count")),
    }
    context = _context_window(payload.get("context_window"))
    if context is not None:
        status["context_window"] = context
    return status


def context_line(status):
    prefix = "🧠 Контекст"
    context = status.get("context_window")
    if not context:
        return f"{prefix} · данных от CLI пока нет"
    if context.get("awaiting_response"):
        return f"{prefix} · замер появится после первого ответа"
    used = format(context["used_tokens_estimate"], ",").replace(",", " ")
    size = format(context["size"], ",").replace(",", " ")
    remaining = f'{context["remaining_percentage"]:.2f}'.rstrip("0").rstrip(".").replace(".", ",")
    return f"{prefix} · занято ≈{used} из {size} токенов · осталось {remaining}%"


def record_status(pane_id, session_name, payload):
    """Accept an allowlisted report only for the registered native session."""
    if not _PANE_RE.fullmatch(pane_id) or not _SESSION_RE.fullmatch(session_name):
        return
    status = _normalize(session_name, payload)
    if not status:
        return
    data = tg_sessions._load()
    if not _registered(data, pane_id, session_name):
        return
    if data.get("pane_to_agy_status", {}).get(pane_id) == status:
        return

    conversation_id = status["conversation_id"]
    conversation_changed = False

    def save(data):
        nonlocal conversation_changed
        if not _registered(data, pane_id, session_name):
            return
        data.setdefault("pane_to_agy_status", {})[pane_id] = status
        card = data.get("pane_to_agy_permission", {}).get(pane_id)
        if card and not status["tool_confirmation_pending"]:
            card["closed"] = True
        if conversation_id:
            sessions = data.setdefault("pane_to_session_id", {})
            if sessions.get(pane_id) != conversation_id:
                sessions[pane_id] = conversation_id
                conversation_changed = True

    tg_sessions._with_lock(save)
    if conversation_changed:
        data = tg_sessions._load()
        if _registered(data, pane_id, session_name):
            tmux_session = data["pane_to_startup"][pane_id]["session"]
            tg_resume.refresh_pane(data, pane_id, tmux_session)


def main():
    pane_id = os.environ.get("TMUX_PANE", "")
    if len(sys.argv) != 2 or not _PANE_RE.fullmatch(pane_id):
        return
    session_name = sys.argv[1]
    if not _SESSION_RE.fullmatch(session_name):
        return
    try:
        # A first render can occur before tmux returns the new pane ID to the watcher.
        payload = json.loads(sys.stdin.buffer.read(262144))
        deadline = time.monotonic() + 2
        while not _registered(tg_sessions._load(), pane_id, session_name):
            if time.monotonic() >= deadline:
                return
            time.sleep(0.05)
        record_status(pane_id, session_name, payload)
    except (OSError, ValueError):
        # The CLI consumes stdout as visible status text. Leave its default line intact.
        return


if __name__ == "__main__":
    main()
