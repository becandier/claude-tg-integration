#!/usr/bin/env python3
"""User preferences, sticky default presets, MRU projects, and instant model catalogs."""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import tempfile
import time
from typing import Any

import agy_models
import tg_resume
import tg_sessions

STATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state")
DEFAULT_PREFS_FILE = os.path.join(STATE_DIR, "prefs.json")
PREFS_FILE = DEFAULT_PREFS_FILE


def _active_prefs_file() -> str:
    if PREFS_FILE != DEFAULT_PREFS_FILE:
        return PREFS_FILE
    sessions_dir = os.path.dirname(os.path.abspath(tg_sessions.SESSIONS_FILE))
    return os.path.join(sessions_dir, "prefs.json")
CODEX_MODELS_CACHE = os.path.expanduser("~/.codex/models_cache.json")
PROJECTS_ROOT = os.path.expanduser("~/projects")
HOME_DIR = os.path.expanduser("~")

DEFAULT_AGENT_PRESETS: dict[str, dict[str, str]] = {
    "claude": {"model": "opus", "effort": "xhigh"},
    "codex": {"model": "gpt-6.2-sol", "effort": "high"},
    "antigravity": {"model": "gemini-4-carbon-high", "effort": "high"},
}

CLAUDE_FAST_MODELS = [
    ("opus", "Opus"),
    ("sonnet", "Sonnet"),
    ("fable", "Fable"),
    ("haiku", "Haiku"),
]
CLAUDE_FAST_EFFORTS = ["low", "medium", "high", "xhigh", "max", "ultracode"]
CODEX_FALLBACK_MODELS = [
    ("gpt-6.2-sol", "gpt-6.2-sol", ["low", "medium", "high", "xhigh", "max", "ultra"]),
    ("gpt-6.2-astra", "gpt-6.2-astra", ["low", "medium", "high", "xhigh", "max", "ultra"]),
    ("gpt-6-sol", "gpt-6-sol", ["low", "medium", "high", "xhigh"]),
    ("gpt-5.6-sol", "gpt-5.6-sol", ["low", "medium", "high", "xhigh"]),
]

_codex_cache_state: dict[str, Any] = {"mtime": 0.0, "entries": []}


