#!/usr/bin/env python3
"""1-Tap Launchpad (/new), Prompt-First dispatcher, Project Hub, and Workspace Header Cards."""

from __future__ import annotations

import hashlib
import html
import os
import subprocess
import time
from typing import Any

import tg_prefs
import tg_resume
import tg_topic_title

AGENT_UI = {
    "claude": ("🟠", "Claude"),
    "codex": ("🤖", "Codex"),
    "antigravity": ("✦", "Gemini"),
}

_proj_tokens: dict[str, str] = {}
_branch_cache: dict[str, tuple[float, str]] = {}


def register_proj_token(rel_path: str) -> str:
    tok = hashlib.sha256(rel_path.encode("utf-8")).hexdigest()[:12]
    _proj_tokens[tok] = rel_path
    return tok


def resolve_proj_token(tok: str) -> str | None:
    if tok in ("__home__", "__projects__"):
        return tok
    if tok in _proj_tokens:
        return _proj_tokens[tok]
    # Rehydrate from MRU if watcher restarted
    for rel in tg_prefs.get_recent_projects(limit=32):
        if register_proj_token(rel) == tok:
            return rel
    return None


def topic_deep_link(chat_id: int | str, topic_id: int | str) -> str:
    raw = str(chat_id).strip()
    internal = raw[4:] if raw.startswith("-100") else raw.lstrip("-")
    return f"https://t.me/c/{internal}/{int(topic_id)}"


def format_age(ts: float | None, now: float | None = None) -> str:
    if not ts:
        return ""
    now = time.time() if now is None else now
    delta = max(0, int(now - float(ts)))
    if delta < 60:
        return "сейчас"
    if delta < 3600:
        return f"{delta // 60}м"
    if delta < 86400:
        return f"{delta // 3600}ч"
    return f"{delta // 86400}д"


