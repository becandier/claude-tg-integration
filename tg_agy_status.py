#!/usr/bin/env python3
"""Read the native Antigravity status line without editing CLI settings."""

import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

import tg_ipc
import tg_resume
import tg_sessions


_AGENT_STATES = {"idle", "working", "tool_use", "reviewing", "authenticating", "initializing", "error"}
_SUBAGENT_ACTIVE_STATES = {"running", "working", "tool_use", "pending", "starting", "in_progress"}
_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
_PANE_RE = re.compile(r"%[0-9]+")
_SESSION_RE = re.compile(r"antigravity-[a-zA-Z0-9_-]+")
_CONVERSATION_RE = re.compile(r"[0-9a-fA-F][0-9a-fA-F-]{7,63}")
BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"
CONVERSATION_DB = BRAIN_DIR.parent / "conversation_summaries.db"


def transcript_turn_settled(
    conversation_id: str,
    *,
    brain_dir: Path | str | None = None,
    min_age_sec: float = 2.5,
    now: float | None = None,
) -> bool:
    """Return True if the transcript on disk finished a turn >= min_age_sec ago with no pending tool calls."""
    if not isinstance(conversation_id, str) or not _CONVERSATION_RE.fullmatch(conversation_id):
        return False
    base = Path(brain_dir) if brain_dir is not None else BRAIN_DIR
    logs_dir = base / conversation_id / ".system_generated" / "logs"
    now = time.time() if now is None else float(now)

    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        path = logs_dir / name
        if not path.is_file():
            continue
        try:
            st = path.stat()
            if now - st.st_mtime < min_age_sec or st.st_size <= 0:
                return False
            with path.open("rb") as f:
                f.seek(max(0, st.st_size - 32768))
                chunk = f.read()
        except OSError:
            continue
        if not chunk.endswith(b"\n"):
            return False
        lines = [ln for ln in chunk.splitlines() if ln.strip()]
        if not lines:
            continue
        try:
            rec = json.loads(lines[-1])
        except (ValueError, UnicodeError):
            return False
        if not isinstance(rec, dict):
            return False
        kind = rec.get("type")
        r_status = rec.get("status")
        if r_status in ("CANCELED", "FAILED", "ERROR") or kind == "ERROR_MESSAGE":
            return True
        if kind == "PLANNER_RESPONSE" and r_status == "DONE" and not rec.get("tool_calls"):
            return True
        return False
    return False


def has_active_subagents_in_db(
    conversation_id: str,
    db_path: Path | str | None = None,
    *,
    brain_dir: Path | str | None = None,
) -> bool:
    """Return True if any non-killed child/descendant subagent is running in DB OR actively writing its transcript."""
    if not isinstance(conversation_id, str) or not _CONVERSATION_RE.fullmatch(conversation_id):
        return False
    target = Path(db_path) if db_path is not None else CONVERSATION_DB
    if not target.is_file():
        return False
    eff_brain = Path(brain_dir) if brain_dir is not None else (target.parent / "brain")
    conn = None
    recent_children: list[str] = []
    try:
        conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=0.3)
        row = conn.execute(
            """
            WITH RECURSIVE tree(cid, depth) AS (
                SELECT ?, 0
                UNION ALL
                SELECT cs.conversation_id, t.depth + 1
                FROM conversation_summaries cs
                JOIN tree t ON cs.parent_conversation_id = t.cid
                WHERE cs.killed = 0 AND t.depth < 6
            )
            SELECT 1
            FROM conversation_summaries cs
            JOIN tree t ON cs.conversation_id = t.cid
            WHERE t.depth > 0
              AND cs.killed = 0
              AND (
                  cs.not_fully_idle != 0
                  OR cs.status IN ('CASCADE_RUN_STATUS_RUNNING', 'CASCADE_RUN_STATUS_BUSY')
              )
            LIMIT 1
            """,
            (conversation_id,),
        ).fetchone()
        if row is not None:
            return True
        rows = conn.execute(
            """
            WITH RECURSIVE tree(cid, depth) AS (
                SELECT ?, 0
                UNION ALL
                SELECT cs.conversation_id, t.depth + 1
                FROM conversation_summaries cs
                JOIN tree t ON cs.parent_conversation_id = t.cid
                WHERE cs.killed = 0 AND t.depth < 6
            )
            SELECT cs.conversation_id
            FROM conversation_summaries cs
            JOIN tree t ON cs.conversation_id = t.cid
            WHERE t.depth > 0 AND cs.killed = 0
            ORDER BY cs.rowid DESC
            LIMIT 8
            """,
            (conversation_id,),
        ).fetchall()
        recent_children = [str(r[0]) for r in rows if r and r[0]]
    except (sqlite3.Error, OSError):
        return False
    finally:
        if conn is not None:
            conn.close()

    # Sandboxed (`research`) subagents may stop updating conversation_summaries.db while streaming steps to transcript!
    now = time.time()
    for child_cid in recent_children:
        logs_dir = eff_brain / child_cid / ".system_generated" / "logs"
        for fname in ("transcript_full.jsonl", "transcript.jsonl"):
            fpath = logs_dir / fname
            if not fpath.is_file():
                continue
            try:
                age = now - fpath.stat().st_mtime
            except OSError:
                continue
            if age < 120.0 and not transcript_turn_settled(child_cid, brain_dir=eff_brain, min_age_sec=3.0, now=now):
                return True
            break
    return False


