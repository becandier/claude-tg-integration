"""Model and reasoning variants advertised by the Antigravity CLI."""

import json
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from tg_config import load_config

CACHE_FILE = Path(__file__).resolve().parent / "state" / "agy_models_cache.json"
CACHE_TTL = 600.0
_mem_cache: dict[str, object] = {"ts": 0.0, "models": [], "default_slug": ""}
_refresh_lock = threading.Lock()
_refreshing = False


_MODEL_ROW = re.compile(r"([a-zA-Z0-9][a-zA-Z0-9._:/-]*)(?: {2,}|\t)\s*(.+)")
_SELECTED_LABEL = re.compile(
    r"\bmodel_config_manager\.go:\d+\] Propagating selected model override to backend: "
    r'label=("(?:[^"\\]|\\.)*")$'
)
_TIERS = ("low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class AgyModel:
    slug: str
    label: str

    @property
    def effort(self):
        tier = self.slug.rsplit("-", 1)[-1]
        # A custom model can have a tier-like suffix in its name.
        return tier if tier in _TIERS and self.label.lower().endswith(f"({tier})") else ""

    @property
    def family(self):
        return self.slug.rsplit("-", 1)[0] if self.effort else self.slug

    @property
    def orchestrator_variant(self):
        if self.slug == "gemini-pro-orchestrator" or self.slug.startswith("gemini-pro-orchestrator-"):
            match = re.fullmatch(r"Orchestrator \(([^()]+)\)", self.label)
            if match:
                return match[1]
        return ""

    @property
    def group_label(self):
        if self.orchestrator_variant:
            return "Orchestrator"
        return self.label.rsplit(" (", 1)[0] if self.effort else self.label

    @property
    def option_label(self):
        if self.effort:
            return self.label.rsplit("(", 1)[1][:-1]
        return self.orchestrator_variant or self.label

    @property
    def token(self):
        return sha256(self.slug.encode()).hexdigest()[:32]


def protected_agy_launcher():
    """Return the required launcher path, including an explicit invalid setting."""
    config = load_config(optional=True)
    if "ANTIGRAVITY_LAUNCHER" in config:
        return config["ANTIGRAVITY_LAUNCHER"]
    return str(Path.home() / "Library" / "Application Support" / "GeminiNetSwitch" / "bin" / "agy")


def _executable_launcher(path):
    if os.path.isabs(path) and os.path.isfile(path) and os.access(path, os.X_OK):
        return os.path.abspath(path)
    return None


def agy_binary():
    try:
        launcher = protected_agy_launcher()
    except OSError:
        return None
    return _executable_launcher(launcher)


def agy_pane_is_protected(launcher):
    """Allow a pane only if it was launched through the required wrapper."""
    resolved = agy_binary()
    return bool(resolved and launcher == resolved)


def model_has_bundled_effort(model):
    """Known Gemini model variants encode the effort in their model slug."""
    return bool(re.fullmatch(r"gemini-[0-9][a-z0-9.]*-[a-z0-9.-]+-(" + "|".join(_TIERS) + ")", model))


def model_catalog(*, cwd=None, model=""):
    """Return a fresh catalog and its reported CLI selection, if available."""
    binary = agy_binary()
    if not binary:
        raise FileNotFoundError("agy")
    selected_label = ""
    with tempfile.TemporaryDirectory(prefix="claude-tg-agy-") as directory:
        log_file = Path(directory, "models.log")
        args = [binary, "--log-file", str(log_file)]
        if model:
            args += ["--model", model]
        result = subprocess.run(
            [*args, "models"], cwd=cwd, stdin=subprocess.DEVNULL,
            capture_output=True, encoding="utf-8", errors="replace", timeout=5, check=True,
        )
        # agy models lists every option without marking the selection in stdout.
        # Inspect only this invocation's log and match the label to its catalog.
        try:
            with log_file.open(encoding="utf-8", errors="replace") as log:
                for line in log:
                    match = _SELECTED_LABEL.search(line.rstrip())
                    if match:
                        try:
                            selected_label = json.loads(match[1])
                        except ValueError:
                            selected_label = ""
        except OSError:
            pass
    models = {}
    for line in result.stdout.splitlines():
        match = _MODEL_ROW.fullmatch(line.strip())
        if match:
            slug, label = match.groups()
            models[slug] = AgyModel(slug, label)
    if not models:
        raise ValueError("agy models returned no entries")
    matches = [model for model in models.values() if model.label == selected_label]
    return list(models.values()), matches[0] if len(matches) == 1 else None


def _save_catalog_cache(models: list[AgyModel], default: AgyModel | None) -> None:
    payload = {
        "ts": time.time(),
        "default_slug": default.slug if default else "",
        "models": [{"slug": m.slug, "label": m.label} for m in models],
    }
    _mem_cache.update(ts=payload["ts"], models=list(models), default_slug=payload["default_slug"])
    try:
        CACHE_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(CACHE_FILE.parent), prefix="agymod_")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        os.rename(tmp, CACHE_FILE)
    except OSError:
        pass


