"""Deliver Telegram turns to an interactive Antigravity pane."""

from __future__ import annotations

from dataclasses import dataclass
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
INPUT_NOTICE_DELAY = 90
_TURN_MAP = "pane_to_agy_turn"
_FOLLOWING_MAP = "pane_to_agy_following"


def native_idle(status):
    return (
        status.get("agent_state") == "idle" and status.get("tool_confirmation_pending") is False
        and not status.get("pending_input_count")
    )


def native_accepts_input(status):
    return native_idle(status) or (
        status.get("agent_state") in ("working", "tool_use")
        and status.get("tool_confirmation_pending") is False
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


def _tagged_span(request, record, start):
    """Match the exact terminal payload so a marker quoted in user text cannot split a turn."""
    marker = _prompt_marker(record["message_id"])
    if not request.startswith(marker, start):
        return None
    size = record.get("payload_length")
    if type(size) is not int:
        return None  # Older bridge records can still match at the start of USER_INPUT.
    start += len(marker)
    end = start + size
    if end > len(request) or (end < len(request) and request[end] != "\n"):
        return None
    if hashlib.sha256(request[start:end].encode()).hexdigest() != record["input_hash"]:
        return None
    return end


def _tagged_end(request, record, offset):
    marker = _prompt_marker(record["message_id"])
    pos = request.find(marker, offset)
    while pos >= 0:
        if pos == 0 or request[pos - 1] == "\n":
            end = _tagged_span(request, record, pos)
            if end is not None:
                return end
        pos = request.find(marker, pos + len(marker))
    return None


def _request_group(content, turn, following):
    request = content
    if content.startswith("<USER_REQUEST>\n"):
        request = content[len("<USER_REQUEST>\n"):].rsplit("\n</USER_REQUEST>", 1)[0]
    if "payload_length" not in turn:
        # A previous watcher submitted only one message at a time.
        return [turn["message_id"]] if request.lstrip().startswith(_prompt_marker(turn["message_id"])) else []
    # agy combines the native queue into one USER_INPUT. Terminal messages can
    # occur before or between Telegram messages in that same record.
    group = []
    offset = 0
    for record in (turn, *following):
        end = _tagged_end(request, record, offset)
        if end is None:
            break
        group.append(record["message_id"])
        offset = end + 1
    return group


@dataclass
class NativeResponse:
    group: tuple = ()
    answer: str = ""
    closed: bool = False
    terminal_status: str = ""
    input_step: int | None = None
    input_offset: tuple | None = None


def _turn_in_file(path, position, turn, following):
    result = NativeResponse()
    if not path.is_file():
        return result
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
                    if result.group:
                        result.closed = True
                        break
                    step = record.get("step_index")
                    if type(step) is int and step <= turn.get("after_input_step", -1):
                        continue
                    if isinstance(content, str):
                        result.group = tuple(_request_group(content, turn, following))
                    if result.group:
                        result.input_offset = (path.name, actual_inode, stream.tell())
                        result.input_step = step if type(step) is int else None
                elif result.group and kind == "PLANNER_RESPONSE" and record.get("source") == "MODEL":
                    status = record.get("status")
                    result.terminal_status = status if status in ("CANCELED", "FAILED") else ""
                    if status == "DONE" and not record.get("tool_calls") and isinstance(content, str):
                        result.answer = content.strip()
                    else:
                        result.answer = ""
    except OSError:
        return NativeResponse()
    return result


def _read_turn(conversation, turn, following):
    for path in transcript_paths(conversation):
        result = _turn_in_file(path, turn["positions"].get(path.name, [0, 0]), turn, following)
        if result.group:
            return result
    return NativeResponse()


def _owns(data, pane, session, topic):
    startup = data.get("pane_to_startup", {}).get(pane, {})
    return (
        startup.get("native") is True and startup.get("session") == session
        and data.get("pane_to_topic", {}).get(pane) == topic
        and data.get("pane_to_agent", {}).get(pane) == "antigravity"
    )


def _claim(pane, session, topic, conversation, *, working):
    positions = {path.name: _path_position(path) for path in transcript_paths(conversation)}
    claimed = None

    def change(data):
        nonlocal claimed
        turns = data.setdefault(_TURN_MAP, {})
        head = turns.get(pane)
        pending = data.get("pane_to_pending", {}).get(pane, [])
        if not pending or not _owns(data, pane, session, topic):
            return
        if head and (head["session"] != session
                     or head["conversation"] and conversation and head["conversation"] != conversation):
            return
        if head and not working and not head.get("input_notice_sent"):
            return
        following = data.get(_FOLLOWING_MAP, {}).get(pane, [])
        last = following[-1] if following else head
        startup = data["pane_to_startup"][pane]
        previous = startup.get("last_agy_answer", {})
        while pending:
            item = pending[0]
            message_id = item["message_id"]
            payload = literal_prompt(item["text"], message_id).removeprefix(_prompt_marker(message_id))
            digest = hashlib.sha256(payload.encode()).hexdigest()
            pending.pop(0)
            previous_id = startup.get("last_submitted_id")
            startup["last_submitted_id"] = (max(message_id, previous_id)
                if type(message_id) is int and type(previous_id) is int else message_id)
            if last and last.get("input_hash") == digest and not last.get("first_reply_id"):
                # Keep a potential retry with its turn. Different messages behind
                # it can enter the native queue immediately.
                last.setdefault("repeats", []).append(item)
                continue
            adjacent = last if last else previous
            if ((last or previous.get("topic") == topic and previous.get("conversation") == conversation)
                    and adjacent.get("input_hash") == digest and type(message_id) is int
                    and type(adjacent.get("first_reply_id")) is int
                    and adjacent["message_id"] < message_id < adjacent["first_reply_id"]):
                continue
            claimed = item
            record = {
                "message_id": message_id, "input_hash": digest, "session": session,
                "conversation": conversation, "started_at": time.time(),
                "positions": positions, "chunks_sent": 0,
                "payload_length": len(payload),
            }
            if head:
                data.setdefault(_FOLLOWING_MAP, {}).setdefault(pane, []).append(record)
            else:
                turns[pane] = record
            break
        if not pending:
            data.get("pane_to_pending", {}).pop(pane, None)

    tg_sessions._with_lock(change)
    return claimed


def _update(pane, session, topic, turn, *, completed=False, observation=None, **updates):
    applied = False

    def change(data):
        nonlocal applied
        turns = data.get(_TURN_MAP, {})
        current = turns.get(pane)
        if not _owns(data, pane, session, topic) or not current or current != turn:
            return
        if updates:
            current.update(updates)
            applied = True
            return
        following = data.get(_FOLLOWING_MAP, {}).get(pane, [])
        # One native answer can cover consecutive Telegram messages in the same
        # USER_INPUT. Retire that exact prefix atomically with the reply receipt.
        retired = [current]
        group = observation.group if observation else ()
        if group:
            siblings = following[:len(group) - 1]
            if [current["message_id"], *(item["message_id"] for item in siblings)] != list(group):
                return
            retired.extend(siblings)
            del following[:len(siblings)]
        first_reply = current.get("first_reply_id") if completed else None
        retries = [
            repeat for item in retired for repeat in item.get("repeats", [])
            if (type(first_reply) is not int or type(repeat["message_id"]) is not int
                or repeat["message_id"] >= first_reply)
        ]
        if retries:
            pending = data.setdefault("pane_to_pending", {}).setdefault(pane, [])
            pending[:0] = retries
        startup = data["pane_to_startup"][pane]
        last = retired[-1]
        if last.get("input_hash") and type(last["message_id"]) is int and type(first_reply) is int:
            startup["last_agy_answer"] = {
                "topic": topic, "conversation": current["conversation"], "input_hash": last["input_hash"],
                "message_id": last["message_id"], "first_reply_id": first_reply,
            }
        else:
            startup.pop("last_agy_answer", None)
        if observation and observation.input_offset:
            # Queued items can share a claim offset. Once a USER_INPUT has
            # been answered it cannot serve again, even if its body quoted
            # another queued Telegram message verbatim.
            name, inode, offset = observation.input_offset
            for record in following:
                if record["conversation"] not in ("", current["conversation"]):
                    continue
                old_inode, old_offset = record["positions"].get(name, [0, 0])
                if old_inode != inode or old_offset < offset:
                    record["positions"][name] = [inode, offset]
                if observation.input_step is not None:
                    record["after_input_step"] = max(observation.input_step, record.get("after_input_step", -1))
        if following:
            turns[pane] = following.pop(0)
            turns[pane]["started_at"] = time.time()
        else:
            turns.pop(pane, None)
        if not following:
            data.get(_FOLLOWING_MAP, {}).pop(pane, None)
        applied = True

    tg_sessions._with_lock(change)
    if applied and updates:
        turn.update(updates)
    return applied


def _submit_next(pane, session, topic, conversation, working, can_submit, submit):
    if not can_submit():
        return
    item = _claim(pane, session, topic, conversation, working=working)
    if not item:
        return
    message_id = item["message_id"]
    result = submit(literal_prompt(item["text"], message_id))
    if result != "defer":
        tg_sessions.save_reply_to(pane, message_id)
    # After a successful or ambiguous Enter the transcript decides the outcome.
    # Only a definite failure before Enter can retire or requeue this input.
    if result not in ("defer", "not_pasted"):
        return

    def finish(data):
        if not _owns(data, pane, session, topic):
            return
        head = data.get(_TURN_MAP, {}).get(pane)
        following = data.get(_FOLLOWING_MAP, {}).get(pane, [])
        last = following[-1] if following else head
        if not last or last["message_id"] != message_id:
            return
        if result == "not_pasted":
            last["submit_failed"] = True
            return
        # The submitter rechecked the live UI and guarantees it sent no keys.
        if following:
            following.pop()
            if not following:
                data[_FOLLOWING_MAP].pop(pane, None)
        else:
            data[_TURN_MAP].pop(pane, None)
        data.setdefault("pane_to_pending", {}).setdefault(pane, []).insert(0, item)

    tg_sessions._with_lock(finish)


def _reply(send, pane, topic, message_id, chunk, parse_mode=None, fallback=None):
    result = send(chunk, topic_id=topic, reply_to=message_id, parse_mode=parse_mode)
    if parse_mode and result.get("error_code") == 400 and "can't parse entities" in result.get("description", "").lower():
        result = send(fallback, topic_id=topic, reply_to=message_id)
    if result.get("ok"):
        reply_id = result.get("result", {}).get("message_id")
        if type(reply_id) is int and reply_id > 0:
            tg_sessions.save_route(reply_id, pane)
            return result
    return None


def _send_final(pane, session, topic, turn, send):
    final = NativeResponse(**turn["pending_reply"])
    for index, (chunk, parse_mode, fallback) in enumerate(telegram_parts(final.answer)):
        if index < turn["chunks_sent"]:
            continue
        receipt = _reply(send, pane, topic, turn["message_id"], chunk, parse_mode, fallback)
        if not receipt:
            return
        progress = {"chunks_sent": index + 1}
        if index == 0:
            progress["first_reply_id"] = receipt["result"]["message_id"]
        if not _update(pane, session, topic, turn, **progress):
            return
    _update(pane, session, topic, turn, completed=True, observation=final)


def pump(pane, session, topic, status, *, submit, send, can_submit=lambda: True):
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
    if (native_accepts_input(status) and data.get("pane_to_pending", {}).get(pane)
            and (not turn or not idle or turn.get("input_notice_sent"))):
        _submit_next(pane, session, topic, conversation, not idle, can_submit, submit)
        if turn:
            data = tg_sessions._load()
            turn = data.get(_TURN_MAP, {}).get(pane)
    if not turn:
        return
    if turn["session"] != session:
        return

    if turn.get("pending_reply"):
        _send_final(pane, session, topic, turn, send)
        return
    message_id = turn["message_id"]
    if status.get("tool_confirmation_pending") is True:
        if not turn.get("waiting_for_permission"):
            _update(pane, session, topic, turn, waiting_for_permission=True, unconfirmed_idle_since=None)
        return
    if turn.get("waiting_for_permission"):
        _update(pane, session, topic, turn, waiting_for_permission=False, started_at=time.time())
    expected = turn["conversation"]
    error = ""
    if turn.get("submit_failed"):
        error = "⚠️ Не удалось вставить запрос в Antigravity. Проверь терминал и повтори сообщение."
    elif expected and conversation and expected != conversation:
        error = "⚠️ В терминале Antigravity открылась другая сессия. Проверь исходный запрос."
    if not expected and conversation:
        _update(pane, session, topic, turn, conversation=conversation)
        expected = conversation
    following = data.get(_FOLLOWING_MAP, {}).get(pane, [])
    result = _read_turn(expected, turn, following) if expected else NativeResponse()
    settled = idle or result.closed
    terminal = settled or status.get("agent_state") == "error"
    if not error and terminal and result.terminal_status == "CANCELED":
        error = "⚠️ Antigravity отменил этот запрос."
    elif not error and terminal and result.terminal_status == "FAILED":
        error = "⚠️ Antigravity завершил этот запрос с ошибкой. Подробности в терминале."
    elif not error and result.closed and not result.answer:
        error = "⚠️ Antigravity перешёл к следующему запросу без отдельного ответа на это сообщение."
    elif (not error and status.get("agent_state") == "error"
          and not (result.group or turn.get("input_confirmed"))):
        error = "⚠️ Antigravity сообщил об ошибке. Проверь запрос в терминале."
    if settled and result.answer and not error:
        # Keep the exact answer and its native group until Telegram acknowledges
        # every chunk, even if the CLI has since switched to a different chat.
        pending_reply = {
            "answer": result.answer, "group": list(result.group),
            "input_step": result.input_step,
            "input_offset": list(result.input_offset) if result.input_offset else None,
        }
        if _update(pane, session, topic, turn, pending_reply=pending_reply):
            _send_final(pane, session, topic, turn, send)
        return
    if not error:
        if result.group or turn.get("input_confirmed"):
            if not turn.get("input_confirmed"):
                _update(pane, session, topic, turn, input_confirmed=True, unconfirmed_idle_since=None, input_notice_sent=False)
            return
        # A late transcript can still confirm this message. Only an observed
        # later input in the same native FIFO can show that it was skipped.
        if turn.get("input_notice_sent"):
            if expected and following and _read_turn(expected, following[0], []).group:
                error = "⚠️ Gemini принял следующее сообщение. В журнале CLI нет записи о получении этого."
            else:
                return
        elif not idle:
            if turn.get("unconfirmed_idle_since") is not None:
                _update(pane, session, topic, turn, unconfirmed_idle_since=None)
            return
        elif turn.get("unconfirmed_idle_since") is None:
            _update(pane, session, topic, turn, unconfirmed_idle_since=time.time())
        elif time.time() - turn["unconfirmed_idle_since"] >= INPUT_NOTICE_DELAY:
            notice = "Gemini ещё не подтвердил получение сообщения. Мост продолжает ждать. Можно проверить поле ввода в терминале."
            if _reply(send, pane, topic, message_id, notice):
                _update(pane, session, topic, turn, input_notice_sent=True)
    if error and _reply(send, pane, topic, message_id, error):
        _update(pane, session, topic, turn, observation=result)