def _load_unlocked() -> dict[str, Any]:
    try:
        with open(_active_prefs_file(), encoding="utf-8") as handle:
            data = json.load(handle)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def _write_atomic(data: dict[str, Any]) -> None:
    target = os.path.abspath(_active_prefs_file())
    directory = os.path.dirname(target)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix="prefs_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1)
        os.rename(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _with_lock(fn):
    target = os.path.abspath(_active_prefs_file())
    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
    with open(target + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = _load_unlocked()
        result = fn(data)
        _write_atomic(data)
        return result


def path_to_project_token(abs_path: str, projects_root: str = PROJECTS_ROOT, home_dir: str = HOME_DIR) -> str:
    """Convert an absolute project path into the relative token used by Launchpad/callbacks."""
    if not abs_path:
        return ""
    real = os.path.realpath(abs_path)
    real_root = os.path.realpath(projects_root)
    real_home = os.path.realpath(home_dir)
    if real == real_home:
        return "__home__"
    if real == real_root:
        return "__projects__"
    try:
        if os.path.commonpath((real_root, real)) == real_root:
            return os.path.relpath(real, real_root)
    except ValueError:
        pass
    return ""


def project_display_name(rel_token: str) -> str:
    """Full project directory name (NEVER shortened to 1 char!)."""
    if rel_token == "__home__":
        return "home (~)"
    if rel_token == "__projects__":
        return "projects"
    return os.path.basename(rel_token.rstrip("/")) or rel_token


def _seed_from_resume(data: dict[str, Any], projects_root: str = PROJECTS_ROOT) -> bool:
    """Seed MRU projects and last preset from existing resume.json history on first run."""
    if data.get("seeded_from_resume"):
        return False
    records = tg_resume.all_records()
    ordered = sorted(
        (rec for rec in records.values() if isinstance(rec, dict)),
        key=lambda r: float(r.get("updated_at") or 0.0),
        reverse=True,
    )
    mru: list[dict[str, Any]] = list(data.get("recent_projects") or [])
    seen = {item.get("rel") for item in mru if isinstance(item, dict)}
    for rec in ordered:
        proj = rec.get("project") or ""
        if not proj or not os.path.isdir(proj):
            continue
        rel = path_to_project_token(proj, projects_root=projects_root)
        if not rel or rel in seen:
            continue
        seen.add(rel)
        mru.append({"rel": rel, "ts": float(rec.get("updated_at") or time.time())})
        if len(mru) >= 16:
            break
    data["recent_projects"] = mru
    if not data.get("last_preset") and ordered:
        top = ordered[0]
        agent = str(top.get("agent") or "claude")
        if agent in DEFAULT_AGENT_PRESETS:
            defaults = DEFAULT_AGENT_PRESETS[agent]
            model = _normalize_seed_model(agent, str(top.get("model") or "")) or defaults["model"]
            effort = str(top.get("effort") or "").lower() or defaults["effort"]
            data["last_preset"] = {"agent": agent, "model": model, "effort": effort}
    data["seeded_from_resume"] = True
    return True


def _normalize_seed_model(agent: str, model: str) -> str:
    model = model.strip()
    if not model:
        return ""
    if agent == "claude":
        first = model.split()[0].lower()
        return first if first in {"opus", "sonnet", "fable", "haiku"} else ""
    if " " in model:
        return ""
    return model


def load_prefs(projects_root: str = PROJECTS_ROOT) -> dict[str, Any]:
    data = _load_unlocked()
    if not data.get("seeded_from_resume"):
        def _init(d):
            _seed_from_resume(d, projects_root=projects_root)
            return dict(d)
        data = _with_lock(_init)
    return data


def get_active_preset() -> dict[str, Any]:
    """Return `{agent, model, effort, pinned}` for 1-tap launch."""
    data = load_prefs()
    pinned = data.get("pinned_preset")
    if isinstance(pinned, dict) and pinned.get("agent") in DEFAULT_AGENT_PRESETS:
        agent = pinned["agent"]
        base = {**DEFAULT_AGENT_PRESETS[agent], **(data.get("agent_presets", {}).get(agent) or {})}
        return {
            "agent": agent,
            "model": pinned.get("model") or base["model"],
            "effort": pinned.get("effort") or base["effort"],
            "pinned": True,
        }
    last = data.get("last_preset")
    if isinstance(last, dict) and last.get("agent") in DEFAULT_AGENT_PRESETS:
        agent = last["agent"]
        base = {**DEFAULT_AGENT_PRESETS[agent], **(data.get("agent_presets", {}).get(agent) or {})}
        return {
            "agent": agent,
            "model": last.get("model") or base["model"],
            "effort": last.get("effort") or base["effort"],
            "pinned": False,
        }
    return {"agent": "claude", **DEFAULT_AGENT_PRESETS["claude"], "pinned": False}


def get_agent_preset(agent: str) -> dict[str, str]:
    """Return `{model, effort}` remembered for a specific agent (`/newclaude`, `/newcodex`, `/newgemini`)."""
    agent = agent if agent in DEFAULT_AGENT_PRESETS else "claude"
    data = load_prefs()
    pinned = data.get("pinned_preset")
    if isinstance(pinned, dict) and pinned.get("agent") == agent:
        return {
            "model": pinned.get("model") or DEFAULT_AGENT_PRESETS[agent]["model"],
            "effort": pinned.get("effort") or DEFAULT_AGENT_PRESETS[agent]["effort"],
        }
    saved = (data.get("agent_presets") or {}).get(agent) or {}
    return {
        "model": saved.get("model") or DEFAULT_AGENT_PRESETS[agent]["model"],
        "effort": saved.get("effort") or DEFAULT_AGENT_PRESETS[agent]["effort"],
    }


def update_preset(agent: str, model: str | None = None, effort: str | None = None) -> dict[str, Any]:
    """Update the active selection (and per-agent memory); also updates pinned preset if pinned."""
    if agent not in DEFAULT_AGENT_PRESETS:
        agent = "claude"

    def _do(data: dict[str, Any]) -> dict[str, Any]:
        _seed_from_resume(data)
        agent_map = data.setdefault("agent_presets", {})
        cur_agent = {**DEFAULT_AGENT_PRESETS[agent], **(agent_map.get(agent) or {})}
        if model is not None:
            cur_agent["model"] = model
        if effort is not None:
            cur_agent["effort"] = effort
        agent_map[agent] = cur_agent
        preset = {"agent": agent, "model": cur_agent["model"], "effort": cur_agent["effort"]}
        data["last_preset"] = preset
        if isinstance(data.get("pinned_preset"), dict):
            data["pinned_preset"] = dict(preset)
            return {**preset, "pinned": True}
        return {**preset, "pinned": False}

    return _with_lock(_do)


def toggle_pin_preset() -> dict[str, Any]:
    """Toggle pinning the current preset as fixed default vs auto-remembering last used."""
    def _do(data: dict[str, Any]) -> dict[str, Any]:
        _seed_from_resume(data)
        if isinstance(data.get("pinned_preset"), dict):
            last = data["pinned_preset"]
            data["last_preset"] = dict(last)
            data["pinned_preset"] = None
            return {**last, "pinned": False}
        last = data.get("last_preset")
        if not isinstance(last, dict) or last.get("agent") not in DEFAULT_AGENT_PRESETS:
            last = {"agent": "claude", **DEFAULT_AGENT_PRESETS["claude"]}
            data["last_preset"] = dict(last)
        data["pinned_preset"] = dict(last)
        return {**last, "pinned": True}

    return _with_lock(_do)


def record_recent_project(rel_token: str, *, limit: int = 16) -> None:
    if not rel_token:
        return

    def _do(data: dict[str, Any]) -> None:
        _seed_from_resume(data)
        now = time.time()
        items = [
            item for item in (data.get("recent_projects") or [])
            if isinstance(item, dict) and item.get("rel") and item.get("rel") != rel_token
        ]
        items.insert(0, {"rel": rel_token, "ts": now})
        data["recent_projects"] = items[:limit]

    _with_lock(_do)


def get_recent_projects(limit: int = 6, *, projects_root: str = PROJECTS_ROOT, home_dir: str = HOME_DIR) -> list[str]:
    data = load_prefs(projects_root=projects_root)
    valid: list[str] = []
    for item in data.get("recent_projects") or []:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("rel") or "")
        if not rel:
            continue
        if rel == "__home__" and os.path.isdir(home_dir):
            valid.append(rel)
        elif rel == "__projects__" and os.path.isdir(projects_root):
            valid.append(rel)
        elif os.path.isdir(os.path.join(projects_root, rel)):
            valid.append(rel)
        if len(valid) >= limit:
            break
    return valid


def save_launchpad_msg_id(message_id: int | None) -> None:
    def _do(data: dict[str, Any]) -> None:
        if message_id:
            data["general_launchpad_msg_id"] = int(message_id)
        else:
            data.pop("general_launchpad_msg_id", None)
    _with_lock(_do)


def get_launchpad_msg_id() -> int | None:
    val = load_prefs().get("general_launchpad_msg_id")
    return int(val) if isinstance(val, int) and val > 0 else None


# ---------------------------------------------------------------------------
# Prompt-First staging in General topic
# ---------------------------------------------------------------------------

def stage_general_prompt(
    *, text: str, user_msg_id: int, media_file_id: str | None = None,
    media_name: str | None = None, media_size: int | None = None, media_label: str | None = None,
) -> str:
    token = secrets.token_hex(5)
    now = time.time()

    def _do(data: dict[str, Any]) -> None:
        prompts = data.setdefault("pending_prompts", {})
        # Prune stale prompts older than 24h
        for k in [k for k, v in prompts.items() if not isinstance(v, dict) or now - float(v.get("ts") or 0) > 86400]:
            prompts.pop(k, None)
        prompts[token] = {
            "text": text,
            "user_msg_id": int(user_msg_id),
            "media_file_id": media_file_id,
            "media_name": media_name,
            "media_size": media_size,
            "media_label": media_label,
            "ts": now,
        }

    _with_lock(_do)
    return token


def get_staged_prompt(token: str) -> dict[str, Any] | None:
    prompts = load_prefs().get("pending_prompts") or {}
    item = prompts.get(token)
    return dict(item) if isinstance(item, dict) else None


def pop_staged_prompt(token: str) -> dict[str, Any] | None:
    def _do(data: dict[str, Any]) -> dict[str, Any] | None:
        prompts = data.get("pending_prompts") or {}
        item = prompts.pop(token, None)
        return dict(item) if isinstance(item, dict) else None
    return _with_lock(_do)


# ---------------------------------------------------------------------------
# Instant Cached Model & Effort Catalogs (0ms UI transitions)
# ---------------------------------------------------------------------------

def codex_cached_models(cache_path: str = CODEX_MODELS_CACHE) -> list[tuple[str, str, list[str]]]:
    """Read Codex models & supported reasoning efforts from ~/.codex/models_cache.json in <1ms."""
    try:
        st = os.stat(cache_path)
        if _codex_cache_state["entries"] and _codex_cache_state["mtime"] == st.st_mtime:
            return list(_codex_cache_state["entries"])
        raw = json.loads(open(cache_path, encoding="utf-8").read())
        entries: list[tuple[str, str, list[str]]] = []
        for item in raw.get("models") or []:
            if not isinstance(item, dict):
                continue
            if item.get("visibility") not in ("list", None):
                continue
            slug = str(item.get("slug") or "").strip()
            if not slug:
                continue
            display = str(item.get("display_name") or slug).strip()
            levels: list[str] = []
            for lvl in item.get("supported_reasoning_levels") or []:
                effort = lvl.get("effort") if isinstance(lvl, dict) else lvl
                if isinstance(effort, str) and effort in ("low", "medium", "high", "xhigh", "max", "ultra"):
                    levels.append(effort)
            if not levels:
                levels = ["low", "medium", "high", "xhigh"]
            entries.append((slug, display, levels))
        if entries:
            _codex_cache_state.update(mtime=st.st_mtime, entries=entries)
            return entries
    except (OSError, ValueError, TypeError):
        pass
    return list(CODEX_FALLBACK_MODELS)


def fast_models_for_agent(agent: str) -> list[dict[str, Any]]:
    """Return `[{slug, label, efforts, default_effort}]` from memory/disk cache without CLI subprocesses."""
    if agent == "claude":
        return [
            {"slug": slug, "label": label, "efforts": list(CLAUDE_FAST_EFFORTS), "default_effort": "xhigh"}
            for slug, label in CLAUDE_FAST_MODELS
        ]
    if agent == "codex":
        return [
            {
                "slug": slug,
                "label": slug,
                "efforts": efforts,
                "default_effort": "high" if "high" in efforts else efforts[-1],
            }
            for slug, _disp, efforts in codex_cached_models()
        ]
    # Antigravity: read cached catalog; if cold, trigger async warm and return sensible defaults immediately
    _, models, _ = agy_models._load_catalog_cache()
    if not models:
        agy_models.warm_model_catalog_async()
        return [
            {"slug": "gemini-4-carbon-high", "label": "Gemini 4 Carbon", "efforts": ["low", "medium", "high"], "default_effort": "high",
             "tier_slugs": {"low": "gemini-4-carbon-low", "medium": "gemini-4-carbon-medium", "high": "gemini-4-carbon-high"}},
            {"slug": "gemini-4-neon-xhigh", "label": "Gemini 4 Neon", "efforts": ["low", "medium", "high", "xhigh"], "default_effort": "xhigh",
             "tier_slugs": {"low": "gemini-4-neon-low", "medium": "gemini-4-neon-medium", "high": "gemini-4-neon-high", "xhigh": "gemini-4-neon-xhigh"}},
            {"slug": "gemini-pro-orchestrator", "label": "Orchestrator (Carbon)", "efforts": [], "default_effort": ""},
        ]
    groups = agy_models.model_groups(models)
    result: list[dict[str, Any]] = []
    for choices in groups.values():
        if all(c.effort for c in choices):
            tier_slugs = {c.effort: c.slug for c in choices}
            efforts = [c.effort for c in choices]
            pref_effort = "high" if "high" in tier_slugs else efforts[-1]
            result.append({
                "slug": tier_slugs[pref_effort],
                "family": choices[0].family,
                "label": choices[0].group_label,
                "efforts": efforts,
                "default_effort": pref_effort,
                "tier_slugs": tier_slugs,
            })
        else:
            for c in choices:
                result.append({
                    "slug": c.slug,
                    "label": c.label,
                    "efforts": [c.effort] if c.effort else [],
                    "default_effort": c.effort or "",
                })
    return result


def resolve_agy_slug_for_effort(model_slug: str, effort: str) -> tuple[str, str]:
    """Ensure bundled Antigravity slugs (`gemini-4-carbon-high`) match the selected effort tier."""
    if not model_slug:
        return "", effort
    for entry in fast_models_for_agent("antigravity"):
        tier_slugs = entry.get("tier_slugs") or {}
        if model_slug == entry["slug"] or model_slug in tier_slugs.values() or model_slug == entry.get("family"):
            if tier_slugs:
                chosen_effort = effort if effort in tier_slugs else entry["default_effort"]
                return tier_slugs[chosen_effort], chosen_effort
            return entry["slug"], entry.get("default_effort", "")
    return model_slug, effort
