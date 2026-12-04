"""Model and reasoning variants advertised by the Antigravity CLI."""

import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from tg_config import load_config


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
    def token(self):
        return sha256(self.slug.encode()).hexdigest()[:32]


def protected_agy_launcher():
    """Return the required launcher path, including an explicit invalid setting."""
    config = load_config(optional=True)
    if "ANTIGRAVITY_LAUNCHER" in config:
        return config["ANTIGRAVITY_LAUNCHER"]
    home = Path.home()
    support = home / "Library" / "Application Support" / "GeminiNetSwitch"
    panel = home / "Applications" / "Claude Network.app"
    if os.path.lexists(support) or os.path.lexists(panel):
        return str(support / "bin" / "agy")
    return None


def _executable_launcher(path):
    if os.path.isabs(path) and os.path.isfile(path) and os.access(path, os.X_OK):
        return os.path.abspath(path)
    return None


def agy_binary():
    try:
        launcher = protected_agy_launcher()
    except OSError:
        return None
    if launcher is not None:
        return _executable_launcher(launcher)
    return shutil.which("agy") or shutil.which(str(Path.home() / ".local" / "bin" / "agy"))


def agy_pane_is_protected(launcher):
    """Allow a pane only if it was launched through the required wrapper."""
    try:
        required = protected_agy_launcher()
    except OSError:
        return False
    if required is None:
        return True
    resolved = _executable_launcher(required)
    return bool(resolved and launcher == resolved)


def model_catalog(*, cwd=None):
    """Return a fresh catalog and its reported CLI selection, if available."""
    binary = agy_binary()
    if not binary:
        raise FileNotFoundError("agy")
    selected_label = ""
    with tempfile.TemporaryDirectory(prefix="claude-tg-agy-") as directory:
        log_file = Path(directory, "models.log")
        result = subprocess.run(
            [binary, "--log-file", str(log_file), "models"], cwd=cwd, stdin=subprocess.DEVNULL,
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


def effort_variants(models, slug):
    current = next((model for model in models if model.slug == slug), None)
    if not current:
        return []
    return sorted(
        (model for model in models if model.effort and model.family == current.family),
        key=lambda model: _TIERS.index(model.effort),
    )