def agy_has_active_work(status: dict | None, conversation_id: str = "", *, db_path: Path | str | None = None) -> bool:
    """True when either the foreground Antigravity agent OR background tasks/subagents are running."""
    status = status or {}
    ag_state = status.get("agent_state") or ""
    if ag_state in ("working", "tool_use"):
        return True
    if status.get("task_count", 0) > 0 or status.get("running_subagents", 0) > 0:
        return True
    cid = conversation_id or status.get("conversation_id") or ""
    return has_active_subagents_in_db(cid, db_path=db_path)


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
    subagents = payload.get("subagents")
    if isinstance(subagents, list):
        running_subagents = sum(
            1 for item in subagents
            if isinstance(item, dict) and str(item.get("status") or "").lower() in _SUBAGENT_ACTIVE_STATES
        )
        if running_subagents > 0:
            status["running_subagents"] = running_subagents
    context = _context_window(payload.get("context_window"))
    if context is not None:
        status["context_window"] = context
    quota = payload.get("quota")
    if isinstance(quota, dict) and quota:
        clean_quota = {}
        for k, v in list(quota.items())[:16]:
            if isinstance(k, str) and isinstance(v, dict):
                rem = v.get("remaining_fraction")
                rst = v.get("reset_time")
                if isinstance(rem, (int, float)) and 0 <= rem <= 1:
                    clean_quota[k[:48]] = {
                        "remaining_fraction": float(rem),
                        "reset_time": str(rst)[:64] if isinstance(rst, str) else "",
                    }
        if clean_quota:
            status["quota"] = clean_quota
    return status


def _compute_desired_runtime_state(data: dict, pane_id: str, status: dict, *, db_path: Path | str | None = None) -> tuple[str | None, str]:
    """Compute (desired_state, detail) for an Antigravity pane, or (None, '') if unchanged."""
    if pane_id not in data.get("pane_to_topic", {}):
        return None, ""
    ag_state = status.get("agent_state") or ""
    conv_id = status.get("conversation_id") or data.get("pane_to_session_id", {}).get(pane_id, "")
    cur_rt = data.get("pane_to_runtime_state", {}).get(pane_id) or {}
    cur = cur_rt.get("state")

    if status.get("tool_confirmation_pending") is True or ag_state == "reviewing":
        return "waiting", ag_state or "permission"
    if ag_state == "authenticating":
        return "error", ag_state
    turn = data.get("pane_to_agy_turn", {}).get(pane_id)
    if isinstance(turn, dict) and turn.get("auto_retry_pending"):
        return "working", cur_rt.get("detail") or "auto_retry"
    if ag_state == "error":
        return "error", ag_state
    if agy_has_active_work(status, conv_id, db_path=db_path):
        detail = ag_state if ag_state in ("working", "tool_use") else "subagents"
        return "working", detail

    # Foreground is idle and no background tasks/subagents are running:
    now = time.time()
    pending = data.get("pane_to_pending", {}).get(pane_id)
    just_submitted = bool(
        cur == "working"
        and (
            pending
            or (
                isinstance(turn, dict)
                and not turn.get("input_confirmed")
                and not turn.get("pending_reply")
                and now - float(turn.get("started_at") or 0.0) < 15.0
            )
        )
    )
    if just_submitted:
        return "working", "submitting"
    if cur == "waiting" and cur_rt.get("detail") == "ask_question" and ag_state == "idle":
        return None, ""
    if cur in ("completed", "error") and ag_state == "idle":
        return None, ""
    if cur == "working" and conv_id:
        return "completed", "completed"
    return "idle", ag_state


