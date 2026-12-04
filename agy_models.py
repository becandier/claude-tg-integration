"""Model and reasoning variants advertised by the Antigravity CLI."""

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from hashlib import sha256


_MODEL_ROW = re.compile(r"([a-zA-Z0-9][a-zA-Z0-9._:/-]*)(?: {2,}|\t)\s*(.+)")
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


def agy_binary():
    binary = shutil.which("agy")
    if binary:
        return binary
    return shutil.which(os.path.expanduser("~/.local/bin/agy"))


def list_models(*, cwd=None):
    """Return a fresh catalog, or raise when discovery is unavailable."""
    binary = agy_binary()
    if not binary:
        raise FileNotFoundError("agy")
    result = subprocess.run(
        [binary, "models"], cwd=cwd, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=8, check=True,
    )
    models = {}
    for line in result.stdout.splitlines():
        match = _MODEL_ROW.fullmatch(line.strip())
        if match:
            slug, label = match.groups()
            models[slug] = AgyModel(slug, label)
    if not models:
        raise ValueError("agy models returned no entries")
    return list(models.values())


def effort_variants(models, slug):
    current = next((model for model in models if model.slug == slug), None)
    if not current:
        return []
    return sorted(
        (model for model in models if model.effort and model.family == current.family),
        key=lambda model: _TIERS.index(model.effort),
    )
