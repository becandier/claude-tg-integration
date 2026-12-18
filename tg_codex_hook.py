#!/usr/bin/env python3
"""Codex CLI lifecycle hook for Interrupt and PreCompact events."""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tg_ipc
import tg_sessions


def main() -> int:
    pane_id = os.environ.get("TMUX_PANE", "")
    if not pane_id:
        return 0
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    if not isinstance(payload, dict):
        return 0
    data = tg_sessions._load()
    if pane_id not in data.get("pane_to_topic", {}) or data.get("pane_to_agent", {}).get(pane_id) != "codex":
        return 0

    event = str(payload.get("hook_event_name") or "")
    if event == "Interrupt":
        tg_sessions.save_runtime_state(pane_id, "idle", detail="interrupted")
        tg_ipc.notify_watcher("codex_interrupt", pane_id=pane_id)
    elif event == "PreCompact":
        tg_sessions.save_runtime_state(pane_id, "working", detail="compacting")
        tg_ipc.notify_watcher("codex_compact", pane_id=pane_id)
    elif event == "PostCompact":
        tg_sessions.save_runtime_state(pane_id, "working")
        tg_ipc.notify_watcher("codex_compact_done", pane_id=pane_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
