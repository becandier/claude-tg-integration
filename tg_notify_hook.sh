#!/bin/bash
# Claude Code Notification hook — делегирует в единый обработчик tg_claude_hook.py
[ -n "$CLAUDE_NO_TG" ] && exit 0
exec python3 "$HOME/.claude/tg-integration/tg_claude_hook.py" hook
