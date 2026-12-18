#!/usr/bin/env python3
"""Compact Telegram topic titles, status circles, deterministic project colors, and draft titles."""

from __future__ import annotations

import argparse
import os
import re
import time
import unicodedata
import zlib

import tg_ipc
import tg_sessions

STATUS_CIRCLES = {
    "idle": "⚪",       # спящий / прочитан / ждёт старта
    "working": "🟡",    # работает (>8с, чтобы короткие ответы не спамили плашками)
    "completed": "🟢",  # завершил задачу (свежий итог)
    "waiting": "🟠",    # приостановил: ждёт разрешения / ответа на вопрос / ревью плана
    "error": "🔴",      # ошибка / упёрся в лимит
}

# Анти-спам пороги для смены иконки топика через editForumTopic:
# быстрые ответы (<8с) показывают нативное «... печатает» без сервисных плашек,
# а завершённые чаты через 45 мин тишины переходят из 🟢 в спокойный серый ⚪.
WORKING_ICON_DELAY_SEC = 8.0
COMPLETED_IDLE_DECAY_SEC = 45 * 60.0

_AGENT_SHORT = {
    "claude": "Claude",
    "codex": "Codex",
    "antigravity": "Gemini",
}

_SIMPLE_ALIASES = {
    "opus": "Opus",
    "sonnet": "Son",
    "haiku": "Hai",
    "fable": "Fab",
    "flash": "Flash",
    "flash_lite": "FlashL",
    "pro": "Pro",
    "default": "",
}

_CLAUDE_FAMILIES = {
    "opus": "Op",
    "sonnet": "Son",
    "fable": "Fab",
    "haiku": "Hai",
}

_TIERS_SUFFIX_RE = re.compile(r"-(?:low|medium|high|xhigh|max|ultra)$", re.I)
_STOP_FILLERS = {
    "привет", "здравствуй", "слушай", "пожалуйста", "плиз", "можешь",
    "подскажи", "давай", "нужно", "надо", "короче", "смотри",
}


def _clean(text: str) -> str:
    return " ".join("".join(
        " " if unicodedata.category(char).startswith("C") else char
        for char in (text or "")
    ).split())


def _truncate(text: str, units: int) -> str:
    if units <= 0:
        return ""
    return text.encode("utf-16-le")[:units * 2].decode("utf-16-le", errors="ignore")


def project_icon_color(project: str, palette: list[int] | tuple[int, ...]) -> int:
    """Детерминированный цвет иконки топика по имени проекта: один проект = один цвет."""
    key = _clean(project).lower() or "default"
    return palette[zlib.crc32(key.encode("utf-8")) % len(palette)]


def model_label(model: str | None) -> str:
    """Компактный ярлык модели (3–8 символов) без потери смысла.

    Примеры:
      `Gemini 4 Carbon (High)` / `gemini-4-carbon-high` → `G4C`
      `Gemini 4 Neon (XHigh)` / `gemini-4-neon-xhigh`   → `G4N`
      `Orchestrator (Neon)` / `gemini-pro-orchestrator-neon` → `Orch·N`
      `Opus 5.5 (1M context)` / `claude-opus-5-5`       → `Op5.5`
      `Fable 5.1` → `Fab5.1`, `Sonnet 4.6` → `Son4.6`, `opus` → `Opus`
      `gpt-6.2-sol` → `6.2-sol`, `gpt-5.6-sol` → `5.6-sol`
    """
    raw = _clean(model or "")
    if not raw:
        return ""
    low = raw.lower()
    if low in _SIMPLE_ALIASES:
        return _SIMPLE_ALIASES[low]

    # 1. Orchestrator (Variant) — сохраняем вариант до удаления скобок!
    orch_display = re.fullmatch(r"orchestrator\s*\(([^()]+)\)", raw, re.I)
    if orch_display:
        variant = _clean(orch_display.group(1))
        return f"Orch·{variant[:1].upper()}" if variant else "Orch"
    if low == "gemini-pro-orchestrator":
        return "Orch·C"
    if low.startswith("gemini-pro-orchestrator-"):
        suffix = low.removeprefix("gemini-pro-orchestrator-")
        return f"Orch·{suffix[:1].upper()}" if suffix else "Orch"

    # 2. Gemini display names: "Gemini 4 Carbon (High)", "Gemini 3.1 Pro"
    stripped = _clean(re.sub(r"\s*\([^)]*\)", "", raw))
    gem_disp = re.fullmatch(r"gemini\s+(\d+(?:\.\d+)?)\s+([a-zA-Z][a-zA-Z0-9_-]*)(?:\s+.*)?", stripped, re.I)
    if gem_disp:
        ver, variant = gem_disp.group(1), gem_disp.group(2)
        return f"G{ver}{variant[:1].upper()}"

    # 3. Gemini CLI slugs: "gemini-4-carbon-high", "gemini-3.1-pro"
    if low.startswith("gemini-"):
        core = _TIERS_SUFFIX_RE.sub("", low)
        gem_slug = re.fullmatch(r"gemini-(\d+(?:\.\d+)?)-([a-z0-9]+)(?:-[a-z0-9.-]+)?", core)
        if gem_slug:
            ver, variant = gem_slug.group(1), gem_slug.group(2)
            return f"G{ver}{variant[:1].upper()}"

    # 4. Claude display names & slugs: "Claude Opus 5.5", "Opus 5 (1M context)", "claude-opus-5-5-high"
    claude_disp = re.fullmatch(r"(?:claude\s+)?(opus|sonnet|fable|haiku)\s+([\d.]+)", stripped, re.I)
    if claude_disp:
        fam = _CLAUDE_FAMILIES[claude_disp.group(1).lower()]
        return f"{fam}{claude_disp.group(2)}"
    if low.startswith("claude-"):
        core = _TIERS_SUFFIX_RE.sub("", low)
        claude_slug = re.match(r"claude-(opus|sonnet|fable|haiku)-(\d+)(?:-(\d+))?(?:-\d{6,8})?$", core)
        if claude_slug:
            fam = _CLAUDE_FAMILIES[claude_slug.group(1)]
            ver = claude_slug.group(2) + (f".{claude_slug.group(3)}" if claude_slug.group(3) else "")
            return f"{fam}{ver}"

    # 5. OpenAI / Codex slugs: "gpt-6.2-sol" -> "6.2-sol"
    if low.startswith("gpt-"):
        return _truncate(low[4:], 14)

    return _truncate(stripped or raw, 14)


