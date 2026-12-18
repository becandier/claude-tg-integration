#!/usr/bin/env python3
"""Native Claude Code lifecycle hooks & statusLine handler for tg-integration."""

from __future__ import annotations

from datetime import datetime
import html
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from tg_config import load_config
import tg_http
import tg_ipc
import tg_sessions
import tg_topic_title

_SECRET_PATTERNS = (
    (re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*(?:TOKEN|KEY|SECRET|PASSWORD|PASS|AUTH|COOKIE)[A-Za-z0-9_]*)=\S+", re.I), r"\1=***"),
    (re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.I), r"\1***"),
    (re.compile(r"\b(sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|AIza[0-9A-Za-z_-]{20,})\b"), "***"),
    (re.compile(r"(bot\d{6,}:)[A-Za-z0-9_-]{20,}"), r"\1***"),
    (re.compile(r"(https?://[^/\s:@]+:)[^@\s/]+(@)"), r"\1***\2"),
    (re.compile(r"(--(?:token|api-key|password|secret)\s+)\S+", re.I), r"\1***"),
)

_STOP_FAILURE_LABELS = {
    "rate_limit": "Исчерпан лимит запросов Claude (Rate Limit)",
    "billing_error": "Ошибка оплаты / лимит бюджета аккаунта",
    "server_error": "Серверы Anthropic перегружены (529 / 5xx)",
    "authentication_failed": "Сессия авторизации истекла — выполни /login в терминале",
    "oauth_org_not_allowed": "Организация не разрешена для OAuth",
    "account_on_hold": "Аккаунт временно ограничен",
    "max_output_tokens": "Превышен лимит выходных токенов ответа",
    "model_not_found": "Выбранная модель недоступна",
    "invalid_request": "Некорректный запрос к API",
    "cloud_credential_error": "Ошибка облачных учётных данных",
}


def sanitize_preview(text: str, max_len: int = 360) -> str:
    clean = (text or "").strip()
    for rx, repl in _SECRET_PATTERNS:
        clean = rx.sub(repl, clean)
    if len(clean) > max_len:
        clean = clean[:max_len - 1] + "…"
    return clean


def _format_epoch(ts) -> str:
    try:
        val = float(ts)
        if val <= 0:
            return ""
        dt = datetime.fromtimestamp(val).astimezone()
        now = datetime.now().astimezone()
        if dt.date() == now.date():
            return dt.strftime("сегодня в %H:%M")
        return dt.strftime("%d.%m в %H:%M")
    except (TypeError, ValueError, OSError):
        return ""


def _tg_send(text: str, *, topic_id=None, reply_to=None, parse_mode=None, reply_markup=None, silent=False) -> dict:
    cfg = load_config(optional=True)
    bot_token = cfg.get("TG_BOT_TOKEN", "")
    chat_id = cfg.get("TG_CHAT_ID", "")
    if not bot_token or not chat_id:
        return {"ok": False}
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
    if reply_markup:
        params["reply_markup"] = reply_markup if isinstance(reply_markup, str) else json.dumps(reply_markup, ensure_ascii=False)
    path = f"/bot{bot_token}/sendMessage"
    body = urllib.parse.urlencode(params).encode("utf-8")
    try:
        status, raw = tg_http.DEFAULT_CLIENT.post(path, body, timeout=8.0)
        resp = json.loads(raw.decode("utf-8", "replace"))
        if status == 400 and reply_markup and "style" in str(resp.get("description", "")).lower():
            stripped, changed = tg_http.strip_button_styles(reply_markup)
            if changed and stripped:
                params["reply_markup"] = stripped
                _, raw = tg_http.DEFAULT_CLIENT.post(path, urllib.parse.urlencode(params).encode("utf-8"), timeout=8.0)
                resp = json.loads(raw.decode("utf-8", "replace"))
        return resp if isinstance(resp, dict) else {"ok": False}
    except Exception:
        return {"ok": False}