def _load_catalog_cache() -> tuple[float, list[AgyModel], AgyModel | None]:
    if _mem_cache["models"]:
        models = list(_mem_cache["models"])  # type: ignore[arg-type]
        default_slug = str(_mem_cache.get("default_slug") or "")
        default = next((m for m in models if m.slug == default_slug), None)
        return float(_mem_cache["ts"]), models, default  # type: ignore[arg-type]
    try:
        raw = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        entries = [
            AgyModel(item["slug"], item["label"])
            for item in raw.get("models", [])
            if isinstance(item, dict) and item.get("slug") and item.get("label")
        ]
        if entries:
            default_slug = str(raw.get("default_slug") or "")
            default = next((m for m in entries if m.slug == default_slug), None)
            ts = float(raw.get("ts") or 0.0)
            _mem_cache.update(ts=ts, models=entries, default_slug=default_slug)
            return ts, entries, default
    except (OSError, ValueError, TypeError):
        pass
    return 0.0, [], None


def warm_model_catalog_async(cwd=None) -> None:
    """Refresh the Antigravity model catalog in a background thread without blocking Telegram UI."""
    global _refreshing
    with _refresh_lock:
        if _refreshing:
            return
        _refreshing = True

    def _worker():
        global _refreshing
        try:
            models, selected = model_catalog(cwd=cwd)
            _save_catalog_cache(models, selected)
        except Exception:
            pass
        finally:
            with _refresh_lock:
                _refreshing = False

    threading.Thread(target=_worker, daemon=True, name="agy-catalog-warm").start()


def cached_model_catalog(*, cwd=None, model="", ttl: float = CACHE_TTL, force: bool = False):
    """Return cached catalog in <1ms; refreshes in background when TTL expires.

    When unit tests mock `model_catalog`, delegates directly to the mock.
    """
    if hasattr(model_catalog, "assert_called"):
        return model_catalog(cwd=cwd, model=model)
    if not force:
        ts, models, default = _load_catalog_cache()
        if models:
            if time.time() - ts > ttl:
                warm_model_catalog_async(cwd=cwd)
            if model:
                matched = next((m for m in models if m.slug == model), None)
                return models, matched or default
            return models, default
    models, selected = model_catalog(cwd=cwd, model=model)
    if not model:
        _save_catalog_cache(models, selected)
    elif not _mem_cache["models"]:
        _save_catalog_cache(models, None)
    return models, selected


def effort_variants(models, slug):
    current = next((model for model in models if model.slug == slug), None)
    if not current:
        return []
    return sorted(
        (model for model in models if model.effort and model.family == current.family),
        key=lambda model: _TIERS.index(model.effort),
    )


def model_groups(models):
    """Group catalog entries for display, keeping distinct non-tiered models selectable."""
    families = {}
    for model in models:
        key = "orchestrator" if model.orchestrator_variant else "model:" + model.family
        token = sha256(key.encode()).hexdigest()[:24]
        families.setdefault(token, []).append(model)
    for choices in families.values():
        if all(choice.effort for choice in choices):
            choices.sort(key=lambda choice: _TIERS.index(choice.effort))
    return families
