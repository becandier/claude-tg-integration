"""Read literal assignments from the shared Telegram shell configuration."""

from pathlib import Path


def load_config(*, optional=False):
    path = Path.home() / ".claude" / "tg-integration" / "tg_config.sh"
    config = {}
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                config[key.strip()] = value.strip().strip('"').strip("'")
    except FileNotFoundError:
        if not optional:
            raise
    return config