def effective_status_circle(runtime_state: dict | None, *, now: float | None = None) -> str:
    """Определяет кружок статуса с учётом 8с анти-спам задержки для 🟡 и 45м затухания 🟢 → ⚪."""
    if not isinstance(runtime_state, dict):
        return STATUS_CIRCLES["idle"]
    now = time.time() if now is None else float(now)
    state = str(runtime_state.get("state") or "idle")
    since = float(runtime_state.get("since") or now)

    if state in ("waiting", "error"):
        return STATUS_CIRCLES[state]
    if state == "working":
        if now - since >= WORKING_ICON_DELAY_SEC:
            return STATUS_CIRCLES["working"]
        # До 8 секунд не дёргаем editForumTopic (работает sendChatAction typing)
        prev = str(runtime_state.get("prev_visible") or "idle")
        return STATUS_CIRCLES.get(prev, STATUS_CIRCLES["idle"])
    if state == "completed":
        if now - since >= COMPLETED_IDLE_DECAY_SEC:
            return STATUS_CIRCLES["idle"]
        return STATUS_CIRCLES["completed"]
    return STATUS_CIRCLES["idle"]


def format_topic_name(
    agent: str,
    project: str,
    title: str,
    model: str = "",
    *,
    status: str = "idle",
) -> str:
    """`<Статус> <КороткаяМодель> · <полный-проект> · <Тема обсуждения>`.

    Имя проекта ВСЕГДА пишется полностью (никогда не сокращается до 1 буквы).
    Пустые части опускаются вместе с разделителем; лимит Telegram — 128 UTF-16 единиц.
    """
    circle = status if status in STATUS_CIRCLES.values() else STATUS_CIRCLES.get(status, STATUS_CIRCLES["idle"])
    label = model_label(model) or _AGENT_SHORT.get(agent, "Claude")
    clean_project = _truncate(_clean(project), 40)
    prefix = f"{circle} " + " · ".join(part for part in (label, clean_project) if part)
    clean_title = _clean(title)
    if not clean_title:
        return _truncate(prefix, 128)
    prefix += " · "
    remaining = 128 - len(prefix.encode("utf-16-le")) // 2
    return prefix + _truncate(clean_title, remaining)


def draft_title_from_prompt(raw_text: str, max_words: int = 5, max_chars: int = 42) -> str:
    """Быстрый черновик названия топика из первого сообщения пользователя (с 1-й секунды)."""
    text = raw_text or ""
    # Убираем служебные маркеры моста и вложений
    text = re.sub(r"^\[TG \| [^\]]+\]\s*(?:\[tg-message-id:\d+\]\s*)?", "", text.strip())
    text = re.sub(r"\[Файл \([^)]*\): [^\]]+\]", "", text)
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[`*_#>~]+", " ", text)
    # Берём первую смысловую фразу
    first_clause = re.split(r"[\n.!?]+", text)[0]
    words = [w.strip(",:;()[]{}\"'«»—-") for w in first_clause.split()]
    words = [w for w in words if w]
    while words and words[0].lower() in _STOP_FILLERS and len(words) > 2:
        words.pop(0)
    if not words:
        return ""
    picked = " ".join(words[:max_words])
    if len(picked) > max_chars:
        picked = picked[:max_chars].rsplit(" ", 1)[0] or picked[:max_chars]
    if picked:
        picked = picked[0].upper() + picked[1:]
    return _clean(picked)


def set_title(pane_id: str, title: str) -> str:
    title = _truncate(_clean(title), 80)
    if not title:
        raise ValueError("Название не должно быть пустым")

    def update(data):
        if not pane_id or not data.get("pane_to_topic", {}).get(pane_id):
            raise ValueError("Для текущей сессии нет Telegram-топика")
        data.setdefault("pane_to_title", {})[pane_id] = title

    tg_sessions._with_lock(update)
    tg_ipc.notify_watcher("topic_title", pane_id=pane_id, title=title)
    return title


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("title", help="Краткое название обсуждения, 3–6 слов")
    args = parser.parse_args()
    try:
        title = set_title(os.environ.get("TMUX_PANE", ""), args.title)
    except ValueError as error:
        parser.error(str(error))
    print(f"Название передано Telegram-мосту: {title}")


if __name__ == "__main__":
    main()
