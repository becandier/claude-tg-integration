"""Deliver Telegram turns to an interactive Antigravity pane."""

import hashlib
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


def _prompt_marker(message_id):
    return f"{PROMPT_MARKER} [tg-message-id:{message_id}] "


def literal_prompt(text, message_id):
    # Terminal control characters can end a bracketed paste before its boundary.
    text = "".join(char for char in text if char in "\n\t" or ord(char) >= 32 and not 127 <= ord(char) <= 159)
    marker = _prompt_marker(message_id)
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
    marker = _prompt_marker(message_id)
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
        startup = data["pane_to_startup"][pane]
        previous = startup.get("last_agy_answer", {})
        while pending:
            item = pending.pop(0)
            message_id = item["message_id"]
            payload = item["text"].removeprefix(_prompt_marker(message_id))
            digest = hashlib.sha256(payload.encode()).hexdigest()
            startup["last_submitted_id"] = message_id
            # Telegram assigns message IDs in chat order, even when getUpdates is delayed.
            if (previous.get("topic") == topic and previous.get("conversation") == conversation
                    and previous.get("input_hash") == digest and type(message_id) is int
                    and previous["message_id"] < message_id < previous["first_reply_id"]):
                continue
            claimed = item
            startup.pop("last_agy_answer", None)
            turns[pane] = {
                "message_id": message_id, "input_hash": digest, "session": session,
                "conversation": conversation, "started_at": time.time(),
                "positions": positions, "chunks_sent": 0,
            }
            break
        if not pending:
            data.get("pane_to_pending", {}).pop(pane, None)

    tg_sessions._with_lock(change)
    return claimed


def _update(pane, session, topic, turn, *, completed=False, **updates):
    def change(data):
        turns = data.get(_TURN_MAP, {})
        current = turns.get(pane)
        if not _owns(data, pane, session, topic) or not current or current != turn:
            return
        if updates:
            current.update(updates)
            return
        if (completed and current.get("input_hash") and type(current["message_id"]) is int
                and type(current.get("first_reply_id")) is int):
            data["pane_to_startup"][pane]["last_agy_answer"] = {
                "topic": topic, "conversation": current["conversation"], "input_hash": current["input_hash"],
                "message_id": current["message_id"], "first_reply_id": current["first_reply_id"],
            }
        turns.pop(pane, None)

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
        return result
    return None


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
    if status.get("tool_confirmation_pending") is True:
        if not turn.get("waiting_for_permission"):
            _update(pane, session, topic, turn, waiting_for_permission=True)
        return
    if turn.get("waiting_for_permission"):
        _update(pane, session, topic, turn, waiting_for_permission=False, started_at=time.time())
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
            receipt = _reply(send, pane, topic, message_id, chunk, parse_mode, fallback)
            if not receipt:
                return
            progress = {"chunks_sent": index + 1}
            if index == 0:
                progress["first_reply_id"] = receipt.get("result", {}).get("message_id")
            _update(pane, session, topic, turn, **progress)
        _update(pane, session, topic, turn, completed=True)
        return
    if not error and (elapsed >= TURN_TIMEOUT or idle and not seen and elapsed >= INPUT_TIMEOUT):
        error = "⚠️ Не удалось подтвердить ответ Antigravity. Проверь запрос в терминале."
    if error and _reply(send, pane, topic, message_id, error):
        _update(pane, session, topic, turn)
