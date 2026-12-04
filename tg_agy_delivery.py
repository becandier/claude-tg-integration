"""Deliver Telegram turns to an interactive Antigravity pane."""

import json
from pathlib import Path
import re
import time

import tg_sessions
from tg_codex_submit_hook import PROMPT_MARKER
from tg_output import telegram_parts


BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"
CONVERSATION_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
TURN_TIMEOUT = 30 * 60
INPUT_TIMEOUT = 90
_TURN_MAP = "pane_to_agy_turn"


def native_idle(status):
    return (
        status.get("agent_state") == "idle" and status.get("tool_confirmation_pending") is False
        and not status.get("pending_input_count")
    )


def literal_prompt(text, message_id):
    # Terminal control characters can end a bracketed paste before its boundary.
    text = "".join(char for char in text if char in "\n\t" or ord(char) >= 32 and not 127 <= ord(char) <= 159)
    marker = f"{PROMPT_MARKER} [tg-message-id:{message_id}] "
    if text.startswith(marker):
        return text
    if text.startswith(PROMPT_MARKER + " "):
        text = text[len(PROMPT_MARKER) + 1:]
    return marker + text


def transcript_paths(conversation):
    if not CONVERSATION_RE.fullmatch(conversation):
        return ()
    directory = BRAIN_DIR / conversation / ".system_generated" / "logs"
    return (directory / "transcript_full.jsonl", directory / "transcript.jsonl")


def _path_position(path):
    try:
        info = path.stat()
        return [info.st_ino, info.st_size]
    except OSError:
        return [0, 0]


def _turn_in_file(path, position, message_id):
    marker = f"{PROMPT_MARKER} [tg-message-id:{message_id}] "
    found = False
    answer = ""
    if not path.is_file():
        return found, answer
    try:
        with path.open("rb") as stream:
            inode, offset = position
            actual_inode, size = _path_position(path)
            if actual_inode == inode and offset <= size:
                stream.seek(offset)
            for raw in stream:
                if not raw.endswith(b"\n"):
                    break
                try:
                    record = json.loads(raw)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(record, dict):
                    continue
                kind = record.get("type")
                content = record.get("content")
                if kind == "USER_INPUT":
                    if record.get("source") != "USER_EXPLICIT" or record.get("status") != "DONE":
                        continue
                    if found:
                        break
                    if isinstance(content, str):
                        request = content.removeprefix("<USER_REQUEST>\n").lstrip()
                        found = request.startswith(marker)
                    continue
                if found and kind == "PLANNER_RESPONSE" and record.get("source") == "MODEL":
                    if record.get("status") == "DONE" and not record.get("tool_calls") and isinstance(content, str):
                        answer = content.strip()
                    else:
                        answer = ""
    except OSError:
        return False, ""
    return found, answer


def _read_turn(conversation, turn):
    for path in transcript_paths(conversation):
        found, answer = _turn_in_file(path, turn["positions"].get(path.name, [0, 0]), turn["message_id"])
        if found:
            return True, answer
    return False, ""


def _owns(data, pane, session, topic):
    startup = data.get("pane_to_startup", {}).get(pane, {})
    return (
        startup.get("native") is True and startup.get("session") == session
        and data.get("pane_to_topic", {}).get(pane) == topic
        and data.get("pane_to_agent", {}).get(pane) == "antigravity"
    )


def _claim(pane, session, topic, conversation):
    positions = {path.name: _path_position(path) for path in transcript_paths(conversation)}
    claimed = None

    def change(data):
        nonlocal claimed
        turns = data.setdefault(_TURN_MAP, {})
        pending = data.get("pane_to_pending", {}).get(pane, [])
        if not pending or pane in turns or not _owns(data, pane, session, topic):
            return
        claimed = pending.pop(0)
        data["pane_to_startup"][pane]["last_submitted_id"] = claimed["message_id"]
        turns[pane] = {
            "message_id": claimed["message_id"], "session": session, "conversation": conversation,
            "started_at": time.time(), "positions": positions, "chunks_sent": 0,
        }
        if not pending:
            data.get("pane_to_pending", {}).pop(pane, None)

    tg_sessions._with_lock(change)
    return claimed


def _update(pane, session, topic, turn, **updates):
    def change(data):
        turns = data.get(_TURN_MAP, {})
        current = turns.get(pane)
        if not _owns(data, pane, session, topic) or not current or current != turn:
            return
        if not updates:
            turns.pop(pane, None)
        else:
            current.update(updates)

    tg_sessions._with_lock(change)
    if updates:
        turn.update(updates)


def _reply(send, pane, topic, message_id, chunk, parse_mode=None, fallback=None):
    result = send(chunk, topic_id=topic, reply_to=message_id, parse_mode=parse_mode)
    if parse_mode and result.get("error_code") == 400 and "can't parse entities" in result.get("description", "").lower():
        result = send(fallback, topic_id=topic, reply_to=message_id)
    if result.get("ok"):
        reply_id = result.get("result", {}).get("message_id")
        if reply_id:
            tg_sessions.save_route(reply_id, pane)
        return True
    return False


def pump(pane, session, topic, status, *, submit, send):
    """Advance one turn, without ever replaying a claimed terminal submission."""
    data = tg_sessions._load()
    state = data.get("pane_to_startup", {}).get(pane, {})
    if not _owns(data, pane, session, topic) or status.get("session") != (state.get("status_session") or session):
        return
    turn = data.get(_TURN_MAP, {}).get(pane)
    conversation = status.get("conversation_id") or ""
    if not CONVERSATION_RE.fullmatch(conversation):
        conversation = ""
    idle = native_idle(status)
    if not turn:
        if idle and data.get("pane_to_pending", {}).get(pane):
            claimed = _claim(pane, session, topic, conversation)
            if claimed:
                message_id = claimed["message_id"]
                tg_sessions.save_reply_to(pane, message_id)
                result = submit(literal_prompt(claimed["text"], message_id))
                if result == "not_pasted":
                    turn = tg_sessions._load().get(_TURN_MAP, {}).get(pane)
                    if turn and turn["message_id"] == message_id:
                        _update(pane, session, topic, turn, submit_failed=True)
        return
    if turn["session"] != session:
        return

    message_id = turn["message_id"]
    elapsed = time.time() - turn["started_at"]
    expected = turn["conversation"]
    error = ""
    if turn.get("submit_failed"):
        error = "⚠️ Не удалось вставить запрос в Antigravity. Проверь терминал и повтори сообщение."
    elif expected and conversation and expected != conversation:
        error = "⚠️ В терминале Antigravity открылась другая сессия. Проверь исходный запрос."
    elif status.get("agent_state") == "error":
        error = "⚠️ Antigravity сообщил об ошибке. Проверь запрос в терминале."
    if not expected and conversation:
        _update(pane, session, topic, turn, conversation=conversation)
        expected = conversation
    seen, answer = _read_turn(expected, turn) if expected else (False, "")
    if idle and answer and not error:
        for index, (chunk, parse_mode, fallback) in enumerate(telegram_parts(answer)):
            if index < turn["chunks_sent"]:
                continue
            if not _reply(send, pane, topic, message_id, chunk, parse_mode, fallback):
                return
            _update(pane, session, topic, turn, chunks_sent=index + 1)
        _update(pane, session, topic, turn)
        return
    if not error and (elapsed >= TURN_TIMEOUT or idle and not seen and elapsed >= INPUT_TIMEOUT):
        error = "⚠️ Не удалось подтвердить ответ Antigravity. Проверь запрос в терминале."
    if error and _reply(send, pane, topic, message_id, error):
        _update(pane, session, topic, turn)
