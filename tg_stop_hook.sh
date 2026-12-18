#!/bin/bash
# Claude Code / Codex Stop hook — тонкая обёртка над единым Python-модулем доставки
[ -n "$CLAUDE_NO_TG" ] && exit 0
exec python3 "$HOME/.claude/tg-integration/tg_stop_hook.py"
