#!/usr/bin/env python3
"""Native Antigravity (`agy`) lifecycle hook for instant Stop / Error / Quota / Question push."""

from __future__ import annotations

from datetime import datetime
import html
import json
import os
import re
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from tg_claude_hook import sanitize_preview
from tg_config import load_config
import tg_agy_delivery
import tg_agy_status
import tg_http
import tg_ipc
import tg_sessions

_QUOTA_RE = re.compile(r"RESOURCE_EXHAUSTED|quota|\b429\b|exhausted your capacity|rate.?limit", re.I)


def _send(topic_id: int, text: str, *, reply_to=None) -> None:
    cfg = load_config(optional=True)
    token = cfg.get("TG_BOT_TOKEN", "")
    chat_id = cfg.get("TG_CHAT_ID", "")
    if not token or not chat_id:
        return
    params = {
        "chat_id": str(chat_id),
        "message_thread_id": str(topic_id),
        "text": text,
        "parse_mode": "HTML",
    }
    if reply_to:
        params["reply_to_message_id"] = str(reply_to)
        params["allow_sending_without_reply"] = "true"
    try:
        tg_http.DEFAULT_CLIENT.post(
            f"/bot{token}/sendMessage",
            urllib.parse.urlencode(params).encode("utf-8"),
            timeout=6.0,
        )
    except Exception:
        pass


def _quota_reset_hint(status: dict) -> str:
    quota = status.get("quota")
    if not isinstance(quota, dict):
        return ""
    for key in ("gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly"):
        bucket = quota.get(key)
        if not isinstance(bucket, dict):
            continue
        rem = bucket.get("remaining_fraction")
        reset_iso = bucket.get("reset_time")
        if isinstance(rem, (int, float)) and rem <= 0.01 and isinstance(reset_iso, str) and reset_iso:
            try:
                norm = re.sub(r"\.(\d+)(?=Z|[+-]\d{2}:\d{2}$)", lambda m: "." + m[1][:6].ljust(6, "0"), reset_iso)
                dt = datetime.fromisoformat(norm.replace("Z", "+00:00")).astimezone()
                return f"\n⏱ Сброс квоты ({key}): <b>{dt.strftime('%d.%m в %H:%M')}</b>"
            except ValueError:
                continue
    return ""