def _sync_runtime_state(data, pane_id, status, *, db_path: Path | str | None = None) -> bool:
    """Map native Antigravity state (including background subagents & tasks) to unified topic status circles."""
    desired, detail = _compute_desired_runtime_state(data, pane_id, status, db_path=db_path)
    if desired is None:
        return False
    return tg_sessions.set_runtime_state_in_dict(data, pane_id, desired, detail=detail)


def refresh_live_runtime_state(pane_id: str, *, db_path: Path | str | None = None) -> bool:
    """Re-evaluate live Antigravity runtime state (catches subagent start/finish even without statusLine events)."""
    data = tg_sessions._load()
    status = data.get("pane_to_agy_status", {}).get(pane_id) or {}
    if not status or not _registered(data, pane_id, status.get("session")):
        return False
    desired, _ = _compute_desired_runtime_state(data, pane_id, status, db_path=db_path)
    cur = (data.get("pane_to_runtime_state", {}).get(pane_id) or {}).get("state")
    if desired is None or desired == cur:
        return False
    changed = False

    def _apply(d):
        nonlocal changed
        st = d.get("pane_to_agy_status", {}).get(pane_id) or {}
        if st and _registered(d, pane_id, st.get("session")):
            changed = _sync_runtime_state(d, pane_id, st, db_path=db_path)

    tg_sessions._with_lock(_apply)
    return changed


def reconcile_foreground_idle(
    pane_id: str,
    session_name: str,
    *,
    tui_subagents: int = 0,
    tui_tasks: int = 0,
    db_path: Path | str | None = None,
) -> bool:
    """Heal stale `agent_state: working` when TUI composer + transcript confirm foreground turn ended."""
    changed = False

    def _apply(d):
        nonlocal changed
        if not _registered(d, pane_id, session_name):
            return
        st = d.get("pane_to_agy_status", {}).get(pane_id)
        if not isinstance(st, dict) or st.get("session") != session_name:
            return
        updated = dict(st)
        updated["agent_state"] = "idle"
        updated["tool_confirmation_pending"] = False
        updated["pending_input_count"] = 0
        updated["task_count"] = max(0, int(tui_tasks))
        if tui_subagents > 0:
            updated["running_subagents"] = int(tui_subagents)
        else:
            updated.pop("running_subagents", None)
        if updated != st:
            d.setdefault("pane_to_agy_status", {})[pane_id] = updated
            d.setdefault("pane_to_agy_status_ts", {})[pane_id] = time.time()
            changed = True
        if _sync_runtime_state(d, pane_id, updated, db_path=db_path):
            changed = True

    tg_sessions._with_lock(_apply)
    return changed


