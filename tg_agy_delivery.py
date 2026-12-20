"""Deliver Telegram turns to an interactive Antigravity pane."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
import time

import tg_agy_status
import tg_sessions
from tg_codex_submit_hook import PROMPT_MARKER
from tg_output import telegram_parts


BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"
CONVERSATION_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
INPUT_NOTICE_DELAY = 90
CONFIRMED_IDLE_ERROR_DELAY = 15
_TURN_MAP = "pane_to_agy_turn"
_FOLLOWING_MAP = "pane_to_agy_following"
_CONTINUATIONS = "pane_to_agy_continuations"
_MIRROR_MAP = "pane_to_agy_mirror"
_HOOK_ERROR_MAP = "pane_to_agy_hook_error"
AUTO_RETRY_MAX = 3
AUTO_RETRY_DELAY = 4.0
AUTO_RETRY_SETTLE_DELAY = 3.0
AUTO_RETRY_PROMPT = "Продолжай"
HOOK_ERROR_TTL = 60.0
_NON_RETRYABLE_ERROR_RE = re.compile(
    r"PermissionDenied|PERMISSION_DENIED|\bHTTP\s*403\b|\bcode\s*403\b|\bstatus[:=\s]*40[0134]\b|"
    r"Verify your account|Verification Required|Forbidden|Unauthorized|Bad Request|"
    r"Unauthenticated|UNAUTHENTICATED|\bHTTP\s*401\b|\bcode\s*401\b|"
    r"authenticating|вход в Google|Eligibility Check|Location blocked|invalid_grant|"
    r"RESOURCE_EXHAUSTED|quota|\b429\b|rate.?limit|exhausted your capacity|too many requests|"
    r"MAX_TOKEN_BUDGET_EXCEEDED|MAX_INVOCATIONS|"
    r"INVALID_ARGUMENT|\bHTTP\s*400\b|\bcode\s*400\b|FAILED_PRECONDITION|"
    r"NOT_FOUND|\bHTTP\s*404\b|\bcode\s*404\b|context length|prompt is too long|token limit|"
    r"CANCELED|отменил этот запрос|Не удалось вставить запрос|открылась другая сессия",
    re.I,
)
_TRANSIENT_NETWORK_ERROR_RE = re.compile(
    r"Bad Gateway|Service Unavailable|Gateway Timeout|Internal Server Error|"
    r"(?:\bHTTP\s*|\bcode\s*|\bstatus[:=\s]*)(?:500|502|503|504)\b|\bUNAVAILABLE\b|"
    r"unexpected EOF|\bEOF\b|stream reading error|stream terminated|stream error|"
    r"connection reset|connection refused|broken pipe|transport is closing|"
    r"use of closed network connection|i/o timeout|TLS handshake timeout|"
    r"connect(?:ion)?\s+timed?\s*out|read\s+timeout|request\s+timeout|gateway\s+timeout|"
    r"client\.timeout|context deadline exceeded|DEADLINE_EXCEEDED|"
    r"http2: client connection lost|server closed idle connection|GOAWAY|"
    r"no such host|temporary failure in name resolution|remote error: tls",
    re.I,
)
_TG_MARKER_RE = re.compile(r"(?:^|\n)" + re.escape(PROMPT_MARKER) + r" \[tg-message-id:\d+\] ")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_TUI_BORDER_RE = re.compile(r"[╭╰┌└]?[─━]{3,}[╮╯┐┘]?")
_TUI_ERROR_HEAD_RE = re.compile(r"^(?:⚠|✕|✗|✖|❌)\s*(.+)$")
_TUI_ERROR_DETAIL_RE = re.compile(r"^\s+⎿\s*(.*)$")
_TUI_FOOTER_HINTS = ("? for shortcuts", "esc to cancel", "↑/↓ navigate", "enter confirm", "enter select")
_MAX_TERMINAL_ERROR_LEN = 800


def is_transient_network_error(error_text: str) -> bool:
    """Return True only for transient network/upstream failures safe to auto-continue."""
    if not isinstance(error_text, str) or not error_text.strip():
        return False
    if _NON_RETRYABLE_ERROR_RE.search(error_text):
        return False
    return bool(_TRANSIENT_NETWORK_ERROR_RE.search(error_text))


def record_hook_error(
    pane: str,
    error_text: str,
    *,
    reason: str = "ERROR",
    conversation: str = "",
    suppressed: bool = False,
    transient: bool | None = None,
) -> None:
    """Store a Stop-hook error so pump() can react immediately without waiting for idle timeout."""
    clean = (error_text or "").strip()
    if not pane or not clean:
        return
    is_transient = (
        bool(transient) if transient is not None
        else (is_transient_network_error(clean) and reason == "ERROR")
    )
    entry = {
        "error": clean,
        "reason": reason,
        "conversation_id": conversation,
        "transient": is_transient,
        "suppressed": bool(suppressed),
        "ts": time.time(),
    }

    def change(data):
        data.setdefault(_HOOK_ERROR_MAP, {})[pane] = entry

    tg_sessions._with_lock(change)


def _clear_hook_error(pane: str) -> None:
    def change(data):
        data.get(_HOOK_ERROR_MAP, {}).pop(pane, None)

    tg_sessions._with_lock(change)


def _peek_hook_error(data: dict, pane: str, conversation: str = "", *, min_ts: float = 0.0) -> dict | None:
    entry = data.get(_HOOK_ERROR_MAP, {}).get(pane)
    if not isinstance(entry, dict):
        return None
    ts = entry.get("ts")
    if not isinstance(ts, (int, float)):
        return None
    now = time.time()
    if now - ts > HOOK_ERROR_TTL or ts < min_ts:
        return None
    hook_conv = entry.get("conversation_id") or ""
    if conversation and hook_conv and hook_conv != conversation:
        return None
    return entry


def has_pending_auto_retry(pane: str) -> bool:
    """Return True when the pane has a scheduled auto-retry waiting for an empty composer."""
    turn = tg_sessions._load().get(_TURN_MAP, {}).get(pane)
    return isinstance(turn, dict) and bool(turn.get("auto_retry_pending"))


def extract_terminal_error(screen_text: str, message_id) -> str:
    """Extract an Antigravity CLI error block printed right after this message_id in the TUI."""
    if not screen_text or message_id is None:
        return ""
    raw_lines = [_ANSI_RE.sub("", line).rstrip() for line in screen_text.splitlines()]
    # Trim the bottom composer and footer so drafts or status bars are never scanned.
    non_empty = [i for i, line in enumerate(raw_lines) if line.strip()]
    if not non_empty:
        return ""
    tail_footer = " ".join(raw_lines[i].strip().lower() for i in non_empty[-4:])
    cutoff = len(raw_lines)
    if any(hint in tail_footer for hint in _TUI_FOOTER_HINTS):
        borders = [i for i, line in enumerate(raw_lines) if _TUI_BORDER_RE.fullmatch(line.strip())]
        last_non_empty = non_empty[-1]
        # Trim only the active bottom composer/drawer borders right above the footer.
        # When an overlay (e.g. feedback survey) replaces the composer, the last border
        # belongs to an earlier turn separator and must not hide the error below it.
        if borders and last_non_empty - borders[-1] <= 4:
            after_last = [raw_lines[k] for k in range(borders[-1] + 1, last_non_empty + 1) if raw_lines[k].strip()]
            if not any(
                ln.startswith("> ") or _TUI_ERROR_HEAD_RE.match(ln) or "[tg-message-id:" in ln
                for ln in after_last
            ):
                if len(borders) >= 2:
                    between = raw_lines[borders[-2] + 1:borders[-1]]
                    if not any(
                        _TUI_ERROR_HEAD_RE.match(ln) or "[tg-message-id:" in ln
                        for ln in between
                    ):
                        cutoff = borders[-2]
                    else:
                        cutoff = borders[-1]
                else:
                    cutoff = borders[-1]
    body = raw_lines[:cutoff]

    needle = f"[tg-message-id:{message_id}]"
    marker_idx = -1
    for i, line in enumerate(body):
        if needle in line:
            marker_idx = i
    if marker_idx < 0:
        return ""

    i = marker_idx + 1
    while i < len(body):
        line = body[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        if _TUI_BORDER_RE.fullmatch(stripped) or line.startswith("> ") or stripped.startswith("┃"):
            break
        match = _TUI_ERROR_HEAD_RE.match(line)
        if not match:
            i += 1
            continue
        title = match.group(1).strip()
        details: list[str] = []
        j = i + 1
        while j < len(body):
            sub = body[j]
            sub_stripped = sub.strip()
            if not sub_stripped or _TUI_BORDER_RE.fullmatch(sub_stripped) or sub.startswith("> ") or sub_stripped.startswith("┃"):
                break
            detail_match = _TUI_ERROR_DETAIL_RE.match(sub)
            if detail_match:
                part = detail_match.group(1).strip()
                if part:
                    details.append(part)
                j += 1
                continue
            if sub.startswith("  ") or sub_stripped.startswith("Error ID:"):
                details.append(sub_stripped)
                j += 1
                continue
            break
        detail_text = " ".join(details).strip()
        if title and detail_text:
            msg = f"⚠️ Antigravity ({title}): {detail_text}"
        else:
            msg = f"⚠️ Antigravity: {title or detail_text}"
        if len(msg) > _MAX_TERMINAL_ERROR_LEN:
            msg = msg[:_MAX_TERMINAL_ERROR_LEN - 1].rstrip() + "…"
        return msg
    return ""


def native_idle(status):
    return (
        status.get("agent_state") == "idle" and status.get("tool_confirmation_pending") is False
        and not status.get("pending_input_count")
    )


def native_accepts_input(status):
    return native_idle(status) or (
        status.get("agent_state") in ("working", "tool_use", "reviewing")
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
    terminal_error: str = ""
    input_step: int | None = None
    input_offset: tuple | None = None
    input_start: int | None = None
    input_hash: str = ""
    answer_step: int | None = None


def _format_agy_error(
    result: NativeResponse,
    terminal_error_from_tui: str = "",
    hook_error_text: str = "",
) -> str:
    if terminal_error_from_tui:
        return terminal_error_from_tui
    detail = (result.terminal_error or "").strip() or (hook_error_text or "").strip()
    if detail:
        msg = f"⚠️ Antigravity завершил этот запрос с ошибкой: {detail}"
        if len(msg) > _MAX_TERMINAL_ERROR_LEN:
            msg = msg[:_MAX_TERMINAL_ERROR_LEN - 1].rstrip() + "…"
        return msg
    return "⚠️ Antigravity завершил этот запрос с ошибкой. Подробности в терминале."


def _turn_in_file(path, position, turn, following, *, anchor=None):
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
                    if result.group and anchor is not None:
                        # Any later USER_INPUT ends this already answered turn.
                        result.closed = True
                        break
                    if record.get("source") != "USER_EXPLICIT" or record.get("status") != "DONE":
                        continue
                    if result.group:
                        result.closed = True
                        break
                    step = record.get("step_index")
                    if not isinstance(content, str):
                        continue
                    if anchor is not None:
                        if anchor["input_step"] is not None and step != anchor["input_step"]:
                            continue
                        if hashlib.sha256(content.encode()).hexdigest() != anchor["input_hash"]:
                            continue
                        result.group = (anchor["message_id"],)
                    else:
                        if type(step) is int and step <= turn.get("after_input_step", -1):
                            continue
                        result.group = tuple(_request_group(content, turn, following))
                    if result.group:
                        result.input_offset = (path.name, actual_inode, stream.tell())
                        result.input_start = stream.tell() - len(raw)
                        result.input_hash = hashlib.sha256(content.encode()).hexdigest()
                        result.input_step = step if type(step) is int else None
                elif result.group and kind == "PLANNER_RESPONSE" and record.get("source") == "MODEL":
                    step = record.get("step_index")
                    result.answer_step = step if type(step) is int else None
                    status = record.get("status")
                    result.terminal_status = status if status in ("CANCELED", "FAILED", "ERROR") else ""
                    if result.terminal_status:
                        err_val = record.get("error")
                        result.terminal_error = err_val.strip() if isinstance(err_val, str) else ""
                    else:
                        result.terminal_error = ""
                    tool_calls = record.get("tool_calls")
                    # Allow text accompanying ask_question so interactive questions aren't swallowed.
                    only_question = (
                        isinstance(tool_calls, list) and bool(tool_calls)
                        and all(isinstance(tc, dict) and tc.get("name") == "ask_question" for tc in tool_calls)
                    )
                    if status == "DONE" and (not tool_calls or only_question) and isinstance(content, str):
                        result.answer = content.strip()
                    else:
                        result.answer = ""
                elif result.group and kind == "ERROR_MESSAGE":
                    step = record.get("step_index")
                    if type(step) is int:
                        result.answer_step = step
                    result.terminal_status = "ERROR"
                    err_val = record.get("error")
                    if not (isinstance(err_val, str) and err_val.strip()) and isinstance(content, str):
                        err_val = content
                    if isinstance(err_val, str) and err_val.strip():
                        result.terminal_error = err_val.strip()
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
        if head and not working and not head.get("input_notice_sent") and not head.get("confirmed_idle_stale"):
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
        if (completed and observation and not observation.closed and observation.input_hash
                and observation.input_offset and observation.input_start is not None):
            name, inode, _ = observation.input_offset
            watches = data.setdefault(_CONTINUATIONS, {}).setdefault(pane, [])
            watches.append({
                "session": session, "topic": topic, "conversation": current["conversation"],
                "message_id": current["message_id"], "input_step": observation.input_step,
                "input_hash": observation.input_hash, "position": [name, inode, observation.input_start],
                "sent_hashes": [hashlib.sha256(observation.answer.encode()).hexdigest()],
                "answer_step": observation.answer_step,
            })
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
    _clear_hook_error(pane)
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


def _mark_post_delivery_state(pane: str, conversation: str) -> None:
    """Set 🟡 if background subagents/tasks are still running, otherwise 🟢 completed."""
    live_status = tg_agy_status.native_status(pane)
    db_path = BRAIN_DIR.parent / "conversation_summaries.db"
    if tg_agy_status.agy_has_active_work(live_status, conversation, db_path=db_path):
        tg_sessions.save_runtime_state(pane, "working", detail="subagents")
    else:
        tg_sessions.save_runtime_state(pane, "completed", detail="delivered")


def _send_final(pane, session, topic, turn, send):
    if turn.get("reply_topic", topic) != topic:
        return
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
    if _update(pane, session, topic, turn, completed=True, observation=final):
        _mark_post_delivery_state(pane, turn.get("conversation", ""))


@lru_cache(maxsize=32)
def _continuation_in_file(path, position, message_id, input_step, input_hash, signature):
    # The stat signature invalidates the process-local read cache on append,
    # rotation, or an in-place rewrite. Only the exact original native input
    # can recover the anchor after a rotated log or a watcher restart.
    anchor = {"message_id": message_id, "input_step": input_step, "input_hash": input_hash}
    result = _turn_in_file(path, position, None, (), anchor=anchor)
    if not result.group and position[0] == signature[0] and position[1]:
        result = _turn_in_file(path, (0, 0), None, (), anchor=anchor)
    return result


def _read_continuation(watch):
    name, inode, start = watch["position"]
    for path in transcript_paths(watch["conversation"]):
        try:
            stat = path.stat()
        except OSError:
            continue
        position = (inode, start) if path.name == name else (0, 0)
        signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        result = _continuation_in_file(path, position, watch["message_id"], watch["input_step"],
                                       watch["input_hash"], signature)
        if result.group:
            return result
    return NativeResponse()


def _save_continuation(pane, session, topic, watch, replacement):
    applied = False
    def change(data):
        nonlocal applied
        watches = data.get(_CONTINUATIONS, {}).get(pane, [])
        if not _owns(data, pane, session, topic) or watch not in watches:
            return
        index = watches.index(watch)
        if replacement is None:
            watches.pop(index)
            if not watches:
                data[_CONTINUATIONS].pop(pane)
        else:
            watches[index] = replacement
        applied = True
    tg_sessions._with_lock(change)
    return applied


def _schedule_turn_auto_retry(
    pane, session, topic, turn, result, error, *, auto_retry_max, auto_retry_delay,
):
    attempt = int(turn.get("auto_retry_count") or 0) + 1
    next_after_step = max(
        turn.get("after_input_step", -1),
        result.input_step if type(result.input_step) is int else -1,
        result.answer_step if type(result.answer_step) is int else -1,
    )
    seen_errors = list(turn.get("seen_tui_errors") or [])
    if error and error not in seen_errors:
        seen_errors = (seen_errors + [error])[-8:]
    updated = _update(
        pane, session, topic, turn,
        auto_retry_pending=True,
        auto_retry_at=time.time() + auto_retry_delay,
        auto_retry_count=attempt,
        auto_retry_after_step=next_after_step,
        auto_retry_error=error[:200],
        seen_tui_errors=seen_errors,
        waiting_for_permission=False,
    )
    if updated:
        _clear_hook_error(pane)
        tg_sessions.save_runtime_state(
            pane, "working", detail=f"auto_retry:{attempt}/{auto_retry_max}", error=error[:200],
        )
    return updated


def _schedule_continuation_auto_retry(
    pane, session, topic, watch, result, error, *, auto_retry_max, auto_retry_delay,
):
    attempt = int(watch.get("auto_retry_count") or 0) + 1
    after_step = max(
        watch.get("input_step") if type(watch.get("input_step")) is int else -1,
        result.answer_step if type(result.answer_step) is int else -1,
    )
    scheduled = False

    def change(data):
        nonlocal scheduled
        if not _owns(data, pane, session, topic):
            return
        if (data.get(_TURN_MAP, {}).get(pane)
                or data.get(_FOLLOWING_MAP, {}).get(pane)
                or data.get("pane_to_pending", {}).get(pane)):
            return
        watches = data.get(_CONTINUATIONS, {}).get(pane, [])
        if watch not in watches:
            return
        watches.remove(watch)
        if not watches:
            data[_CONTINUATIONS].pop(pane, None)
        data.setdefault(_TURN_MAP, {})[pane] = {
            "message_id": watch["message_id"],
            "input_hash": "",
            "session": session,
            "conversation": watch["conversation"],
            "started_at": time.time(),
            "positions": {},
            "chunks_sent": 0,
            "payload_length": 0,
            "auto_retry_pending": True,
            "auto_retry_at": time.time() + auto_retry_delay,
            "auto_retry_count": attempt,
            "auto_retry_after_step": after_step,
            "auto_retry_error": error[:200],
            "seen_tui_errors": [error] if error else [],
            "origin_watch": watch,
        }
        scheduled = True

    tg_sessions._with_lock(change)
    if scheduled:
        _clear_hook_error(pane)
        tg_sessions.save_runtime_state(
            pane, "working", detail=f"auto_retry:{attempt}/{auto_retry_max}", error=error[:200],
        )
    return scheduled


def _drop_pending_auto_retry(pane, session, topic, turn, *, restore_watch: bool = False):
    dropped = False

    def change(data):
        nonlocal dropped
        turns = data.get(_TURN_MAP, {})
        current = turns.get(pane)
        if not _owns(data, pane, session, topic) or current != turn:
            return
        turns.pop(pane, None)
        data.get(_HOOK_ERROR_MAP, {}).pop(pane, None)
        repeats = current.get("repeats") or []
        if repeats and not restore_watch:
            pending = data.setdefault("pane_to_pending", {}).setdefault(pane, [])
            pending[:0] = repeats
        if restore_watch and isinstance(current.get("origin_watch"), dict):
            watches = data.setdefault(_CONTINUATIONS, {}).setdefault(pane, [])
            if current["origin_watch"] not in watches:
                watches.append(current["origin_watch"])
        dropped = True

    tg_sessions._with_lock(change)
    return dropped


def _handle_pending_auto_retry(
    pane, session, topic, conversation, status, data, turn, *,
    submit, send, can_submit, auto_retry_max,
):
    if turn.get("interrupted_by_user") or data.get("pane_to_pending", {}).get(pane):
        _drop_pending_auto_retry(pane, session, topic, turn, restore_watch=False)
        return
    expected = turn.get("conversation") or ""
    if expected and conversation and expected != conversation:
        _drop_pending_auto_retry(pane, session, topic, turn, restore_watch=False)
        _reply(
            send, pane, topic, turn["message_id"],
            "⚠️ В терминале Antigravity открылась другая сессия. Проверь исходный запрос.",
        )
        tg_sessions.save_runtime_state(pane, "error", detail="conversation_switched")
        return
    agent_state = status.get("agent_state")
    if agent_state == "authenticating":
        _drop_pending_auto_retry(pane, session, topic, turn, restore_watch=False)
        _reply(
            send, pane, topic, turn["message_id"],
            "🔴 Antigravity требует вход в Google. Авторизуйся в терминале Mac и повтори запрос.",
        )
        tg_sessions.save_runtime_state(pane, "error", detail="authenticating")
        return
    hook_err = _peek_hook_error(data, pane, expected or conversation)
    if hook_err and not hook_err.get("transient"):
        _drop_pending_auto_retry(pane, session, topic, turn, restore_watch=False)
        if hook_err.get("suppressed"):
            msg = f"⚠️ Antigravity завершил этот запрос с ошибкой: {hook_err['error']}"
            _reply(send, pane, topic, turn["message_id"], msg)
        tg_sessions.save_runtime_state(
            pane, "error", detail=hook_err.get("reason") or "delivery_error",
            error=hook_err["error"][:200],
        )
        return
    retry_at = turn.get("auto_retry_at")
    if isinstance(retry_at, (int, float)) and time.time() < retry_at:
        return
    # Only after backoff elapsed, a live working state proves the CLI truly recovered on its own
    # (ignoring out-of-order stale statusLine reports from right before the error).
    if agent_state in ("working", "tool_use"):
        if turn.get("origin_watch"):
            _drop_pending_auto_retry(pane, session, topic, turn, restore_watch=True)
        else:
            prev_count = max(0, int(turn.get("auto_retry_count") or 1) - 1)
            _update(
                pane, session, topic, turn,
                auto_retry_pending=False,
                auto_retry_at=None,
                auto_retry_after_step=None,
                auto_retry_count=prev_count,
            )
        return
    if not native_idle(status):
        return
    if not can_submit():
        return
    target_conv = expected or conversation
    positions = {path.name: _path_position(path) for path in transcript_paths(target_conv)}
    message_id = turn["message_id"]
    prompt_text = literal_prompt(AUTO_RETRY_PROMPT, message_id)
    payload = prompt_text.removeprefix(_prompt_marker(message_id))
    digest = hashlib.sha256(payload.encode()).hexdigest()
    attempt = int(turn.get("auto_retry_count") or 1)
    previous_snapshot = dict(turn)
    next_after_step = turn.get("auto_retry_after_step")
    now = time.time()
    updates = {
        "input_hash": digest,
        "payload_length": len(payload),
        "positions": positions,
        "conversation": target_conv,
        "started_at": now,
        "auto_retry_sent_at": now,
        "chunks_sent": 0,
        "input_confirmed": False,
        "confirmed_idle_since": None,
        "confirmed_idle_stale": False,
        "unconfirmed_idle_since": None,
        "input_notice_sent": False,
        "waiting_for_permission": False,
        "auto_retry_pending": False,
        "auto_retry_at": None,
        "auto_retry_after_step": None,
        "origin_watch": None,
    }
    if type(next_after_step) is int and next_after_step >= 0:
        updates["after_input_step"] = next_after_step
    if not _update(pane, session, topic, turn, **updates):
        return
    res = submit(prompt_text)
    if res != "defer":
        tg_sessions.save_reply_to(pane, message_id)
    if res == "defer":
        def restore(d):
            if _owns(d, pane, session, topic) and d.get(_TURN_MAP, {}).get(pane) == turn:
                d[_TURN_MAP][pane] = previous_snapshot
        tg_sessions._with_lock(restore)
        return
    if res == "not_pasted":
        _update(pane, session, topic, turn, submit_failed=True)
        return
    _clear_hook_error(pane)
    if res:
        tg_sessions.save_runtime_state(
            pane, "working", detail=f"auto_retry:{attempt}/{auto_retry_max}",
        )
        _reply(
            send, pane, topic, message_id,
            f"🔄 Обрыв связи в Antigravity — отправил «{AUTO_RETRY_PROMPT}» ({attempt}/{auto_retry_max})",
        )


def _pump_continuation(
    pane, session, topic, conversation, ready_for_reply, watch, send,
    read_terminal_error=None, *, auto_retry_max=AUTO_RETRY_MAX,
    auto_retry_delay=AUTO_RETRY_DELAY, hook_err=None,
):
    if watch["session"] != session or watch["topic"] != topic:
        return
    pending = watch.get("pending_reply")
    if not pending:
        result = _read_continuation(watch)
        # A foreground status from a different conversation cannot describe
        # this one. Its pinned journal still belongs to the original topic.
        switched = bool(conversation and conversation != watch["conversation"])
        if not (result.closed or switched or ready_for_reply and conversation == watch["conversation"]):
            return
        last_step = watch.get("answer_step")
        step_regressed = (
            result.answer_step is not None and last_step is not None and result.answer_step < last_step
        )
        answer_digest = hashlib.sha256(result.answer.encode()).hexdigest() if result.answer else ""
        has_new_answer = bool(result.answer) and (answer_digest not in watch["sent_hashes"]) and not step_regressed
        is_error = False
        payload_text = result.answer if has_new_answer else ""
        hook_transient = False
        if not has_new_answer and result.terminal_status in ("FAILED", "ERROR") and not step_regressed:
            tui_err = (
                read_terminal_error(watch["message_id"])
                if read_terminal_error is not None and not switched and not result.closed
                else ""
            )
            hook_text = hook_err["error"] if (hook_err and not switched and not result.closed) else ""
            payload_text = _format_agy_error(result, tui_err, hook_text)
            hook_transient = bool(hook_err and hook_err.get("transient"))
            is_error = True
        elif (not has_new_answer and hook_err and hook_err.get("transient")
              and not switched and not result.closed and ready_for_reply and not step_regressed):
            tui_err = (
                read_terminal_error(watch["message_id"])
                if read_terminal_error is not None
                else ""
            )
            payload_text = tui_err or f"⚠️ Antigravity завершил этот запрос с ошибкой: {hook_err['error']}"
            hook_transient = True
            is_error = True
        if is_error and hook_err is not None:
            _clear_hook_error(pane)
        if (is_error and auto_retry_max > 0
                and (is_transient_network_error(payload_text) or hook_transient)
                and not switched and not result.closed
                and int(watch.get("auto_retry_count") or 0) < auto_retry_max):
            if _schedule_continuation_auto_retry(
                pane, session, topic, watch, result, payload_text,
                auto_retry_max=auto_retry_max, auto_retry_delay=auto_retry_delay,
            ):
                return
        digest = hashlib.sha256(payload_text.encode()).hexdigest() if payload_text else ""
        if not payload_text or digest in watch["sent_hashes"] or step_regressed:
            if result.closed:
                _save_continuation(pane, session, topic, watch, None)
            return
        pending = {"answer": payload_text, "step": result.answer_step, "closed": result.closed,
                   "chunks_sent": 0, "is_error": is_error}
        staged = dict(watch, pending_reply=pending)
        if not _save_continuation(pane, session, topic, watch, staged):
            return
        watch = staged
    for index, (chunk, mode, fallback) in enumerate(telegram_parts(pending["answer"])):
        if index < pending["chunks_sent"]:
            continue
        if not _reply(send, pane, topic, watch["message_id"], chunk, mode, fallback):
            return
        pending = dict(pending, chunks_sent=index + 1)
        progress = dict(watch, pending_reply=pending)
        if not _save_continuation(pane, session, topic, watch, progress):
            return
        watch = progress
    finished = None
    if not pending["closed"]:
        finished = watch.copy()
        finished.pop("pending_reply")
        finished["sent_hashes"] = [*watch["sent_hashes"], hashlib.sha256(pending["answer"].encode()).hexdigest()]
        finished["answer_step"] = pending["step"]
    if _save_continuation(pane, session, topic, watch, finished):
        if pending.get("is_error"):
            tg_sessions.save_runtime_state(pane, "error", detail="delivery_error", error=pending["answer"][:200])
        else:
            _mark_post_delivery_state(pane, watch.get("conversation", ""))


def _is_telegram_user_input(content):
    request = content
    if content.startswith("<USER_REQUEST>\n"):
        request = content[len("<USER_REQUEST>\n"):].rsplit("\n</USER_REQUEST>", 1)[0]
    return bool(_TG_MARKER_RE.search(request))


def _active_transcript_path(conversation):
    paths = transcript_paths(conversation)
    for path in paths:
        if path.is_file():
            return path
    return paths[0] if paths else None


def _last_user_input_owner(path):
    owner = "unknown"
    try:
        with path.open("rb") as stream:
            for raw in stream:
                if not raw.endswith(b"\n"):
                    break
                try:
                    record = json.loads(raw)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(record, dict):
                    continue
                if (record.get("type") == "USER_INPUT"
                        and record.get("source") == "USER_EXPLICIT"
                        and record.get("status") == "DONE"
                        and isinstance(record.get("content"), str)):
                    owner = "telegram" if _is_telegram_user_input(record["content"]) else "terminal"
    except OSError:
        return "unknown"
    return owner


def _save_mirror(pane, session, topic, expected, replacement):
    applied = False

    def change(data):
        nonlocal applied
        mirrors = data.setdefault(_MIRROR_MAP, {})
        current = mirrors.get(pane)
        if not _owns(data, pane, session, topic):
            return
        if expected is not None and current != expected:
            return
        if replacement is None:
            mirrors.pop(pane, None)
        else:
            mirrors[pane] = replacement
        applied = True

    tg_sessions._with_lock(change)
    return applied


def _init_terminal_mirror(pane, session, topic, conversation):
    path = _active_transcript_path(conversation)
    if path is not None and path.is_file():
        inode, size = _path_position(path)
        mirror = {
            "session": session, "topic": topic, "conversation": conversation,
            "file": path.name, "inode": inode, "offset": size,
            "owner": _last_user_input_owner(path),
            "sent_hashes": [], "last_step": None,
        }
    else:
        mirror = {
            "session": session, "topic": topic, "conversation": conversation,
            "file": path.name if path is not None else "", "inode": 0, "offset": 0,
            "owner": "unknown", "sent_hashes": [], "last_step": None,
        }
    if _save_mirror(pane, session, topic, None, mirror):
        return mirror
    return None


def _scan_terminal_mirror(path, mirror):
    actual_inode, size = _path_position(path)
    same_file = (path.name == mirror.get("file") and actual_inode == mirror.get("inode"))
    start_offset = mirror.get("offset", 0) if same_file and mirror.get("offset", 0) <= size else 0
    if same_file and start_offset == size:
        return None
    owner = mirror.get("owner", "unknown") if same_file and start_offset > 0 else "unknown"
    safe_offset = start_offset
    safe_owner = owner
    reset_hashes = False
    candidate_answer = ""
    candidate_step = None
    candidate_end = None
    closed = False
    next_offset = start_offset
    try:
        with path.open("rb") as stream:
            if start_offset:
                stream.seek(start_offset)
            while True:
                line_start = stream.tell()
                raw = stream.readline()
                if not raw or not raw.endswith(b"\n"):
                    break
                line_end = stream.tell()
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
                    if not isinstance(content, str):
                        continue
                    if candidate_answer:
                        closed = True
                        next_offset = line_start
                        break
                    owner = "telegram" if _is_telegram_user_input(content) else "terminal"
                    safe_offset = line_end
                    safe_owner = owner
                    reset_hashes = True
                elif kind == "PLANNER_RESPONSE" and record.get("source") == "MODEL":
                    if owner == "terminal":
                        step = record.get("step_index")
                        status = record.get("status")
                        tool_calls = record.get("tool_calls")
                        only_question = (
                            isinstance(tool_calls, list) and bool(tool_calls)
                            and all(isinstance(tc, dict) and tc.get("name") == "ask_question" for tc in tool_calls)
                        )
                        if status == "DONE" and (not tool_calls or only_question) and isinstance(content, str) and content.strip():
                            candidate_answer = content.strip()
                            candidate_step = step if type(step) is int else None
                            candidate_end = line_end
                        else:
                            candidate_answer = ""
                            candidate_step = None
                            candidate_end = None
                    elif owner == "telegram":
                        safe_offset = line_end
                        safe_owner = "telegram"
    except OSError:
        return None
    return {
        "file": path.name, "inode": actual_inode,
        "safe_offset": safe_offset, "safe_owner": safe_owner, "reset_hashes": reset_hashes,
        "answer": candidate_answer, "step": candidate_step,
        "next_offset": next_offset if closed else (candidate_end if candidate_end is not None else safe_offset),
        "next_owner": owner, "closed": closed,
    }


def _pump_terminal_mirror(pane, session, topic, conversation, ready_for_reply, send):
    if not conversation:
        return
    data = tg_sessions._load()
    if not _owns(data, pane, session, topic):
        return
    mirror = data.get(_MIRROR_MAP, {}).get(pane)
    if (not mirror or mirror.get("session") != session
            or mirror.get("topic") != topic or mirror.get("conversation") != conversation):
        _init_terminal_mirror(pane, session, topic, conversation)
        return
    pending = mirror.get("pending_reply")
    if not pending:
        # Preserve strict chronological order if an earlier Telegram continuation is still flushing.
        if data.get(_CONTINUATIONS, {}).get(pane):
            return
        path = _active_transcript_path(conversation)
        if path is None or not path.is_file():
            return
        scan = _scan_terminal_mirror(path, mirror)
        if not scan:
            return
        if scan["answer"] and (ready_for_reply or scan["closed"]):
            digest = hashlib.sha256(scan["answer"].encode()).hexdigest()
            sent_hashes = [] if scan["reset_hashes"] else list(mirror.get("sent_hashes", []))
            last_step = None if scan["reset_hashes"] else mirror.get("last_step")
            already_sent = (
                digest in sent_hashes
                or (scan["step"] is not None and last_step is not None and scan["step"] <= last_step)
            )
            if already_sent:
                updated = dict(
                    mirror,
                    file=scan["file"], inode=scan["inode"],
                    offset=scan["next_offset"], owner=scan["next_owner"],
                    sent_hashes=sent_hashes, last_step=last_step,
                )
                _save_mirror(pane, session, topic, mirror, updated)
                return
            pending = {
                "answer": scan["answer"], "step": scan["step"], "chunks_sent": 0,
                "file": scan["file"], "inode": scan["inode"],
                "next_offset": scan["next_offset"], "next_owner": scan["next_owner"],
                "reset_hashes": scan["reset_hashes"], "closed": scan["closed"],
            }
            staged = dict(mirror, pending_reply=pending)
            if not _save_mirror(pane, session, topic, mirror, staged):
                return
            mirror = staged
        elif scan["safe_offset"] > mirror.get("offset", 0) or scan["inode"] != mirror.get("inode") or scan["file"] != mirror.get("file"):
            updated = dict(
                mirror,
                file=scan["file"], inode=scan["inode"],
                offset=scan["safe_offset"], owner=scan["safe_owner"],
            )
            if scan["reset_hashes"]:
                updated["sent_hashes"] = []
                updated["last_step"] = None
            _save_mirror(pane, session, topic, mirror, updated)
            return
        else:
            return
    for index, (chunk, mode, fallback) in enumerate(telegram_parts(pending["answer"])):
        if index < pending["chunks_sent"]:
            continue
        if not _reply(send, pane, topic, None, chunk, mode, fallback):
            return
        pending = dict(pending, chunks_sent=index + 1)
        progress = dict(mirror, pending_reply=pending)
        if not _save_mirror(pane, session, topic, mirror, progress):
            return
        mirror = progress
    sent_hashes = [] if pending.get("reset_hashes") else list(mirror.get("sent_hashes", []))
    sent_hashes = (sent_hashes + [hashlib.sha256(pending["answer"].encode()).hexdigest()])[-16:]
    finished = dict(
        mirror,
        file=pending["file"], inode=pending["inode"],
        offset=pending["next_offset"], owner=pending["next_owner"],
        sent_hashes=sent_hashes, last_step=pending.get("step"),
    )
    finished.pop("pending_reply", None)
    if _save_mirror(pane, session, topic, mirror, finished):
        _mark_post_delivery_state(pane, conversation)


def mark_turn_interrupted(pane):
    """Mark the active Antigravity turn as interrupted by the user so CANCELED is retired silently."""
    marked = False

    def change(data):
        nonlocal marked
        turn = data.get(_TURN_MAP, {}).get(pane)
        if isinstance(turn, dict) and not turn.get("pending_reply"):
            turn["interrupted_by_user"] = True
            marked = True

    tg_sessions._with_lock(change)
    return marked


def retire_interrupted_turn(pane):
    """Drop an interrupted active turn (and any stale queued siblings) once the CLI returns to idle."""
    retired = False

    def change(data):
        nonlocal retired
        turns = data.get(_TURN_MAP, {})
        turn = turns.get(pane)
        if isinstance(turn, dict) and turn.get("interrupted_by_user") and not turn.get("pending_reply"):
            turns.pop(pane, None)
            data.get(_FOLLOWING_MAP, {}).pop(pane, None)
            retired = True

    tg_sessions._with_lock(change)
    return retired


def poll_closed_pane(pane, session, topic, *, send):
    """Flush already bound answers from disk after this pane's CLI exits."""
    data = tg_sessions._load()
    if not _owns(data, pane, session, topic):
        return
    for watch in data.get(_CONTINUATIONS, {}).get(pane, []):
        _pump_continuation(pane, session, topic, watch["conversation"], True, watch, send, auto_retry_max=0)
    mirror = data.get(_MIRROR_MAP, {}).get(pane)
    if mirror and mirror.get("session") == session and mirror.get("topic") == topic:
        _pump_terminal_mirror(pane, session, topic, mirror.get("conversation", ""), True, send)
    turn = data.get(_TURN_MAP, {}).get(pane)
    if turn and turn["session"] == session and turn.get("pending_reply"):
        _send_final(pane, session, topic, turn, send)