def _handle_statusline(payload: dict) -> int:
    pane_id = os.environ.get("TMUX_PANE", "")
    model_obj = payload.get("model") if isinstance(payload.get("model"), dict) else {}
    display_name = str(model_obj.get("display_name") or model_obj.get("id") or "").strip()
    model_id = str(model_obj.get("id") or "").strip()
    effort_obj = payload.get("effort") if isinstance(payload.get("effort"), dict) else {}
    effort = str(effort_obj.get("level") or payload.get("effort") or "").strip().lower()
    ctx = payload.get("context_window") if isinstance(payload.get("context_window"), dict) else {}
    used_pct = ctx.get("used_percentage")
    limits_raw = payload.get("rate_limits") if isinstance(payload.get("rate_limits"), dict) else {}
    cost_raw = payload.get("cost") if isinstance(payload.get("cost"), dict) else {}

    # Render a clean 1-line terminal status bar for iTerm2
    bar_parts = []
    if display_name:
        bar_parts.append(display_name)
    if effort:
        bar_parts.append(effort)
    if isinstance(used_pct, (int, float)):
        bar_parts.append(f"ctx {used_pct:.0f}%")
    five_h = limits_raw.get("five_hour") if isinstance(limits_raw.get("five_hour"), dict) else {}
    if isinstance(five_h.get("used_percentage"), (int, float)):
        bar_parts.append(f"5h {five_h['used_percentage']:.0f}%")
    if bar_parts:
        sys.stdout.write(" · ".join(bar_parts))
        sys.stdout.flush()

    if not pane_id:
        return 0
    data = tg_sessions._load()
    if pane_id not in data.get("pane_to_topic", {}) or data.get("pane_to_agent", {}).get(pane_id) != "claude":
        return 0

    record = {
        "session_id": str(payload.get("session_id") or ""),
        "model_id": model_id,
        "display_name": display_name,
        "effort": effort,
        "context_window": {
            "size": int(ctx.get("context_window_size") or 0),
            "used_percentage": float(used_pct) if isinstance(used_pct, (int, float)) else None,
            "total_input_tokens": int(ctx.get("total_input_tokens") or 0),
            "current_usage": ctx.get("current_usage") if isinstance(ctx.get("current_usage"), dict) else None,
        },
        "rate_limits": limits_raw,
        "cost_usd": cost_raw.get("total_cost_usd"),
        "updated_at": time.time(),
    }
    prev = data.get("pane_to_claude_status", {}).get(pane_id) or {}
    tg_sessions.save_claude_status(pane_id, record)

    model_changed = False
    if display_name and data.get("pane_to_model", {}).get(pane_id) != display_name:
        tg_sessions.save_model(pane_id, display_name)
        model_changed = True
    if effort and data.get("pane_to_effort", {}).get(pane_id) != effort:
        tg_sessions.save_effort(pane_id, effort)
        model_changed = True
    if model_changed or prev.get("session_id") != record["session_id"]:
        tg_ipc.notify_watcher("claude_status", pane_id=pane_id)

    # Proactive 92% rate-limit heads-up (once per reset window)
    topic_id = data.get("pane_to_topic", {}).get(pane_id)
    if topic_id:
        warned = set(prev.get("warned_windows") or [])
        new_warnings = []
        for win_key, label in (("five_hour", "5 часов"), ("seven_day", "Неделя")):
            win = limits_raw.get(win_key)
            if not isinstance(win, dict):
                continue
            pct = win.get("used_percentage")
            resets_at = win.get("resets_at")
            dedupe_id = f"{win_key}:{resets_at}"
            if isinstance(pct, (int, float)) and pct >= 92 and dedupe_id not in warned:
                warned.add(dedupe_id)
                reset_str = _format_epoch(resets_at)
                new_warnings.append(f"• {label}: израсходовано {pct:.0f}%" + (f" (сброс {reset_str})" if reset_str else ""))
        if new_warnings:
            record["warned_windows"] = list(warned)
            tg_sessions.save_claude_status(pane_id, record)
            _tg_send("⚠️ Почти исчерпан лимит Claude Code:\n" + "\n".join(new_warnings), topic_id=topic_id)
    return 0


