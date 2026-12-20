#!/usr/bin/env python3
"""
Shared helper для управления маппингом сессий Claude/Codex/Antigravity <-> Telegram.
Хранится в state/sessions.json (переживает ребут Mac и очистку /tmp),
с бесшовной миграцией из старого /tmp/claude_tg_sessions.json.
"""

import fcntl
import json
import os
import shutil
import sys
import tempfile
import time

STATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state")
DEFAULT_SESSIONS_FILE = os.path.join(STATE_DIR, "sessions.json")
LEGACY_SESSIONS_FILE = "/tmp/claude_tg_sessions.json"
SESSIONS_FILE = DEFAULT_SESSIONS_FILE
MAX_ROUTES = 500


def _ensure_migrated():
    """Однократно переносит живое состояние из /tmp в state/sessions.json при обновлении."""
    if SESSIONS_FILE != DEFAULT_SESSIONS_FILE or os.path.exists(SESSIONS_FILE):
        return
    if not os.path.exists(LEGACY_SESSIONS_FILE):
        return
    os.makedirs(os.path.dirname(SESSIONS_FILE), mode=0o700, exist_ok=True)
    lock_path = SESSIONS_FILE + ".lock"
    with open(lock_path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if os.path.exists(SESSIONS_FILE):
            return
        try:
            with open(LEGACY_SESSIONS_FILE, encoding="utf-8") as src:
                data = json.load(src)
            if isinstance(data, dict):
                _write_atomic(data)
        except (OSError, ValueError):
            pass


def _write_atomic(data):
    target = os.path.abspath(SESSIONS_FILE)
    directory = os.path.dirname(target)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix="sessions_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.rename(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _load_unlocked():
    try:
        with open(SESSIONS_FILE, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, ValueError, OSError):
        return {}


def _load():
    _ensure_migrated()
    return _load_unlocked()


def _save(data):
    mtp = data.get("msg_to_pane", {})
    if len(mtp) > MAX_ROUTES:
        keys = sorted(mtp.keys(), key=lambda x: int(x) if str(x).isdigit() else 0)
        for k in keys[:-MAX_ROUTES]:
            del mtp[k]
    _write_atomic(data)


def _with_lock(fn):
    """Выполнить fn(data) с exclusive lock на едином lock-файле, записать результат."""
    _ensure_migrated()
    target = os.path.abspath(SESSIONS_FILE)
    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
    lock_path = target + ".lock"
    with open(lock_path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = _load_unlocked()
        data.setdefault("msg_to_pane", {})
        data.setdefault("pane_to_reply", {})
        data.setdefault("pane_to_topic", {})
        data.setdefault("pane_to_effort", {})
        data.setdefault("pane_to_agent", {})
        fn(data)
        _save(data)


def save_route(msg_id, pane_id):
    def _do(data):
        data["msg_to_pane"][str(msg_id)] = pane_id
    _with_lock(_do)


def save_reply_to(pane_id, user_msg_id):
    def _do(data):
        data["pane_to_reply"][pane_id] = int(user_msg_id)
    _with_lock(_do)


def get_pane(msg_id):
    data = _load()
    return data.get("msg_to_pane", {}).get(str(msg_id), "")


def get_reply_to(pane_id):
    data = _load()
    return data.get("pane_to_reply", {}).get(pane_id, "")


def save_topic(pane_id, topic_id):
    def _do(data):
        data.setdefault("pane_to_topic", {})
        data["pane_to_topic"][pane_id] = int(topic_id)
    _with_lock(_do)


def get_topic(pane_id):
    data = _load()
    return data.get("pane_to_topic", {}).get(pane_id, "")


def get_pane_by_topic(topic_id):
    """Обратный поиск: topic_id → pane_id (для прямых сообщений в топике без reply)."""
    data = _load()
    topic_id = int(topic_id)
    for pane, tid in data.get("pane_to_topic", {}).items():
        if tid == topic_id:
            return pane
    return ""


def register_spawned_pane(
    pane_id, *, topic_id, agent, project_dir, model="", effort="",
    session_id="", topic_name="", startup=None,
):
    """Батч-регистрация нового pane за один цикл блокировки вместо 8 отдельных записей."""
    def _do(data):
        for tid_pane, tid in list(data.get("pane_to_topic", {}).items()):
            if tid_pane == pane_id and tid != int(topic_id):
                _cleanup_pane_dict(data, pane_id)
        data.setdefault("pane_to_agent", {})[pane_id] = agent
        data.setdefault("pane_to_project", {})[pane_id] = project_dir
        data.setdefault("pane_to_topic", {})[pane_id] = int(topic_id)
        if model:
            data.setdefault("pane_to_model", {})[pane_id] = model
        else:
            data.get("pane_to_model", {}).pop(pane_id, None)
        if effort:
            data.setdefault("pane_to_effort", {})[pane_id] = effort
        else:
            data.get("pane_to_effort", {}).pop(pane_id, None)
        if session_id:
            data.setdefault("pane_to_session_id", {})[pane_id] = session_id
        else:
            data.get("pane_to_session_id", {}).pop(pane_id, None)
        if topic_name:
            data.setdefault("pane_to_topic_name", {})[pane_id] = topic_name
        if startup is not None:
            data.setdefault("pane_to_startup", {})[pane_id] = startup
        now = time.time()
        data.setdefault("pane_to_runtime_state", {})[pane_id] = {
            "state": "idle", "since": now, "updated_at": now, "detail": "",
        }
    _with_lock(_do)


def save_effort(pane_id, level):
    def _do(data):
        data.setdefault("pane_to_effort", {})
        if level:
            data["pane_to_effort"][pane_id] = level
        else:
            data["pane_to_effort"].pop(pane_id, None)
    _with_lock(_do)


def get_effort(pane_id):
    data = _load()
    return data.get("pane_to_effort", {}).get(pane_id, "")


def save_model(pane_id, alias):
    def _do(data):
        data.setdefault("pane_to_model", {})
        if alias:
            data["pane_to_model"][pane_id] = alias
        else:
            data["pane_to_model"].pop(pane_id, None)
    _with_lock(_do)


def get_model(pane_id):
    data = _load()
    return data.get("pane_to_model", {}).get(pane_id, "")


def get_model_settings(pane_id):
    data = _load()
    return (
        data.get("pane_to_model", {}).get(pane_id, ""),
        data.get("pane_to_effort", {}).get(pane_id, ""),
    )


def save_model_settings(pane_id, model, effort):
    def _do(data):
        for key, value in (("pane_to_model", model), ("pane_to_effort", effort)):
            mapping = data.setdefault(key, {})
            if value:
                mapping[pane_id] = value
            else:
                mapping.pop(pane_id, None)
    _with_lock(_do)


def save_session_id(pane_id, session_id):
    """Id сессии CLI (Codex thread / Claude session / Agy conversation) — для чтения журналов."""
    def _do(data):
        mapping = data.setdefault("pane_to_session_id", {})
        if session_id:
            mapping[pane_id] = session_id
        else:
            mapping.pop(pane_id, None)
    _with_lock(_do)


def get_session_id(pane_id):
    data = _load()
    return data.get("pane_to_session_id", {}).get(pane_id, "")


def start_codex_progress(pane_id, session_id, turn_id, offset, *, rollout_path=""):
    """Track only Telegram-initiated Codex turns and survive watcher restarts."""
    def _do(data):
        if data.get("pane_to_agent", {}).get(pane_id) != "codex":
            return
        current = data.setdefault("pane_to_codex_progress", {}).get(pane_id, {})
        if current.get("session_id") == session_id and current.get("active"):
            offset_to_use = min(current["offset"], offset)
            turn_to_use = turn_id or current.get("turn_id", "")
        else:
            offset_to_use = offset
            turn_to_use = turn_id
        entry = {
            "session_id": session_id,
            "turn_id": turn_to_use,
            "offset": offset_to_use,
            "active": True,
        }
        if rollout_path or current.get("rollout_path"):
            entry["rollout_path"] = rollout_path or current.get("rollout_path", "")
        data["pane_to_codex_progress"][pane_id] = entry
        data.setdefault("pane_to_session_id", {})[pane_id] = session_id
    _with_lock(_do)


def update_codex_progress(pane_id, session_id, turn_id, offset, *, active=None, alerted_keys=None):
    def _do(data):
        current = data.get("pane_to_codex_progress", {}).get(pane_id)
        if not current or current.get("session_id") != session_id or current.get("turn_id") != turn_id:
            return
        current["offset"] = offset
        if active is not None:
            current["active"] = active
        if alerted_keys is not None:
            current["alerted_keys"] = list(alerted_keys)
    _with_lock(_do)


def save_agent(pane_id, agent):
    def _do(data):
        data.setdefault("pane_to_agent", {})[pane_id] = agent
    _with_lock(_do)


def get_agent(pane_id):
    data = _load()
    return data.get("pane_to_agent", {}).get(pane_id, "claude")


def save_project(pane_id, project):
    def _do(data):
        data.setdefault("pane_to_project", {})[pane_id] = project
    _with_lock(_do)


def save_topic_name(pane_id, name):
    def _do(data):
        if pane_id in data.get("pane_to_topic", {}):
            data.setdefault("pane_to_topic_name", {})[pane_id] = name
    _with_lock(_do)


def save_draft_title(pane_id, draft_title):
    """Черновое название из первого сообщения пользователя до вызова tg_topic_title.py."""
    def _do(data):
        if pane_id in data.get("pane_to_topic", {}) and draft_title:
            data.setdefault("pane_to_draft_title", {})[pane_id] = draft_title
    _with_lock(_do)


def save_header_msg(pane_id, message_id):
    def _do(data):
        if pane_id in data.get("pane_to_topic", {}) and message_id:
            data.setdefault("pane_to_header_msg", {})[pane_id] = int(message_id)
    _with_lock(_do)


def _visible_state_key(rt: dict | None, now: float) -> str:
    """Какой кружок реально виден пользователю прямо сейчас (для плавного prev_visible)."""
    if not isinstance(rt, dict):
        return "idle"
    st = str(rt.get("state") or "idle")
    since = float(rt.get("since") or now)
    if st == "working":
        return "working" if (now - since) >= 8.0 else str(rt.get("prev_visible") or "idle")
    if st == "completed":
        return "idle" if (now - since) >= 45 * 60.0 else "completed"
    return st if st in ("waiting", "error", "idle") else "idle"


def set_runtime_state_in_dict(data: dict, pane_id: str, state: str, *, detail: str = "", error: str = "", now: float | None = None) -> bool:
    """Обновляет runtime_state внутри уже открытого словаря sessions.json с сохранением prev_visible."""
    if pane_id not in data.get("pane_to_topic", {}):
        return False
    now = time.time() if now is None else float(now)
    mapping = data.setdefault("pane_to_runtime_state", {})
    prev = mapping.get(pane_id) or {}
    same_state = prev.get("state") == state
    since = prev.get("since", now) if same_state else now
    prev_visible = prev.get("prev_visible", "idle") if same_state else _visible_state_key(prev, now)
    new_entry = {
        "state": state,
        "since": since,
        "updated_at": now,
        "detail": detail,
        "error": error,
        "prev_visible": prev_visible,
    }
    changed = (
        prev.get("state") != state
        or prev.get("detail") != detail
        or prev.get("error") != error
    )
    mapping[pane_id] = new_entry
    return changed


def save_runtime_state(pane_id, state, *, detail="", error="", now=None):
    """Универсальный статус сессии: idle | working | completed | waiting | error."""
    now = time.time() if now is None else float(now)

    def _do(data):
        set_runtime_state_in_dict(data, pane_id, state, detail=detail, error=error, now=now)

    _with_lock(_do)


def get_runtime_state(pane_id):
    return _load().get("pane_to_runtime_state", {}).get(pane_id, {})


def save_claude_status(pane_id, status_payload):
    def _do(data):
        if pane_id not in data.get("pane_to_topic", {}):
            return
        data.setdefault("pane_to_claude_status", {})[pane_id] = status_payload
        sid = status_payload.get("session_id")
        if sid:
            data.setdefault("pane_to_session_id", {})[pane_id] = sid
    _with_lock(_do)


def save_claude_permission(pane_id, card):
    def _do(data):
        mapping = data.setdefault("pane_to_claude_permission", {})
        if card is None:
            mapping.pop(pane_id, None)
        elif pane_id in data.get("pane_to_topic", {}):
            mapping[pane_id] = card
    _with_lock(_do)


def save_startup(pane_id, state):
    def _do(data):
        mapping = data.setdefault("pane_to_startup", {})
        if state is None:
            mapping.pop(pane_id, None)
        else:
            mapping[pane_id] = state
    _with_lock(_do)


def queue_message(pane_id, text, message_id):
    def _do(data):
        startup = data.get("pane_to_startup", {}).get(pane_id, {})
        last_submitted = startup.get("last_submitted_id")
        if (startup.get("native") and type(last_submitted) is int
                and type(message_id) is int and last_submitted >= message_id):
            return
        pending = data.setdefault("pane_to_pending", {}).setdefault(pane_id, [])
        if not any(item["message_id"] == message_id for item in pending):
            pending.append({"text": text, "message_id": message_id})
    _with_lock(_do)


def pending_messages(pane_id):
    return _load().get("pane_to_pending", {}).get(pane_id, [])


def ack_message(pane_id, message_id):
    def _do(data):
        mapping = data.setdefault("pane_to_pending", {})
        remaining = [item for item in mapping.get(pane_id, []) if item["message_id"] != message_id]
        if remaining:
            mapping[pane_id] = remaining
        else:
            mapping.pop(pane_id, None)
    _with_lock(_do)


def clear_pending_messages(pane_id):
    def _do(data):
        data.get("pane_to_pending", {}).pop(pane_id, None)
    _with_lock(_do)


def _cleanup_pane_dict(data, pane_id):
    data["msg_to_pane"] = {
        k: v for k, v in data.get("msg_to_pane", {}).items() if v != pane_id
    }
    for key in (
        "pane_to_reply", "pane_to_topic", "pane_to_effort", "pane_to_model",
        "pane_to_agent", "pane_to_session_id", "pane_to_codex_progress",
        "pane_to_agy_status", "pane_to_agy_status_ts", "pane_to_agy_permission", "pane_to_agy_turn",
        "pane_to_agy_following", "pane_to_agy_continuations", "pane_to_agy_mirror", "pane_to_agy_hook_error", "pane_to_startup",
        "pane_to_pending", "pane_to_title", "pane_to_draft_title",
        "pane_to_project", "pane_to_topic_name", "pane_to_header_msg",
        "pane_to_runtime_state", "pane_to_claude_status", "pane_to_claude_permission",
        "pane_to_last_stop_at",
    ):
        data.get(key, {}).pop(pane_id, None)


def cleanup_pane(pane_id):
    def _do(data):
        _cleanup_pane_dict(data, pane_id)
    _with_lock(_do)


def prune_orphan_panes(live_panes):
    """Удаляет ключи мёртвых pane_id, которых уже нет ни в tmux, ни в pane_to_topic."""
    live_set = set(live_panes or ())
    removed = []

    def _do(data):
        tracked = set((data.get("pane_to_topic") or {}).keys())
        orphans = set()
        for key, mapping in data.items():
            if key.startswith("pane_to_") and isinstance(mapping, dict):
                for pane_id in mapping:
                    if pane_id not in live_set and pane_id not in tracked:
                        orphans.add(pane_id)
        for pane_id in (data.get("msg_to_pane") or {}).values():
            if pane_id not in live_set and pane_id not in tracked:
                orphans.add(pane_id)
        for pane_id in sorted(orphans):
            _cleanup_pane_dict(data, pane_id)
            removed.append(pane_id)

    _with_lock(_do)
    return removed


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: tg_sessions.py <command> [args...]", file=sys.stderr)
        sys.exit(1)

    cmd = sys.argv[1]

    if cmd == "save_route" and len(sys.argv) == 4:
        save_route(sys.argv[2], sys.argv[3])
    elif cmd == "save_reply_to" and len(sys.argv) == 4:
        save_reply_to(sys.argv[2], sys.argv[3])
    elif cmd == "save_topic" and len(sys.argv) == 4:
        save_topic(sys.argv[2], sys.argv[3])
    elif cmd == "save_effort" and len(sys.argv) == 4:
        save_effort(sys.argv[2], sys.argv[3])
    elif cmd == "get_effort" and len(sys.argv) == 3:
        result = get_effort(sys.argv[2])
        if result:
            print(result)
    elif cmd == "save_model" and len(sys.argv) == 4:
        save_model(sys.argv[2], sys.argv[3])
    elif cmd == "get_model" and len(sys.argv) == 3:
        result = get_model(sys.argv[2])
        if result:
            print(result)
    elif cmd == "get_pane" and len(sys.argv) == 3:
        result = get_pane(sys.argv[2])
        if result:
            print(result)
    elif cmd == "get_reply_to" and len(sys.argv) == 3:
        result = get_reply_to(sys.argv[2])
        if result:
            print(result)
    elif cmd == "get_topic" and len(sys.argv) == 3:
        result = get_topic(sys.argv[2])
        if result:
            print(result)
    elif cmd == "cleanup_pane" and len(sys.argv) == 3:
        cleanup_pane(sys.argv[2])
    else:
        print(f"Unknown command: {cmd}", file=sys.stderr)
        sys.exit(1)
