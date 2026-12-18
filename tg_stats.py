#!/usr/bin/env python3
"""Сбор статистики сессии: контекст окна и лимиты плана Claude Code / Codex.

Модуль не трогает tmux и Telegram — только парсит текст, снятый с pane,
и читает журналы сессий на диске. Это позволяет тестировать его на фикстурах.

Источники данных:
  Claude Code  — `/context` (контекст) и `/usage` (лимиты) в TUI;
                 фолбэк по контексту — транскрипт ~/.claude/projects/<proj>/<id>.jsonl
  Codex CLI    — `/status` в TUI (лимиты, план, session id);
                 контекст — событие token_count в rollout-журнале сессии
"""

from __future__ import annotations

import glob
import json
import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone

CLAUDE_SESSIONS_DIR = os.path.expanduser("~/.claude/sessions")
CLAUDE_PROJECTS_DIR = os.path.expanduser("~/.claude/projects")
CODEX_HOME = os.path.expanduser("~/.codex")

CLAUDE_LONG_WINDOW = 1_000_000

_SESSION_ID_RE = re.compile(r"^[0-9a-fA-F][0-9a-fA-F-]{7,63}$")


@dataclass(frozen=True)
class LimitWindow:
    """Одно окно лимита: процент израсходованного и время сброса."""

    name: str
    used_percent: float
    resets: str = ""
    group: str = ""


@dataclass(frozen=True)
class ContextUsage:
    used_tokens: int
    total_tokens: int
    percent: float
    breakdown: tuple[tuple[str, int], ...] = ()
    approximate: bool = False


@dataclass
class SessionStats:
    agent: str
    model: str = ""
    effort: str = ""
    plan: str = ""
    session_id: str = ""
    context: ContextUsage | None = None
    limits: list[LimitWindow] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Числа и строки
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([kmg]?)$", re.I)
_MULTIPLIER = {"": 1, "k": 1_000, "m": 1_000_000, "g": 1_000_000_000}


def parse_token_count(raw: str) -> int:
    """`38.5k` → 38500, `1m` → 1000000, `314` → 314. Нераспознанное → 0."""
    match = _TOKEN_RE.match((raw or "").strip().replace(",", ""))
    if not match:
        return 0
    return int(float(match.group(1)) * _MULTIPLIER[match.group(2).lower()])