def _permission_card_from_hook(pane_id: str, payload: dict) -> tuple[str, dict]:
    tool = str(payload.get("tool_name") or "Tool")
    inp = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    token = secrets.token_hex(6)

    # Interactive AskUserQuestion -> render real clickable choice buttons!
    if tool == "AskUserQuestion" and isinstance(inp.get("questions"), list) and inp["questions"]:
        q_item = inp["questions"][0] if isinstance(inp["questions"][0], dict) else {}
        question_text = str(q_item.get("question") or "Claude задаёт уточняющий вопрос:")
        options = [o for o in (q_item.get("options") or []) if isinstance(o, dict) and o.get("label")]
        lines = [f"🟠 <b>Claude ждёт ответа на вопрос:</b>\n{html.escape(question_text)}"]
        kb_rows = []
        for idx, opt in enumerate(options[:5], start=1):
            lbl = str(opt["label"])
            desc = str(opt.get("description") or "")
            lines.append(f"\n<b>{idx}. {html.escape(lbl)}</b>" + (f" — {html.escape(desc[:140])}" if desc else ""))
            kb_rows.append([{"text": f"{idx}. {lbl}"[:56], "callback_data": f"claudeq:{pane_id}:{idx}:{token}"}])
        kb_rows.append([{"text": "❌ Отмена (Esc)", "callback_data": f"reject:{pane_id}", "style": "danger"}])
        tg_sessions.save_claude_permission(pane_id, {"token": token, "kind": "question", "count": len(options), "ts": time.time()})
        return "\n".join(lines), {"inline_keyboard": kb_rows}

    # ExitPlanMode -> plan approval
    if tool == "ExitPlanMode":
        plan = sanitize_preview(str(inp.get("plan") or ""), 700)
        body = "🟠 <b>Claude подготовил план и ждёт подтверждения</b>"
        if plan:
            body += f"\n\n<pre>{html.escape(plan)}</pre>"
        kb = {"inline_keyboard": [[
            {"text": "✅ Утвердить план", "callback_data": f"approve:{pane_id}", "style": "success"},
            {"text": "❌ Отклонить", "callback_data": f"reject:{pane_id}", "style": "danger"},
        ]]}
        tg_sessions.save_claude_permission(pane_id, {"token": token, "kind": "plan", "ts": time.time()})
        return body, kb

    # Standard tool approval (Bash, Edit, Write, MCP)
    detail = ""
    if tool == "Bash":
        cmd = sanitize_preview(str(inp.get("command") or ""), 320)
        desc = sanitize_preview(str(inp.get("description") or ""), 120)
        detail = (f"<i>{html.escape(desc)}</i>\n" if desc else "") + (f"<code>{html.escape(cmd)}</code>" if cmd else "")
    elif tool in ("Edit", "Write", "MultiEdit", "Read"):
        fp = sanitize_preview(str(inp.get("file_path") or inp.get("path") or ""), 200)
        detail = f"Файл: <code>{html.escape(fp)}</code>" if fp else ""
    else:
        preview = sanitize_preview(json.dumps(inp, ensure_ascii=False), 240) if inp else ""
        detail = f"<code>{html.escape(preview)}</code>" if preview else ""

    text = f"🔐 <b>Claude запрашивает разрешение ({html.escape(tool)})</b>"
    if detail:
        text += f"\n{detail}"
    kb = {"inline_keyboard": [
        [
            {"text": "✅ Принять", "callback_data": f"approve:{pane_id}", "style": "success"},
            {"text": "❌ Отклонить", "callback_data": f"reject:{pane_id}", "style": "danger"},
        ],
        [
            {"text": "🔓 Разрешить в этой сессии", "callback_data": f"approve_session:{pane_id}"},
        ],
    ]}
    tg_sessions.save_claude_permission(pane_id, {"token": token, "kind": "tool", "tool": tool, "ts": time.time()})
    return text, kb