def pump(
    pane, session, topic, status, *, submit, send, can_submit=lambda: True,
    read_terminal_error=None, auto_retry_max=AUTO_RETRY_MAX,
    auto_retry_delay=AUTO_RETRY_DELAY,
):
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
    # During plan review the CLI can wait indefinitely for the user's decision.
    # Deliver completed text here. The terminal composer is checked separately before any input.
    ready_for_reply = idle or (
        status.get("agent_state") == "reviewing" and status.get("tool_confirmation_pending") is False
    )
    if (turn and turn.get("session") == session and turn.get("auto_retry_pending")
            and (data.get("pane_to_pending", {}).get(pane) or turn.get("interrupted_by_user"))):
        _drop_pending_auto_retry(pane, session, topic, turn, restore_watch=False)
        data = tg_sessions._load()
        turn = data.get(_TURN_MAP, {}).get(pane)
    if (native_accepts_input(status) and data.get("pane_to_pending", {}).get(pane)
            and (not turn or not idle or turn.get("input_notice_sent") or turn.get("confirmed_idle_stale"))):
        _submit_next(pane, session, topic, conversation, not idle, can_submit, submit)
        if turn:
            data = tg_sessions._load()
            turn = data.get(_TURN_MAP, {}).get(pane)
    for watch in data.get(_CONTINUATIONS, {}).get(pane, []):
        fresh = tg_sessions._load()
        cont_hook_err = (
            _peek_hook_error(fresh, pane, conversation)
            if not fresh.get(_TURN_MAP, {}).get(pane) and watch.get("conversation") == conversation
            else None
        )
        _pump_continuation(
            pane, session, topic, conversation, ready_for_reply, watch, send,
            read_terminal_error=read_terminal_error,
            auto_retry_max=auto_retry_max, auto_retry_delay=auto_retry_delay,
            hook_err=cont_hook_err,
        )
    if not turn:
        fresh = tg_sessions._load()
        candidate = fresh.get(_TURN_MAP, {}).get(pane)
        if isinstance(candidate, dict) and candidate.get("auto_retry_pending"):
            data = fresh
            turn = candidate
    _pump_terminal_mirror(pane, session, topic, conversation, ready_for_reply, send)
    if not turn:
        return
    if turn["session"] != session:
        return

    if turn.get("auto_retry_pending"):
        _handle_pending_auto_retry(
            pane, session, topic, conversation, status, data, turn,
            submit=submit, send=send, can_submit=can_submit,
            auto_retry_max=auto_retry_max,
        )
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
    if turn.get("interrupted_by_user"):
        _clear_hook_error(pane)
        if (ready_for_reply or result.closed) and result.answer:
            pending_reply = {
                "answer": result.answer, "group": list(result.group), "closed": result.closed,
                "input_hash": result.input_hash, "input_start": result.input_start,
                "answer_step": result.answer_step,
                "input_step": result.input_step,
                "input_offset": list(result.input_offset) if result.input_offset else None,
            }
            if _update(pane, session, topic, turn, pending_reply=pending_reply, reply_topic=topic):
                _send_final(pane, session, topic, turn, send)
            return
        if terminal or result.terminal_status == "CANCELED":
            _update(pane, session, topic, turn, observation=result)
            return
        return
    hook_err = _peek_hook_error(
        data, pane, expected or conversation,
        min_ts=float(turn.get("started_at") or 0.0),
    )
    hook_transient = False
    if not error and terminal and result.terminal_status == "CANCELED":
        error = "⚠️ Antigravity отменил этот запрос."
    elif not error and terminal and result.terminal_status in ("FAILED", "ERROR"):
        tui_err = read_terminal_error(message_id) if read_terminal_error is not None else ""
        if tui_err and tui_err in (turn.get("seen_tui_errors") or ()):
            tui_err = ""
        error = _format_agy_error(result, tui_err, hook_err["error"] if hook_err else "")
        hook_transient = bool(hook_err and hook_err.get("transient"))
    elif not error and result.closed and not result.answer:
        error = "⚠️ Antigravity перешёл к следующему запросу без отдельного ответа на это сообщение."
    elif not error and status.get("agent_state") == "authenticating":
        error = "🔴 Antigravity требует вход в Google. Авторизуйся в терминале Mac и повтори запрос."
    elif (not error and (idle or status.get("agent_state") == "error")
          and not result.answer and hook_err and hook_err.get("transient")):
        tui_err = read_terminal_error(message_id) if read_terminal_error is not None else ""
        if tui_err and tui_err in (turn.get("seen_tui_errors") or ()):
            tui_err = ""
        error = tui_err or f"⚠️ Antigravity завершил этот запрос с ошибкой: {hook_err['error']}"
        hook_transient = True
    elif (not error and (idle or status.get("agent_state") == "error")
          and not (result.group or turn.get("input_confirmed"))):
        retry_sent_at = turn.get("auto_retry_sent_at")
        in_retry_settle = (
            isinstance(retry_sent_at, (int, float))
            and time.time() - retry_sent_at < AUTO_RETRY_SETTLE_DELAY
        )
        terminal_error = (
            "" if in_retry_settle
            else (read_terminal_error(message_id) if read_terminal_error is not None else "")
        )
        if terminal_error and terminal_error in (turn.get("seen_tui_errors") or ()):
            terminal_error = ""
        if terminal_error:
            error = terminal_error
        elif status.get("agent_state") == "error":
            error = "⚠️ Antigravity сообщил об ошибке. Проверь запрос в терминале."
    if (ready_for_reply or result.closed) and result.answer and not error:
        if hook_err is not None:
            _clear_hook_error(pane)
        # Keep the exact answer and its native group until Telegram acknowledges
        # every chunk, even if the CLI has since switched to a different chat.
        pending_reply = {
            "answer": result.answer, "group": list(result.group), "closed": result.closed,
            "input_hash": result.input_hash, "input_start": result.input_start,
            "answer_step": result.answer_step,
            "input_step": result.input_step,
            "input_offset": list(result.input_offset) if result.input_offset else None,
        }
        if _update(pane, session, topic, turn, pending_reply=pending_reply, reply_topic=topic):
            _send_final(pane, session, topic, turn, send)
        return
    if not error:
        if result.group or turn.get("input_confirmed"):
            updates = {}
            if not turn.get("input_confirmed"):
                updates.update(input_confirmed=True, unconfirmed_idle_since=None, input_notice_sent=False)
            db_path = BRAIN_DIR.parent / "conversation_summaries.db"
            quiet_idle = (
                (idle or status.get("agent_state") == "error")
                and not status.get("task_count")
                and not status.get("running_subagents")
                and not tg_agy_status.has_active_subagents_in_db(expected or conversation, db_path=db_path)
            )
            if not quiet_idle:
                if turn.get("confirmed_idle_since") is not None or turn.get("confirmed_idle_stale"):
                    updates.update(confirmed_idle_since=None, confirmed_idle_stale=False)
                if updates:
                    _update(pane, session, topic, turn, **updates)
                return
            since = turn.get("confirmed_idle_since")
            if since is None:
                updates["confirmed_idle_since"] = time.time()
                _update(pane, session, topic, turn, **updates)
                return
            if updates:
                _update(pane, session, topic, turn, **updates)
            if time.time() - since >= CONFIRMED_IDLE_ERROR_DELAY:
                tui_err = read_terminal_error(message_id) if read_terminal_error is not None else ""
                if tui_err:
                    error = tui_err
                elif not turn.get("confirmed_idle_stale"):
                    _update(pane, session, topic, turn, confirmed_idle_stale=True)
                    return
                else:
                    return
            else:
                return
        else:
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
    if error:
        if hook_err is not None:
            _clear_hook_error(pane)
        can_auto_retry = (
            auto_retry_max > 0
            and (is_transient_network_error(error) or hook_transient)
            and not turn.get("submit_failed")
            and not (expected and conversation and expected != conversation)
            and not turn.get("interrupted_by_user")
            and not following
            and not data.get("pane_to_pending", {}).get(pane)
            and int(turn.get("auto_retry_count") or 0) < auto_retry_max
        )
        if can_auto_retry and _schedule_turn_auto_retry(
            pane, session, topic, turn, result, error,
            auto_retry_max=auto_retry_max, auto_retry_delay=auto_retry_delay,
        ):
            return
        if _reply(send, pane, topic, message_id, error):
            if _update(pane, session, topic, turn, observation=result):
                tg_sessions.save_runtime_state(pane, "error", detail="delivery_error", error=error[:200])