def main() -> int:
    pane_id = os.environ.get("TMUX_PANE", "")
    if not pane_id:
        sys.stdout.write("{}\n")
        return 0
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        sys.stdout.write("{}\n")
        return 0
    if not isinstance(payload, dict):
        sys.stdout.write("{}\n")
        return 0

    data = tg_sessions._load()
    topic_id = data.get("pane_to_topic", {}).get(pane_id)
    if not topic_id or data.get("pane_to_agent", {}).get(pane_id) != "antigravity":
        sys.stdout.write("{}\n")
        return 0

    event = str(payload.get("hookEventName") or "")
    reply_to = data.get("pane_to_reply", {}).get(pane_id)

    if event == "PreToolUse":
        tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        if tool_call.get("name") == "ask_question":
            args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
            questions = args.get("questions") if isinstance(args.get("questions"), list) else []
            lines = ["🟠 <b>Gemini ждёт ответа на вопрос:</b>"]
            for q in questions[:3]:
                if not isinstance(q, dict):
                    continue
                q_text = str(q.get("question") or "").strip()
                if q_text:
                    lines.append(f"\n<b>{html.escape(q_text)}</b>")
                for idx, opt in enumerate(q.get("options") or [], start=1):
                    lines.append(f"  {idx}. {html.escape(str(opt))}")
            lines.append("\n<i>Ответь текстом или номером варианта в этот топик (или в терминале).</i>")
            tg_sessions.save_runtime_state(pane_id, "waiting", detail="ask_question")
            _send(int(topic_id), "\n".join(lines), reply_to=reply_to)
            tg_ipc.notify_watcher("agy_question", pane_id=pane_id)
        sys.stdout.write("{}\n")
        return 0

    if event == "Stop":
        reason = str(payload.get("terminationReason") or "")
        err_raw = str(payload.get("error") or "").strip()
        fully_idle = payload.get("fullyIdle") is True

        # Foreground turn stopped: heal pane_to_agy_status immediately so tg_agy_delivery never stalls
        # if a concurrent statusLine subprocess finished slightly out of order.
        def _heal_agy_status(d):
            st = d.get("pane_to_agy_status", {}).get(pane_id)
            if isinstance(st, dict) and st.get("agent_state") in ("working", "tool_use", "error"):
                st["agent_state"] = "idle"
                st["tool_confirmation_pending"] = False
                if fully_idle:
                    st["task_count"] = 0
                    st.pop("running_subagents", None)
                d.setdefault("pane_to_agy_status_ts", {})[pane_id] = __import__("time").time()

        tg_sessions._with_lock(_heal_agy_status)

        if reason in ("ERROR", "MAX_TOKEN_BUDGET_EXCEEDED", "MAX_INVOCATIONS"):
            clean_err = sanitize_preview(err_raw, 340)
            conv_id = str(payload.get("conversationId") or data.get("pane_to_session_id", {}).get(pane_id) or "")
            agy_status = data.get("pane_to_agy_status", {}).get(pane_id) or {}
            turn = data.get("pane_to_agy_turn", {}).get(pane_id)
            turn_managed = (
                isinstance(turn, dict)
                and not turn.get("pending_reply")
                and (not conv_id or not turn.get("conversation") or turn.get("conversation") == conv_id)
            )
            cont_managed = any(
                isinstance(w, dict)
                and not w.get("pending_reply")
                and (not conv_id or not w.get("conversation") or w.get("conversation") == conv_id)
                for w in data.get("pane_to_agy_continuations", {}).get(pane_id, [])
            )
            managed_by_bridge = turn_managed or cont_managed
            transient_retryable = (
                reason == "ERROR"
                and managed_by_bridge
                and tg_agy_delivery.is_transient_network_error(err_raw)
            )
            if transient_retryable:
                tg_agy_delivery.record_hook_error(
                    pane_id, clean_err or err_raw[:340], reason=reason,
                    conversation=conv_id, suppressed=True, transient=True,
                )
                tg_sessions.save_runtime_state(pane_id, "working", detail="auto_retry:pending", error=clean_err)
                tg_ipc.notify_watcher("agy_stop", pane_id=pane_id, reason=reason, fully_idle=fully_idle)
                sys.stdout.write("{}\n")
                return 0
            if _QUOTA_RE.search(err_raw) or reason == "MAX_TOKEN_BUDGET_EXCEEDED":
                title = "🔴 <b>Исчерпан лимит квоты Antigravity</b>"
                hint = _quota_reset_hint(agy_status)
            elif reason == "MAX_INVOCATIONS":
                title = "🔴 <b>Достигнут лимит шагов агента за ход</b>"
                hint = ""
            else:
                title = "🔴 <b>Ошибка выполнения в Antigravity</b>"
                hint = ""
            body = title + (f"\n<code>{html.escape(clean_err)}</code>" if clean_err else "") + hint
            if managed_by_bridge and clean_err:
                tg_agy_delivery.record_hook_error(
                    pane_id, clean_err, reason=reason,
                    conversation=conv_id, suppressed=False, transient=False,
                )
            tg_sessions.save_runtime_state(pane_id, "error", detail=reason, error=clean_err)
            # Only send direct error alert if tg_agy_delivery doesn't already own an active turn that will report it,
            # OR attach rich detail so the user never gets a vague generic message.
            if clean_err or hint:
                _send(int(topic_id), body, reply_to=reply_to)
            tg_ipc.notify_watcher("agy_stop", pane_id=pane_id, reason=reason, fully_idle=fully_idle)
        else:
            conv_id = str(payload.get("conversationId") or data.get("pane_to_session_id", {}).get(pane_id) or "")
            agy_status = data.get("pane_to_agy_status", {}).get(pane_id) or {}
            still_busy = (not fully_idle) or tg_agy_status.agy_has_active_work(agy_status, conv_id)
            if still_busy:
                tg_sessions.save_runtime_state(pane_id, "working", detail="subagents")
            elif reason == "NO_TOOL_CALL":
                tg_sessions.save_runtime_state(pane_id, "completed")
            tg_ipc.notify_watcher("agy_stop", pane_id=pane_id, reason=reason, fully_idle=fully_idle)

    sys.stdout.write("{}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