def _handle_hook(payload: dict) -> int:
    if os.environ.get("CLAUDE_NO_TG"):
        return 0
    event = str(payload.get("hook_event_name") or "")
    pane_id = os.environ.get("TMUX_PANE", "")
    in_tmux = bool(os.environ.get("TMUX")) and bool(pane_id)

    if not in_tmux:
        if event == "Notification":
            project = os.path.basename(os.getcwd()) or "project"
            _tg_send(f"({project}) ⏳ Claude Code ждёт ввода", silent=True)
        return 0

    data = tg_sessions._load()
    topic_id = data.get("pane_to_topic", {}).get(pane_id)
    if not topic_id:
        return 0
    reply_to = data.get("pane_to_reply", {}).get(pane_id)

    if event == "UserPromptSubmit":
        prompt = str(payload.get("prompt") or "")
        tg_sessions.save_claude_permission(pane_id, None)
        tg_sessions.save_runtime_state(pane_id, "working")
        if not data.get("pane_to_title", {}).get(pane_id) and not data.get("pane_to_draft_title", {}).get(pane_id):
            draft = tg_topic_title.draft_title_from_prompt(prompt)
            if draft:
                tg_sessions.save_draft_title(pane_id, draft)
        sid = payload.get("session_id")
        if sid and data.get("pane_to_session_id", {}).get(pane_id) != sid:
            tg_sessions.save_session_id(pane_id, str(sid))
        tg_ipc.notify_watcher("prompt_submit", pane_id=pane_id)
        return 0

    if event == "StopFailure":
        err_code = str(payload.get("error") or "unknown")
        details = sanitize_preview(str(payload.get("error_details") or payload.get("last_assistant_message") or ""), 300)
        label = _STOP_FAILURE_LABELS.get(err_code, f"Ошибка выполнения ({err_code})")
        reset_hint = ""
        if err_code == "rate_limit":
            c_status = (data.get("pane_to_claude_status", {}).get(pane_id) or {}).get("rate_limits") or {}
            for key in ("five_hour", "seven_day"):
                win = c_status.get(key)
                if isinstance(win, dict) and win.get("resets_at"):
                    r_str = _format_epoch(win["resets_at"])
                    if r_str:
                        reset_hint = f"\n⏱ Ожидаемый сброс лимита: <b>{html.escape(r_str)}</b>"
                        break
        msg = f"🔴 <b>{html.escape(label)}</b>"
        if details and details.lower() not in label.lower():
            msg += f"\n<code>{html.escape(details)}</code>"
        msg += reset_hint
        tg_sessions.save_runtime_state(pane_id, "error", detail=err_code, error=details)
        resp = _tg_send(msg, topic_id=topic_id, reply_to=reply_to, parse_mode="HTML")
        if mid := (resp.get("result") or {}).get("message_id"):
            tg_sessions.save_route(mid, pane_id)
        tg_ipc.notify_watcher("stop_failure", pane_id=pane_id, error=err_code)
        return 0

    if event == "PermissionRequest":
        text, kb = _permission_card_from_hook(pane_id, payload)
        tg_sessions.save_runtime_state(pane_id, "waiting", detail=str(payload.get("tool_name") or "permission"))
        resp = _tg_send(text, topic_id=topic_id, reply_to=reply_to, parse_mode="HTML", reply_markup=kb)
        if mid := (resp.get("result") or {}).get("message_id"):
            tg_sessions.save_route(mid, pane_id)
        tg_ipc.notify_watcher("permission_request", pane_id=pane_id)
        return 0

    if event == "PreCompact":
        tg_sessions.save_runtime_state(pane_id, "working", detail="compacting")
        _tg_send("🧹 Сжимаю контекст диалога…", topic_id=topic_id, silent=True)
        tg_ipc.notify_watcher("compact", pane_id=pane_id, phase="pre")
        return 0

    if event == "PostCompact":
        tg_sessions.save_runtime_state(pane_id, "working")
        tg_ipc.notify_watcher("compact", pane_id=pane_id, phase="post")
        return 0

    if event == "Notification":
        ntype = str(payload.get("notification_type") or "")
        nmsg = sanitize_preview(str(payload.get("message") or ""), 280)

        if ntype == "quota_auto_resume_fired":
            tg_sessions.save_runtime_state(pane_id, "working")
            _tg_send("♻️ Лимит Claude обновился — продолжаю задачу автоматически.", topic_id=topic_id)
            tg_ipc.notify_watcher("quota_resumed", pane_id=pane_id)
            return 0
        if ntype in ("quota_auto_resume_stale", "quota_auto_resume_disabled"):
            tg_sessions.save_runtime_state(pane_id, "error", detail="rate_limit")
            _tg_send("🔴 Пауза по лимиту Claude Code: автопродолжение недоступно, напиши сообщение после сброса квоты.", topic_id=topic_id)
            tg_ipc.notify_watcher("quota_paused", pane_id=pane_id)
            return 0
        if ntype == "auth_storage_failure":
            tg_sessions.save_runtime_state(pane_id, "error", detail="auth")
            _tg_send("🔴 Ошибка авторизации Claude Code — выполни /login в терминале.", topic_id=topic_id)
            tg_ipc.notify_watcher("auth_error", pane_id=pane_id)
            return 0
        if ntype in ("elicitation_dialog", "elicitation_url_dialog"):
            tg_sessions.save_runtime_state(pane_id, "waiting", detail="elicitation")
            _tg_send(f"🟠 Инструмент ждёт ввода в терминале:\n{nmsg}" if nmsg else "🟠 Инструмент ждёт ввода в терминале.", topic_id=topic_id)
            tg_ipc.notify_watcher("elicitation", pane_id=pane_id)
            return 0

        # If PermissionRequest already sent a rich card recently, don't send a duplicate generic notice
        existing_perm = data.get("pane_to_claude_permission", {}).get(pane_id)
        if existing_perm and time.time() - float(existing_perm.get("ts") or 0) < 45:
            return 0

        # If Stop hook just delivered the turn answer in the last 5 seconds, skip redundant idle notice
        last_stop = float(data.get("pane_to_last_stop_at", {}).get(pane_id) or 0)
        if ntype == "idle_prompt" or (time.time() - last_stop < 5.0 and ntype != "permission_prompt"):
            return 0

        # Fallback screen check if Notification fired without PermissionRequest (e.g. legacy session without --settings)
        pane_out = subprocess.run(
            ["tmux", "capture-pane", "-t", pane_id, "-p", "-S", "-18"],
            capture_output=True, text=True,
        ).stdout
        is_perm = "Esc to cancel" in pane_out and any(
            k in pane_out for k in ("Enter to confirm", "Enter to proceed", "Do you want to", "1. Yes")
        )
        if is_perm or ntype == "permission_prompt":
            snippet = sanitize_preview("\n".join(line for line in pane_out.splitlines()[-10:] if line.strip()), 280)
            tg_sessions.save_runtime_state(pane_id, "waiting", detail="permission")
            kb = {"inline_keyboard": [[
                {"text": "✅ Принять", "callback_data": f"approve:{pane_id}", "style": "success"},
                {"text": "❌ Отклонить", "callback_data": f"reject:{pane_id}", "style": "danger"},
            ]]}
            body = "🔐 <b>Требуется разрешение Claude Code</b>" + (f"\n<code>{html.escape(snippet)}</code>" if snippet else "")
            resp = _tg_send(body, topic_id=topic_id, reply_to=reply_to, parse_mode="HTML", reply_markup=kb)
            if mid := (resp.get("result") or {}).get("message_id"):
                tg_sessions.save_route(mid, pane_id)
            tg_ipc.notify_watcher("permission_prompt", pane_id=pane_id)
    return 0


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "hook"
    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0
    try:
        if mode == "statusline":
            return _handle_statusline(payload)
        return _handle_hook(payload)
    except Exception:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
