#!/bin/bash
# Wrapper Telegram-моста для LaunchAgent — загружает окружение пользователя
source ~/.zprofile 2>/dev/null
source ~/.zshrc 2>/dev/null
if [[ -n "${AGY_CLI_DISABLE_AUTO_UPDATE:-}" ]]; then
  tmux set-environment -g AGY_CLI_DISABLE_AUTO_UPDATE "$AGY_CLI_DISABLE_AUTO_UPDATE" 2>/dev/null || true
fi
if [[ -n "${AGY_CLI_AUTO_COMPACT_OVERRIDE:-}" ]]; then
  tmux set-environment -g AGY_CLI_AUTO_COMPACT_OVERRIDE "$AGY_CLI_AUTO_COMPACT_OVERRIDE" 2>/dev/null || true
fi
exec python3 -u ~/.claude/tg-integration/tg_reply_watcher.py