def format_tokens(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M".replace(".0M", "M")
    if value >= 1_000:
        return f"{value / 1_000:.1f}k".replace(".0k", "k")
    return str(value)


def progress_bar(percent: float, width: int = 10) -> str:
    filled = max(0, min(width, round(percent / 100 * width)))
    return "█" * filled + "░" * (width - filled)


_CLAUDE_LIMIT_LABELS = {
    "current session": "Сессия",
    "current week (all models)": "Неделя · все модели",
    "session": "Сессия",
}
_CODEX_LIMIT_LABELS = {
    "weekly limit": "Неделя",
    "5h limit": "5 часов",
    "hourly limit": "Час",
    "monthly limit": "Месяц",
}


def humanize_limit_name(name: str) -> str:
    """Переводит известные подписи лимитов; незнакомые оставляет как есть."""
    key = name.strip().lower()
    for table in (_CLAUDE_LIMIT_LABELS, _CODEX_LIMIT_LABELS):
        if key in table:
            return table[key]
    match = re.fullmatch(r"current week \((.+)\)", key)
    if match:
        return f"Неделя · {name.strip()[14:-1]}"
    return name.strip()


# ---------------------------------------------------------------------------
# Claude Code: /usage
# ---------------------------------------------------------------------------

# "   ████████████████                                   32% used"
_CC_PERCENT_RE = re.compile(r"^[\s█▓▒░▏▎▍▌▋▊▉]*?([\d.]+)%\s+used\b")
_CC_RESETS_RE = re.compile(r"^Resets\b(.*?)[\s↑↓]*$")


def parse_claude_usage(output: str) -> list[LimitWindow]:
    """Вытаскивает блоки лимитов из экрана `/usage`.

    Блок выглядит так:
        Current week (Fable)
        ██████████████  52% used
        Resets Sep 12 at 11am (Europe/Moscow)
    Подпись берём из ближайшей строки выше, чтобы не зависеть от набора окон
    (состав зависит от плана: сессия, неделя, отдельные модели).
    """
    lines = output.splitlines()
    found: dict[str, LimitWindow] = {}

    for index, line in enumerate(lines):
        match = _CC_PERCENT_RE.match(line.strip())
        if not match:
            continue
        name = _preceding_label(lines, index)
        if not name:
            continue
        resets = ""
        for follow in lines[index + 1:index + 3]:
            resets_match = _CC_RESETS_RE.match(follow.strip())
            if resets_match:
                resets = resets_match.group(1).strip()
                break
        # Экран /usage собирается из нескольких прокрученных кадров, поэтому
        # один блок встречается не раз; на границе кадра строка Resets может
        # быть обрезана — достраиваем запись из более полного повтора.
        previous = found.get(name)
        if previous and (not resets or previous.resets):
            continue
        found[name] = LimitWindow(
            name=humanize_limit_name(name),
            used_percent=float(match.group(1)),
            resets=resets,
        )
    return list(found.values())


def _preceding_label(lines: list[str], index: int) -> str:
    """Ближайшая осмысленная строка-заголовок выше строки с процентом."""
    for candidate in reversed(lines[max(0, index - 4):index]):
        text = candidate.strip()
        if not text or len(text) > 60:
            continue
        if _CC_PERCENT_RE.match(text) or _CC_RESETS_RE.match(text):
            continue
        if ":" in text or text.startswith(("+", "⚠", "↑", "↓")):
            continue
        return text
    return ""


# ---------------------------------------------------------------------------
# Claude Code: /context
# ---------------------------------------------------------------------------

# "     ⛶ ⛶ ⛶ ...   38.5k/1m tokens (4%)"
_CC_CONTEXT_RE = re.compile(
    r"([\d.]+[kmg]?)\s*/\s*([\d.]+[kmg]?)\s+tokens\s*\(([\d.]+)%\)", re.I,
)
# "⛶ ⛶ ⛶ ...   ⛁ System tools: 20.1k tokens (2.0%)" — слева от подписи идёт
# сетка из тех же символов, поэтому подпись не должна их содержать.
_CC_GRID_GLYPHS = "⛁⛀⛶⛝⛃"
# Процент может уехать на следующую строку при узком окне, поэтому после числа
# достаточно слова tokens или открывающей скобки.
_CC_BREAKDOWN_RE = re.compile(
    rf"[{_CC_GRID_GLYPHS}]\s([A-Za-z][^:{_CC_GRID_GLYPHS}]{{1,38}}?):\s*([\d.]+[kmg]?)(?=\s*(?:tokens|\())",
    re.I,
)
_CC_SKIP_CATEGORIES = ("free space", "autocompact buffer")
# "     Auto-compact window: 1m tokens" — единственная короткая строка с
# размером окна, она остаётся видимой даже когда шапка блока ушла за кадр.
_CC_AUTOCOMPACT_RE = re.compile(r"Auto-compact window:\s*([\d.]+[kmg]?)\s*tokens", re.I)


# Блок /context подписан названием модели: "Opus 5 (1M context)". Это надёжнее
# приветственной шапки CLI, которая в длинной сессии уже ушла за кадр.
_CC_CONTEXT_MODEL_RE = re.compile(
    r"\b((?:Opus|Sonnet|Haiku|Fable)\s+[\d.]+(?:\s*\([^)]*context\))?)", re.I,
)


def parse_claude_context_model(output: str) -> str:
    """Название модели из блока `/context`; пустая строка, если его нет.

    Ищем после последнего заголовка блока: выше в транскрипте остаются
    приветственная шапка и строки `Set model to …` с прежними моделями.
    """
    output = output or ""
    if CLAUDE_CONTEXT_MARKER in output:
        output = output.rsplit(CLAUDE_CONTEXT_MARKER, 1)[1]
    match = _CC_CONTEXT_MODEL_RE.search(output)
    return match.group(1).strip() if match else ""


def parse_claude_autocompact_window(output: str) -> int:
    """Размер окна контекста из блока `/context`; 0 — если строки нет."""
    match = _CC_AUTOCOMPACT_RE.search(output or "")
    return parse_token_count(match.group(1)) if match else 0


def parse_claude_context(output: str) -> ContextUsage | None:
    """Парсит блок `Context Usage`, отрендеренный командой `/context`."""
    match = None
    for line in output.splitlines():
        found = _CC_CONTEXT_RE.search(line)
        if found:
            match = found
    if not match:
        return None

    used = parse_token_count(match.group(1))
    total = parse_token_count(match.group(2))
    breakdown = []
    for line in output.splitlines():
        items = _CC_BREAKDOWN_RE.findall(line)
        if not items:
            continue
        label, amount = items[-1]
        name = label.strip()
        if name.lower() in _CC_SKIP_CATEGORIES:
            continue
        breakdown.append((name, parse_token_count(amount)))
    return ContextUsage(
        used_tokens=used,
        total_tokens=total,
        percent=float(match.group(3)),
        breakdown=tuple(breakdown),
    )


# ---------------------------------------------------------------------------
# Codex CLI: /status
# ---------------------------------------------------------------------------

# "│  Weekly limit:   [██░░░░] 10% left (resets 11:49 on 15 Sep)  │"
_CX_LIMIT_RE = re.compile(
    r"^(.+?):\s*\[[^\]]*\]\s*([\d.]+)%\s+(left|used)\b(?:\s*\(([^)]*)\))?",
)
# "│  GPT-5.3-Codex-Spark limit:                   │" — заголовок группы
_CX_GROUP_RE = re.compile(r"^(.+?\blimits?):\s*$", re.I)
_CX_FIELD_RE = re.compile(r"^([A-Za-z][\w .\-/]*?):\s{2,}(.+?)\s*$")
# "│  Context window:  97% left (19.5K used / 258K)  │"
_CX_CONTEXT_RE = re.compile(
    r"([\d.]+)%\s+left\s*\(\s*([\d.]+[kmg]?)\s+used\s*/\s*([\d.]+[kmg]?)\s*\)", re.I,
)
# В узком окне хвост строки лимита переносится: "(resets 14:57)" на своей строке.
_CX_RESETS_TAIL_RE = re.compile(r"^\((resets [^)]*)\)$", re.I)
CODEX_STATUS_MARKER = "Model provider:"
# Маркеры перерисовки экрана для ожидания вывода команд в TUI.
CLAUDE_CONTEXT_MARKER = "Context Usage"
CLAUDE_USAGE_MARKER = "% used"


def _strip_box(line: str) -> str:
    """Убирает рамку TUI-бокса Codex и внешние отбивки."""
    return line.strip().strip("│┃|").strip()


def last_codex_status_block(output: str) -> str:
    """Последний бокс `/status` в снимке pane.

    Codex печатает бокс в историю, поэтому предыдущие вызовы остаются на экране
    и без обрезки лимиты удваиваются.
    """
    lines = output.splitlines()
    anchors = [i for i, line in enumerate(lines) if CODEX_STATUS_MARKER in line]
    if not anchors:
        return output
    anchor = anchors[-1]
    # В узком терминале верхняя рамка нового бокса уезжает за кадр, поэтому
    # подъём вверх останавливаем и на нижней рамке предыдущего бокса.
    start = anchor
    while start > 0 and "╰" not in lines[start - 1]:
        start -= 1
        if "╭" in lines[start]:
            break
    end = anchor
    while end < len(lines) - 1 and "╰" not in lines[end]:
        end += 1
    return "\n".join(lines[start:end + 1])


def parse_codex_status(output: str) -> SessionStats:
    """Читает блок `/status`: модель, план, session id, контекст и лимиты."""
    stats = SessionStats(agent="codex")
    group = ""

    for raw in last_codex_status_block(output).splitlines():
        line = _strip_box(raw)
        if not line:
            continue

        tail = _CX_RESETS_TAIL_RE.match(line)
        if tail and stats.limits and not stats.limits[-1].resets:
            last = stats.limits.pop()
            stats.limits.append(LimitWindow(
                name=last.name,
                used_percent=last.used_percent,
                resets=tail.group(1)[6:].strip(),
                group=last.group,
            ))
            continue

        if line.lower().startswith("context window:"):
            context = _CX_CONTEXT_RE.search(line)
            if context:
                stats.context = ContextUsage(
                    used_tokens=parse_token_count(context.group(2)),
                    total_tokens=parse_token_count(context.group(3)),
                    percent=round(100.0 - float(context.group(1)), 1),
                )
            continue

        limit = _CX_LIMIT_RE.match(line)
        if limit:
            percent = float(limit.group(2))
            if limit.group(3).lower() == "left":
                percent = round(100.0 - percent, 1)
            resets = (limit.group(4) or "").strip()
            if resets.lower().startswith("resets"):
                resets = resets[6:].strip()
            stats.limits.append(LimitWindow(
                name=humanize_limit_name(limit.group(1)),
                used_percent=percent,
                resets=resets,
                group=group,
            ))
            continue

        group_match = _CX_GROUP_RE.match(line)
        if group_match:
            group = group_match.group(1).strip()
            continue

        field_match = _CX_FIELD_RE.match(line)
        if not field_match:
            continue
        key, value = field_match.group(1).strip().lower(), field_match.group(2).strip()
        if key == "session":
            stats.session_id = value
        elif key == "model":
            model = re.match(r"([\w.:/-]+)", value)
            if model:
                stats.model = model.group(1)
            effort = re.search(r"reasoning\s+(\w+)", value)
            if effort:
                stats.effort = effort.group(1)
        elif key == "account":
            plan = re.search(r"\(([^)]+)\)\s*$", value)
            if plan:
                stats.plan = plan.group(1)
    return stats


# ---------------------------------------------------------------------------
# Codex CLI: rollout-журнал
# ---------------------------------------------------------------------------

def find_codex_rollout(session_id: str, codex_home: str = CODEX_HOME) -> str:
    """Путь к rollout-журналу сессии Codex (сначала мгновенный индекс state_5.sqlite, фолбэк на glob)."""
    if not session_id or not _SESSION_ID_RE.match(session_id):
        return ""
    db_path = os.path.join(codex_home, "state_5.sqlite")
    if os.path.isfile(db_path):
        conn = None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
            row = conn.execute("SELECT rollout_path FROM threads WHERE id = ? LIMIT 1", (session_id,)).fetchone()
            if row and isinstance(row[0], str) and os.path.isfile(row[0]):
                return row[0]
        except sqlite3.Error:
            pass
        finally:
            if conn is not None:
                conn.close()
    pattern = os.path.join(
        codex_home, "sessions", "*", "*", "*", f"rollout-*-{session_id}.jsonl",
    )
    matches = sorted(glob.glob(pattern))
    return matches[-1] if matches else ""


def _tail_lines(path: str, chunk: int = 512 * 1024) -> list[str]:
    """Последние строки файла без чтения всего журнала целиком."""
    size = os.path.getsize(path)
    with open(path, "rb") as handle:
        if size > chunk:
            handle.seek(size - chunk)
            handle.readline()  # отбрасываем обрезанную строку
        payload = handle.read()
    return payload.decode("utf-8", "replace").splitlines()


def read_codex_token_count(path: str) -> dict | None:
    """Последнее событие token_count из rollout-журнала."""
    if not path or not os.path.exists(path):
        return None
    for attempt in (512 * 1024, None):
        lines = _tail_lines(path) if attempt else open(
            path, encoding="utf-8", errors="replace",
        ).read().splitlines()
        for line in reversed(lines):
            if '"token_count"' not in line:
                continue
            try:
                payload = json.loads(line).get("payload", {})
            except (json.JSONDecodeError, AttributeError):
                continue
            if payload.get("type") == "token_count":
                return payload
        if attempt is None:
            break
    return None


def codex_context_from_payload(payload: dict | None) -> ContextUsage | None:
    """Контекст последнего запроса Codex: токены против окна модели."""
    if not payload:
        return None
    info = payload.get("info") or {}
    window = info.get("model_context_window") or 0
    last = (info.get("last_token_usage") or {}).get("total_tokens") or 0
    if not window or not last:
        return None
    return ContextUsage(
        used_tokens=last,
        total_tokens=window,
        percent=round(last / window * 100, 1),
        approximate=True,
    )


def codex_limits_from_payload(payload: dict | None) -> list[LimitWindow]:
    """Фолбэк по лимитам, если `/status` не открылся: снимок из журнала."""
    if not payload:
        return []
    rate = payload.get("rate_limits") or {}
    limits = []
    for key in ("primary", "secondary"):
        window = rate.get(key)
        if not isinstance(window, dict) or window.get("used_percent") is None:
            continue
        limits.append(LimitWindow(
            name=_window_label(window.get("window_minutes")),
            used_percent=round(float(window["used_percent"]), 1),
        ))
    return limits


def _window_label(minutes) -> str:
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return "Лимит"
    if minutes % 10080 == 0:
        return "Неделя" if minutes == 10080 else f"{minutes // 10080} нед."
    if minutes % 1440 == 0:
        return f"{minutes // 1440} сут."
    if minutes % 60 == 0:
        return f"{minutes // 60} ч."
    return f"{minutes} мин."


# ---------------------------------------------------------------------------
# Claude Code: реестр сессий и транскрипт
# ---------------------------------------------------------------------------

def find_claude_session(pane_id: str, sessions_dir: str = CLAUDE_SESSIONS_DIR) -> dict | None:
    """Запись ~/.claude/sessions/<pid>.json, принадлежащая этому tmux pane."""
    if not pane_id:
        return None
    best = None
    for path in glob.glob(os.path.join(sessions_dir, "*.json")):
        try:
            with open(path, encoding="utf-8") as handle:
                record = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        tmux = record.get("tmux") or ""
        if not isinstance(tmux, str) or not tmux.endswith(f".{pane_id}"):
            continue
        if best is None or record.get("updatedAt", 0) > best.get("updatedAt", 0):
            best = record
    return best


def claude_transcript_path(record: dict, projects_dir: str = CLAUDE_PROJECTS_DIR) -> str:
    """Путь к транскрипту сессии по её cwd и id (кодировка как у Claude Code)."""
    session_id, cwd = record.get("sessionId"), record.get("cwd")
    if not session_id or not cwd or not _SESSION_ID_RE.match(session_id):
        return ""
    encoded = re.sub(r"[^a-zA-Z0-9]", "-", cwd)
    return os.path.join(projects_dir, encoded, f"{session_id}.jsonl")


# "Opus 5 (1M context) with xhigh effort · Claude Max" — единственное место,
# где CLI печатает размер окна; в транскрипте его нет.
_CC_WINDOW_RE = re.compile(r"\(\s*([\d.]+)\s*([kKmM])\s+context\s*\)")


def claude_context_window(pane_output: str = "", model_id: str = "") -> int:
    """Размер окна контекста Claude или 0, если его нельзя установить точно.

    Угадывать нельзя: у одной и той же модели бывает 200k и 1M, а ошибка
    превращает 14% занятого контекста в 72%.
    """
    match = _CC_WINDOW_RE.search(pane_output or "")
    if match:
        return parse_token_count(match.group(1) + match.group(2))
    if "[1m]" in (model_id or "").lower():
        return CLAUDE_LONG_WINDOW
    return 0


def read_claude_transcript_context(path: str, window: int = 0) -> ContextUsage | None:
    """Оценка контекста по последнему ответу модели в транскрипте (чтение с хвоста файла)."""
    if not path or not os.path.exists(path):
        return None
    usage, model = None, ""
    try:
        for attempt in (512 * 1024, None):
            if attempt:
                lines = _tail_lines(path, attempt)
            else:
                with open(path, encoding="utf-8", errors="replace") as full_handle:
                    lines = full_handle.read().splitlines()
            for line in reversed(lines):
                if '"usage"' not in line:
                    continue
                try:
                    message = (json.loads(line).get("message") or {})
                except (json.JSONDecodeError, AttributeError):
                    continue
                if isinstance(message, dict) and isinstance(message.get("usage"), dict):
                    usage, model = message["usage"], message.get("model") or model
                    break
            if usage or attempt is None:
                break
    except OSError:
        return None
    if not usage:
        return None

    used = sum(int(usage.get(key) or 0) for key in (
        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
    ))
    if not used:
        return None
    total = window or claude_context_window(model_id=model)
    return ContextUsage(
        used_tokens=used,
        total_tokens=total,
        percent=round(used / total * 100, 1) if total else 0.0,
        approximate=True,
    )


def claude_stats_from_statusline(status_payload: dict | None, effort: str = "") -> SessionStats | None:
    """Мгновенная сборка SessionStats из живого statusLine Claude Code (0 сек, без скролла TUI)."""
    if not isinstance(status_payload, dict) or not status_payload:
        return None
    ctx_raw = status_payload.get("context_window") or {}
    limits_raw = status_payload.get("rate_limits") or {}
    context = None
    size = int(ctx_raw.get("size") or 0)
    used_pct = ctx_raw.get("used_percentage")
    if size > 0 and isinstance(used_pct, (int, float)):
        used_tokens = round(size * float(used_pct) / 100.0)
        context = ContextUsage(
            used_tokens=used_tokens,
            total_tokens=size,
            percent=round(float(used_pct), 1),
            approximate=True,
        )
    limits: list[LimitWindow] = []
    for key, label in (("five_hour", "Сессия (5ч)"), ("seven_day", "Неделя")):
        win = limits_raw.get(key)
        if not isinstance(win, dict) or not isinstance(win.get("used_percentage"), (int, float)):
            continue
        resets_str = ""
        if win.get("resets_at"):
            try:
                dt = datetime.fromtimestamp(float(win["resets_at"])).astimezone()
                resets_str = dt.strftime("%d.%m %H:%M")
            except (TypeError, ValueError, OSError):
                resets_str = ""
        limits.append(LimitWindow(
            name=label,
            used_percent=round(float(win["used_percentage"]), 1),
            resets=resets_str,
        ))
    if not context and not limits:
        return None
    return SessionStats(
        agent="claude",
        model=str(status_payload.get("display_name") or status_payload.get("model_id") or ""),
        effort=effort or str(status_payload.get("effort") or ""),
        session_id=str(status_payload.get("session_id") or ""),
        context=context,
        limits=limits,
    )


def antigravity_quota_from_statusline(quota: dict | None) -> list[str]:
    """Format live quota map directly from Antigravity statusLine payload (0ms, no CLI spawn)."""
    if not isinstance(quota, dict) or not quota:
        return []
    now = datetime.now(timezone.utc)
    names = {
        "gemini-5h": ("Gemini Models", "5 часов"),
        "gemini-weekly": ("Gemini Models", "Неделя"),
        "3p-5h": ("Claude & GPT", "5 часов"),
        "3p-weekly": ("Claude & GPT", "Неделя"),
    }
    grouped: dict[str, list[str]] = {}
    for key, bucket in quota.items():
        if not isinstance(bucket, dict):
            continue
        rem = bucket.get("remaining_fraction")
        if not isinstance(rem, (int, float)) or not 0 <= rem <= 1:
            continue
        resets = ""
        reset_iso = bucket.get("reset_time")
        if isinstance(reset_iso, str) and reset_iso:
            try:
                norm = re.sub(r"\.(\d+)(?=Z|[+-]\d{2}:\d{2}$)", lambda m: "." + m[1][:6].ljust(6, "0"), reset_iso)
                dt = datetime.fromisoformat(norm.replace("Z", "+00:00"))
                if dt > now:
                    resets = dt.astimezone().strftime(" · сброс %d.%m %H:%M")
            except ValueError:
                pass
        grp, win_label = names.get(key, ("Квоты", key))
        pct = max(0.0, float(rem) * 100.0)
        amt = f"{pct:.1f}".removesuffix(".0")
        grouped.setdefault(grp, []).append(f"{win_label} · {amt}% {progress_bar(pct, 6)}{resets}")
    if not grouped:
        return []
    lines = ["📈 Остаток лимитов"]
    for grp, items in grouped.items():
        lines.append(grp)
        lines.extend(items)
    return lines


# ---------------------------------------------------------------------------
# Сообщение для Telegram
# ---------------------------------------------------------------------------

_AGENT_TITLE = {"claude": "Claude Code", "codex": "Codex"}


def antigravity_quota_lines(payload: dict | None) -> list[str]:
    """Format the remaining account quotas reported by agy usage --json."""
    if not isinstance(payload, dict) or payload.get("status") != "SUCCESS":
        return []
    command = payload.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return []

    def label(value):
        if not isinstance(value, str):
            return ""
        printable = "".join(c for c in value if c.isprintable() or c.isspace())
        return " ".join(printable.split())[:72]

    now = datetime.now(timezone.utc)
    periods = {"5h": "5 часов", "weekly": "Неделя"}
    seen = set()
    grouped = {}
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            continue
        name = label(group.get("name"))
        for bucket in group["buckets"]:
            if not isinstance(bucket, dict):
                continue
            identifier = label(bucket.get("id"))
            remaining = bucket.get("remaining_fraction")
            reset = bucket.get("reset_time")
            if (not identifier or identifier in seen or type(remaining) not in (int, float)
                    or not 0 <= remaining <= 1 or not isinstance(reset, str)):
                continue
            try:
                # The CLI emits RFC 3339 nanoseconds; older macOS Python
                # implementations of fromisoformat accept only microseconds.
                reset = re.sub(r"\.(\d+)(?=Z|[+-]\d{2}:\d{2}$)",
                               lambda m: "." + m[1][:6].ljust(6, "0"), reset)
                date = datetime.fromisoformat(reset.replace("Z", "+00:00"))
                if date.tzinfo is None:
                    continue
                untouched = remaining == 1 and date.timestamp() == 0
                if not untouched and date <= now:
                    continue
                resets = "" if untouched else date.astimezone().strftime(" · сброс %d.%m %H:%M")
            except (ValueError, OverflowError, OSError):
                continue

            period = label(bucket.get("window"))
            window = periods.get(period) or label(bucket.get("name")) or period or identifier
            percent = max(0, remaining * 100)
            amount = f"{percent:.1f}".removesuffix(".0")
            grouped.setdefault(name, []).append(f"{window} · {amount}% {progress_bar(percent, 6)}{resets}")
            seen.add(identifier)
            if len(seen) > 128:
                return []

    if not grouped:
        return []
    lines = ["📈 Остаток лимитов"]
    for name, windows in grouped.items():
        if name:
            lines.append(name)
        lines.extend(windows)
    return lines


def antigravity_context(status):
    prefix = "🧠 Контекст"
    context = status.get("context_window")
    if not context:
        return f"{prefix} · данных от CLI пока нет"
    if context.get("awaiting_response"):
        return f"{prefix} · замер появится после первого ответа"
    used = format(context["used_tokens_estimate"], ",").replace(",", " ")
    size = format(context["size"], ",").replace(",", " ")
    remaining = context["remaining_percentage"]
    used_percent = 100 - remaining

    def percent(value):
        return f"{value:.2f}".rstrip("0").rstrip(".").replace(".", ",") + "%"

    return "\n".join((
        f"{prefix} · осталось {percent(remaining)}",
        f"{progress_bar(used_percent)}  {percent(used_percent)} занято",
        f"≈{used} из {size} токенов",
    ))


def render_stats(stats: SessionStats) -> str:
    """Markdown-сообщение для Telegram: заголовок, контекст, лимиты."""
    head = [_AGENT_TITLE.get(stats.agent, stats.agent)]
    head += [part for part in (stats.model, stats.effort, stats.plan) if part]
    lines = ["📊 *" + " · ".join(head) + "*"]

    if stats.context:
        context = stats.context
        mark = "≈" if context.approximate else ""
        lines.append("")
        if context.total_tokens:
            lines.append(
                f"🧠 Контекст {mark}{context.percent:g}% — "
                f"{format_tokens(context.used_tokens)} из {format_tokens(context.total_tokens)}"
            )
            lines.append(f"`{progress_bar(context.percent)}`")
        else:
            lines.append(
                f"🧠 Контекст {mark}{format_tokens(context.used_tokens)} токенов "
                "(размер окна не определён)"
            )
        top = [f"{name} {format_tokens(value)}" for name, value in context.breakdown if value]
        if top:
            lines.append("• " + " · ".join(top[:5]))
    else:
        lines.append("")
        lines.append("🧠 Контекст: нет данных")

    lines.append("")
    if stats.limits:
        lines.append("📈 *Лимиты*")
        group = ""
        for limit in stats.limits:
            if limit.group and limit.group != group:
                lines.append(f"_{limit.group}_")
            group = limit.group
            resets = f" · сброс {limit.resets}" if limit.resets else ""
            lines.append(
                f"`{progress_bar(limit.used_percent)}` {limit.used_percent:g}% — "
                f"{limit.name}{resets}"
            )
    else:
        lines.append("📈 Лимиты: нет данных")

    for note in stats.notes:
        lines.append("")
        lines.append(f"⚠️ {note}")
    return "\n".join(lines)