def sync_from_tui_probe(
    pane_id: str,
    session_name: str,
    probe: dict | None,
    *,
    brain_dir: Path | str | None = None,
    db_path: Path | str | None = None,
) -> bool:
    """Bidirectionally reconcile Antigravity status & circle from live TUI (`working` <-> `subagents` <-> `idle`)."""
    if not isinstance(probe, dict):
        return False
    kind = probe.get("kind")
    tui_subs = max(0, int(probe.get("subagents") or 0))
    tui_tasks = max(0, int(probe.get("tasks") or 0))

    if kind == "waiting":
        changed = False

        def _set_waiting(d):
            nonlocal changed
            if not _registered(d, pane_id, session_name):
                return
            st = d.get("pane_to_agy_status", {}).get(pane_id)
            if isinstance(st, dict) and st.get("session") == session_name and not st.get("tool_confirmation_pending"):
                st["tool_confirmation_pending"] = True
                changed = True
            if tg_sessions.set_runtime_state_in_dict(d, pane_id, "waiting", detail="tui_prompt"):
                changed = True

        tg_sessions._with_lock(_set_waiting)
        return changed

    if kind == "working" or (kind == "foreground_idle" and (tui_subs > 0 or tui_tasks > 0)):
        fg_state = "working" if kind == "working" else "idle"
        changed = False

        def _set_busy(d):
            nonlocal changed
            if not _registered(d, pane_id, session_name):
                return
            st = d.get("pane_to_agy_status", {}).get(pane_id)
            if not isinstance(st, dict) or st.get("session") != session_name:
                return
            updated = dict(st)
            updated["agent_state"] = fg_state
            updated["tool_confirmation_pending"] = False
            updated["task_count"] = tui_tasks
            if tui_subs > 0:
                updated["running_subagents"] = tui_subs
            else:
                updated.pop("running_subagents", None)
            if updated != st:
                d.setdefault("pane_to_agy_status", {})[pane_id] = updated
                d.setdefault("pane_to_agy_status_ts", {})[pane_id] = time.time()
                changed = True
            if _sync_runtime_state(d, pane_id, updated, db_path=db_path):
                changed = True

        tg_sessions._with_lock(_set_busy)
        return changed

    if kind == "foreground_idle" and tui_subs == 0 and tui_tasks == 0:
        snap = tg_sessions._load()
        st = snap.get("pane_to_agy_status", {}).get(pane_id) or {}
        if not st or st.get("session") != session_name:
            return False
        status_ts = float((snap.get("pane_to_agy_status_ts") or {}).get(pane_id) or 0.0)
        if time.time() - status_ts < 2.5:
            return False
        conv_id = st.get("conversation_id") or snap.get("pane_to_session_id", {}).get(pane_id, "")
        if conv_id and not transcript_turn_settled(conv_id, brain_dir=brain_dir):
            return False
        return reconcile_foreground_idle(
            pane_id, session_name, tui_subagents=0, tui_tasks=0, db_path=db_path,
        )

    return False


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
    prev_status = data.get("pane_to_agy_status", {}).get(pane_id) or {}
    desired_rt, _ = _compute_desired_runtime_state(data, pane_id, status)
    cur_rt = (data.get("pane_to_runtime_state", {}).get(pane_id) or {}).get("state")
    rt_needs_sync = desired_rt is not None and desired_rt != cur_rt
    if prev_status == status and not rt_needs_sync:
        return

    conversation_id = status["conversation_id"]
    conversation_changed = False
    state_changed = (
        rt_needs_sync
        or prev_status.get("agent_state") != status.get("agent_state")
        or prev_status.get("tool_confirmation_pending") != status.get("tool_confirmation_pending")
        or prev_status.get("running_subagents", 0) != status.get("running_subagents", 0)
        or prev_status.get("task_count", 0) != status.get("task_count", 0)
        or prev_status.get("display_name") != status.get("display_name")
        or prev_status.get("conversation_id") != status.get("conversation_id")
    )

    def save(data):
        nonlocal conversation_changed
        if not _registered(data, pane_id, session_name):
            return
        data.setdefault("pane_to_agy_status", {})[pane_id] = status
        data.setdefault("pane_to_agy_status_ts", {})[pane_id] = time.time()
        _sync_runtime_state(data, pane_id, status)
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
    if state_changed:
        tg_ipc.notify_watcher("agy_status", pane_id=pane_id, state=status.get("agent_state", ""))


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