def git_branch(project_dir: str) -> str:
    if not project_dir or not os.path.isdir(project_dir):
        return ""
    now = time.monotonic()
    cached = _branch_cache.get(project_dir)
    if cached and cached[0] > now:
        return cached[1]
    branch = ""
    try:
        res = subprocess.run(
            ["git", "-C", project_dir, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=0.6,
        )
        if res.returncode == 0:
            val = res.stdout.strip()
            if val and val != "HEAD":
                branch = val[:40]
    except Exception:
        pass
    _branch_cache[project_dir] = (now + 20.0, branch)
    return branch


def collect_open_topics(
    *,
    chat_id: int | str,
    sessions_data: dict[str, Any],
    resume_records: dict[str, Any] | None = None,
    live_panes: set[str] | dict[str, str] | None = None,
    now: float | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Group all open (non-archived) topics by `os.path.realpath(project_dir)`."""
    now = time.time() if now is None else now
    resume_records = tg_resume.all_records() if resume_records is None else resume_records
    by_project: dict[str, dict[int, dict[str, Any]]] = {}

    # 1. Live / active panes in sessions.json
    for pane_id, tid in (sessions_data.get("pane_to_topic") or {}).items():
        if not tid:
            continue
        if live_panes is not None and pane_id not in live_panes:
            continue
        topic_id = int(tid)
        proj = sessions_data.get("pane_to_project", {}).get(pane_id) or ""
        if not proj:
            rec = resume_records.get(str(topic_id)) or {}
            proj = rec.get("project") or ""
        if not proj:
            continue
        real_proj = os.path.realpath(proj)
        agent = sessions_data.get("pane_to_agent", {}).get(pane_id, "claude")
        startup = sessions_data.get("pane_to_startup", {}).get(pane_id) or {}
        model_raw = (
            startup.get("display_name")
            if startup.get("native") and startup.get("display_name")
            else sessions_data.get("pane_to_model", {}).get(pane_id, "")
        )
        title = (
            sessions_data.get("pane_to_title", {}).get(pane_id)
            or sessions_data.get("pane_to_draft_title", {}).get(pane_id)
            or (resume_records.get(str(topic_id)) or {}).get("title")
            or "Новый чат"
        )
        rt = sessions_data.get("pane_to_runtime_state", {}).get(pane_id)
        circle = tg_topic_title.effective_status_circle(rt, now=now)
        updated_at = float((rt or {}).get("updated_at") or (resume_records.get(str(topic_id)) or {}).get("updated_at") or now)
        by_project.setdefault(real_proj, {})[topic_id] = {
            "topic_id": topic_id,
            "pane_id": pane_id,
            "agent": agent,
            "model_short": tg_topic_title.model_label(model_raw) or tg_topic_title._AGENT_SHORT.get(agent, "Claude"),
            "title": title,
            "circle": circle,
            "updated_at": updated_at,
            "age": format_age(updated_at, now),
            "live": True,
            "url": topic_deep_link(chat_id, topic_id),
        }

    # 2. Non-archived restorable snapshots in resume.json whose tmux pane isn't currently running
    for tid_str, rec in (resume_records or {}).items():
        if not isinstance(rec, dict) or rec.get("archived"):
            continue
        if not str(tid_str).isdigit():
            continue
        topic_id = int(tid_str)
        proj = rec.get("project") or ""
        if not proj:
            continue
        real_proj = os.path.realpath(proj)
        if topic_id in by_project.get(real_proj, {}):
            continue
        agent = str(rec.get("agent") or "claude")
        updated_at = float(rec.get("updated_at") or 0.0)
        by_project.setdefault(real_proj, {})[topic_id] = {
            "topic_id": topic_id,
            "pane_id": "",
            "agent": agent,
            "model_short": tg_topic_title.model_label(rec.get("model") or "") or tg_topic_title._AGENT_SHORT.get(agent, "Claude"),
            "title": rec.get("title") or "Без названия",
            "circle": "⚪",
            "updated_at": updated_at,
            "age": format_age(updated_at, now),
            "live": False,
            "url": topic_deep_link(chat_id, topic_id),
        }

    return {
        proj: sorted(items.values(), key=lambda x: x["updated_at"], reverse=True)
        for proj, items in by_project.items()
    }


def _preset_summary(preset: dict[str, Any]) -> tuple[str, str, str, bool]:
    agent = str(preset.get("agent") or "claude")
    _, ag_name = AGENT_UI.get(agent, ("🟠", "Claude"))
    model = str(preset.get("model") or "")
    effort = str(preset.get("effort") or "")
    m_short = tg_topic_title.model_label(model) or model or "default"
    return ag_name, m_short, effort, bool(preset.get("pinned"))


def render_launchpad(
    *,
    chat_id: int | str,
    sessions_data: dict[str, Any],
    projects_root: str = tg_prefs.PROJECTS_ROOT,
    home_dir: str = tg_prefs.HOME_DIR,
    view: str = "main",
    hub_rel: str = "",
    live_panes: set[str] | dict[str, str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build `(html_text, reply_markup)` for the unified `/new` Launchpad card."""
    preset = tg_prefs.get_active_preset()
    agent = preset["agent"]
    ag_name, m_short, effort, pinned = _preset_summary(preset)
    pin_badge = "📌 закреплён" if pinned else "🔄 авто-последний"

    if view == "models":
        models = tg_prefs.fast_models_for_agent(agent)
        rows = []
        cur_model = preset.get("model") or ""
        for idx, item in enumerate(models):
            tier_slugs = item.get("tier_slugs") or {}
            is_cur = cur_model == item["slug"] or cur_model in tier_slugs.values()
            lbl = ("✓ " if is_cur else "") + item["label"]
            btn: dict[str, Any] = {"text": lbl[:56], "callback_data": f"lp:m:{idx}"}
            if is_cur:
                btn["style"] = "primary"
            rows.append([btn])
        rows.append([{"text": "‹ Назад к пульту", "callback_data": "lp:v:main"}])
        text = f"🧠 <b>Выбери модель для {html.escape(ag_name)}</b>\nСейчас: <code>{html.escape(m_short)}</code>"
        return text, {"inline_keyboard": rows}

    if view == "efforts":
        models = tg_prefs.fast_models_for_agent(agent)
        cur_model = preset.get("model") or ""
        matched = next(
            (m for m in models if m["slug"] == cur_model or cur_model in (m.get("tier_slugs") or {}).values()),
            models[0] if models else {"efforts": ["low", "medium", "high", "xhigh"]},
        )
        efforts = matched.get("efforts") or []
        rows = []
        row: list[dict[str, Any]] = []
        for eff in efforts:
            is_cur = eff == effort
            label = "XHigh" if eff == "xhigh" else ("🧠 Ultracode" if eff == "ultracode" else eff.title())
            btn = {"text": ("✓ " if is_cur else "") + label, "callback_data": f"lp:e:{eff}"}
            if is_cur:
                btn["style"] = "primary"
            row.append(btn)
            if len(row) == 3:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        if not efforts:
            text = f"⚡ <b>Уровень рассуждения</b>\nДля <code>{html.escape(m_short)}</code> фиксированный бюджет рассуждения."
        else:
            text = f"⚡ <b>Уровень рассуждения ({html.escape(ag_name)} · {html.escape(m_short)})</b>"
        rows.append([{"text": "‹ Назад к пульту", "callback_data": "lp:v:main"}])
        return text, {"inline_keyboard": rows}

    open_by_proj = collect_open_topics(chat_id=chat_id, sessions_data=sessions_data, live_panes=live_panes)

    if view == "hub" and hub_rel:
        if hub_rel == "__home__":
            abs_proj = os.path.realpath(home_dir)
        elif hub_rel == "__projects__":
            abs_proj = os.path.realpath(projects_root)
        else:
            abs_proj = os.path.realpath(os.path.join(projects_root, hub_rel))
        proj_name = tg_prefs.project_display_name(hub_rel)
        topics = open_by_proj.get(abs_proj, [])
        tok = register_proj_token(hub_rel)
        lines = [
            f"📂 <b>Проект: {html.escape(proj_name)}</b>",
            f"Пресет запуска: <b>{html.escape(ag_name)} · {html.escape(m_short)}" + (f" · {html.escape(effort)}" if effort else "") + "</b>",
        ]
        branch = git_branch(abs_proj)
        if branch:
            lines.append(f"🌿 Ветка: <code>{html.escape(branch)}</code>")
        if topics:
            lines.append(f"\nНажми на открытый чат для перехода или создай новый:")
        rows = []
        for t in topics[:8]:
            age_part = f" · {t['age']}" if t["age"] else ""
            btn_text = f"↗ {t['circle']} {t['title']} · {t['model_short']}{age_part}"
            rows.append([{"text": btn_text[:60], "url": t["url"]}])
        rows.append([{
            "text": f"➕ Новый чат в {proj_name}"[:52],
            "callback_data": f"lp:new:{tok}",
            "style": "success",
        }])
        rows.append([{"text": "‹ Назад к проектам", "callback_data": "lp:v:main"}])
        return "\n".join(lines), {"inline_keyboard": rows}

    # Default `main` view
    eff_part = f" · {effort}" if effort else ""
    text = (
        f"🚀 <b>Новый чат</b>\n"
        f"Пресет: <b>{html.escape(ag_name)} · {html.escape(m_short)}{html.escape(eff_part)}</b> ({pin_badge})\n"
        f"<i>Выбери проект в 1 тап (полные названия проектов):</i>"
    )

    kb: list[list[dict[str, Any]]] = []
    # Row 1: Agent switcher
    ag_row = []
    for ag_key in ("claude", "codex", "antigravity"):
        icon, title = AGENT_UI[ag_key]
        active = ag_key == agent
        btn = {
            "text": f"{icon} {title}{' ✓' if active else ''}",
            "callback_data": f"lp:ag:{ag_key}",
        }
        if active:
            btn["style"] = "primary"
        ag_row.append(btn)
    kb.append(ag_row)

    # Row 2: Model, Effort, Pin toggle
    kb.append([
        {"text": f"🧠 {m_short} ▾", "callback_data": "lp:v:models"},
        {"text": f"⚡ {effort or 'auto'} ▾", "callback_data": "lp:v:efforts"},
        {"text": "📌 Фикс ✓" if pinned else "📌 Авто", "callback_data": "lp:pin"},
    ])

    # Rows 3..5: Top-6 MRU projects (full directory names!)
    recents = tg_prefs.get_recent_projects(limit=6, projects_root=projects_root, home_dir=home_dir)
    proj_row: list[dict[str, Any]] = []
    for rel in recents:
        if rel == "__home__":
            abs_p = os.path.realpath(home_dir)
        elif rel == "__projects__":
            abs_p = os.path.realpath(projects_root)
        else:
            abs_p = os.path.realpath(os.path.join(projects_root, rel))
        count = len(open_by_proj.get(abs_p, []))
        full_name = tg_prefs.project_display_name(rel)
        badge = f" ({count})" if count > 0 else ""
        tok = register_proj_token(rel)
        # 0 open chats -> 1-tap launch; 1+ open chats -> Project Hub with sibling links + "+ Новый чат"
        cb = f"lp:hub:{tok}" if count > 0 else f"lp:new:{tok}"
        proj_row.append({"text": f"📂 {full_name}{badge}"[:44], "callback_data": cb})
        if len(proj_row) == 2:
            kb.append(proj_row)
            proj_row = []
    if proj_row:
        kb.append(proj_row)

    # Bottom row: All projects drill-down + Home/projects shortcuts
    kb.append([
        {"text": "📁 Все проекты →", "callback_data": "lp:br:"},
        {"text": "🏠 Home (~)", "callback_data": f"lp:new:{register_proj_token('__home__')}"},
    ])
    return text, {"inline_keyboard": kb}


def render_prompt_first_card(
    prompt_token: str,
    prompt_text: str,
    *,
    projects_root: str = tg_prefs.PROJECTS_ROOT,
    home_dir: str = tg_prefs.HOME_DIR,
) -> tuple[str, dict[str, Any]]:
    """Render 1-tap project selector when the user sends a message/voice directly into General."""
    preset = tg_prefs.get_active_preset()
    agent = preset["agent"]
    ag_name, m_short, effort, _ = _preset_summary(preset)
    preview = (prompt_text or "Медиафайл").strip().replace("\n", " ")
    if len(preview) > 90:
        preview = preview[:89] + "…"
    eff_part = f" · {effort}" if effort else ""
    text = (
        f"💬 <b>Задача принята:</b> <i>«{html.escape(preview)}»</i>\n"
        f"Пресет: <b>{html.escape(ag_name)} · {html.escape(m_short)}{html.escape(eff_part)}</b>\n"
        f"Нажми на проект — сразу создам топик и отправлю задачу:"
    )

    kb: list[list[dict[str, Any]]] = []
    ag_row = []
    for ag_key in ("claude", "codex", "antigravity"):
        icon, title = AGENT_UI[ag_key]
        active = ag_key == agent
        btn: dict[str, Any] = {
            "text": f"{icon} {title}{' ✓' if active else ''}",
            "callback_data": f"pf:ag:{prompt_token}:{ag_key}",
        }
        if active:
            btn["style"] = "primary"
        ag_row.append(btn)
    kb.append(ag_row)

    recents = tg_prefs.get_recent_projects(limit=6, projects_root=projects_root, home_dir=home_dir)
    row: list[dict[str, Any]] = []
    for rel in recents:
        full_name = tg_prefs.project_display_name(rel)
        tok = register_proj_token(rel)
        row.append({"text": f"📂 {full_name}"[:40], "callback_data": f"pf:go:{prompt_token}:{tok}"})
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)

    kb.append([
        {"text": "📁 Все проекты →", "callback_data": f"pf:br:{prompt_token}"},
        {"text": "🏠 Home (~)", "callback_data": f"pf:go:{prompt_token}:{register_proj_token('__home__')}"},
    ])
    return text, {"inline_keyboard": kb}


def render_workspace_header(
    *,
    chat_id: int | str,
    topic_id: int,
    agent_label: str,
    project_dir: str,
    model: str,
    effort: str,
    sessions_data: dict[str, Any],
    restored: bool = False,
    live_panes: set[str] | dict[str, str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build the living Workspace Header Card at the top of each session topic."""
    project_name = os.path.basename(project_dir.rstrip("/")) or project_dir
    branch = git_branch(project_dir)
    if restored:
        lines = [f"♻️ <b>{html.escape(agent_label)} восстановлен и готов</b>"]
    else:
        lines = [f"🟢 <b>{html.escape(agent_label)} готов</b>"]
    lines.append(f"📂 Проект: <b>{html.escape(project_name)}</b>" + (f" · 🌿 <code>{html.escape(branch)}</code>" if branch else ""))
    lines.append(f"Модель: {html.escape(model or 'не удалось определить')}")
    if effort:
        lines.append(f"Effort: {html.escape(effort)}")

    open_by_proj = collect_open_topics(chat_id=chat_id, sessions_data=sessions_data, live_panes=live_panes)
    siblings = [
        item for item in open_by_proj.get(os.path.realpath(project_dir), [])
        if item["topic_id"] != int(topic_id)
    ]
    if siblings:
        lines.append(f"\n🔗 <b>Соседние чаты {html.escape(project_name)}:</b>")
        for sib in siblings[:5]:
            lines.append(
                f"• {sib['circle']} <a href=\"{sib['url']}\">{html.escape(sib['title'])}</a> "
                f"(<code>{html.escape(sib['model_short'])}</code>)"
            )

    kb = {"inline_keyboard": [[
        {"text": "⚙️ Модель", "callback_data": "hdr:model"},
        {"text": "📊 Статы", "callback_data": "hdr:stats"},
        {"text": "💤 Свернуть", "callback_data": "hdr:sleep"},
    ]]}
    return "\n".join(lines), kb
