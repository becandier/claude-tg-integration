#!/bin/bash
# Claude Code Stop hook — итог работы в Telegram + reply_to + маршрутизация

[ -n "$CLAUDE_NO_TG" ] && exit 0

source "$HOME/.claude/tg-integration/tg_config.sh"
PROJECT=$(basename "$PWD")

INPUT=$(cat)

SUMMARY=$(printf '%s' "$INPUT" | python3 "$HOME/.claude/tg-integration/tg_output.py" 2>/dev/null)

if [ -z "$SUMMARY" ]; then
    _PANE_ID="${TMUX_PANE}"
    _STOP_FLAG="/tmp/claude_code_stopped_${_PANE_ID//[^a-zA-Z0-9]/_}"
    touch "$_STOP_FLAG"
    exit 0
fi

# Codex может вызвать и native Stop hook, и legacy notify для одного turn.
# Атомарный marker гарантирует ровно одну доставку; payload без turn_id пропускаем.
DEDUPE_MARKER=$(printf '%s' "$INPUT" | python3 "$HOME/.claude/tg-integration/tg_hook_dedupe.py" claim 2>/dev/null)
DEDUPE_STATUS=$?
if [ "$DEDUPE_STATUS" = "3" ]; then
    exit 0
fi
if [ "$DEDUPE_STATUS" != "0" ]; then
    DEDUPE_MARKER=""
fi

ESC_PROJECT=$(printf '%s' "$PROJECT" | sed 's/&/\&amp;/g;s/</\&lt;/g;s/>/\&gt;/g')
if [ -n "$TMUX" ]; then
    ICON="✅"
else
    ICON="⚠️"
fi
MSG=$(printf '(<b>%s</b>) %s\n\n%s' "$ESC_PROJECT" "$ICON" "$SUMMARY")

# Per-pane stop flag (notify hook проверяет его)
_PANE_ID="${TMUX_PANE}"
_STOP_FLAG="/tmp/claude_code_stopped_${_PANE_ID//[^a-zA-Z0-9]/_}"
touch "$_STOP_FLAG"

# reply_to если в tmux
REPLY_TO=""
TOPIC_ID=""
PANE_ID="${TMUX_PANE}"
if [ -n "$TMUX" ] && [ -n "$PANE_ID" ]; then
    REPLY_TO=$(python3 "$HELPER" get_reply_to "$PANE_ID" 2>/dev/null)
    TOPIC_ID=$(python3 "$HELPER" get_topic "$PANE_ID" 2>/dev/null)
fi

# Разбиваем сообщение на чанки <= 4096 символов с балансировкой парных HTML-тегов
CHUNKS_FILE=$(mktemp)
printf '%s' "$MSG" | python3 -c '
import sys, re, json

TG_LIMIT = 4096
PAIR_TAGS = ("b", "i", "u", "s", "code", "pre", "blockquote", "span", "a", "strong", "em", "ins", "strike", "del")
TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)([^>]*)>")

def split_with_balance(text, limit):
    chunks = []
    pos = 0
    pending_open = []
    while pos < len(text):
        remaining = text[pos:]
        prefix = "".join(f"<{name}{attrs}>" for _, name, attrs in pending_open)
        budget = limit - len(prefix)
        if len(remaining) <= budget:
            chunks.append(prefix + remaining)
            return chunks
        window = remaining[:budget]
        cut = window.rfind("\n\n")
        if cut < budget // 2:
            cut = window.rfind("\n")
        if cut < budget // 2:
            cut = window.rfind(" ")
        if cut <= 0:
            cut = budget
        local_stack = list(pending_open)
        i = 0
        while i < cut:
            m = TAG_RE.search(remaining, i, cut)
            if not m:
                break
            closing = m.group(1) == "/"
            name = m.group(2).lower()
            attrs = m.group(3)
            if name in PAIR_TAGS:
                if closing:
                    if local_stack and local_stack[-1][1] == name:
                        local_stack.pop()
                else:
                    local_stack.append((False, name, attrs))
            i = m.end()
        suffix = "".join(f"</{name}>" for _, name, _ in reversed(local_stack))
        chunks.append(prefix + remaining[:cut].rstrip() + suffix)
        pending_open = local_stack
        pos += cut
        while pos < len(text) and text[pos] in " \n\t":
            pos += 1
    return chunks

text = sys.stdin.read()
json.dump(split_with_balance(text, TG_LIMIT), sys.stdout, ensure_ascii=False)
' > "$CHUNKS_FILE"

NUM_CHUNKS=$(python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1]))))' "$CHUNKS_FILE")

LAST_MSG_ID=""
FIRST_MSG_ID=""
for i in $(seq 0 $((NUM_CHUNKS - 1))); do
    CHUNK=$(python3 -c 'import json,sys; sys.stdout.write(json.load(open(sys.argv[1]))[int(sys.argv[2])])' "$CHUNKS_FILE" "$i")

    CURL_ARGS=(
        -s --connect-timeout 5 --max-time 30
        -X POST "https://api.telegram.org/bot${TG_BOT_TOKEN}/sendMessage"
        -d "chat_id=${TG_CHAT_ID}"
        -d "parse_mode=HTML"
        --data-urlencode "text=$CHUNK"
    )

    if [ -z "$TMUX" ]; then
        CURL_ARGS+=(-d "disable_notification=true")
    fi

    if [ -n "$TOPIC_ID" ]; then
        CURL_ARGS+=(-d "message_thread_id=${TOPIC_ID}")
    fi

    if [ "$i" = "0" ] && [ -n "$REPLY_TO" ]; then
        CURL_ARGS+=(-d "reply_to_message_id=${REPLY_TO}" -d "allow_sending_without_reply=true")
    elif [ "$i" != "0" ] && [ -n "$LAST_MSG_ID" ]; then
        CURL_ARGS+=(-d "reply_to_message_id=${LAST_MSG_ID}" -d "allow_sending_without_reply=true")
    fi

    RESPONSE=$(curl "${CURL_ARGS[@]}")
    OK=$(printf '%s' "$RESPONSE" | python3 -c 'import sys,json
try:
    print(json.load(sys.stdin).get("ok", False))
except Exception:
    print(False)' 2>/dev/null)

    # Фолбэк: невалидный HTML → отправляем без parse_mode
    if [ "$OK" != "True" ]; then
        PLAIN=$(printf '%s' "$CHUNK" | python3 -c '
import sys, re
t = sys.stdin.read()
t = re.sub(r"<[^>]+>", "", t)
t = t.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", "\"")
sys.stdout.write(t)
')
        FALLBACK_ARGS=(
            -s --connect-timeout 5 --max-time 30
            -X POST "https://api.telegram.org/bot${TG_BOT_TOKEN}/sendMessage"
            -d "chat_id=${TG_CHAT_ID}"
            --data-urlencode "text=$PLAIN"
        )
        if [ -z "$TMUX" ]; then
            FALLBACK_ARGS+=(-d "disable_notification=true")
        fi
        if [ -n "$TOPIC_ID" ]; then
            FALLBACK_ARGS+=(-d "message_thread_id=${TOPIC_ID}")
        fi
        if [ "$i" = "0" ] && [ -n "$REPLY_TO" ]; then
            FALLBACK_ARGS+=(-d "reply_to_message_id=${REPLY_TO}" -d "allow_sending_without_reply=true")
        elif [ "$i" != "0" ] && [ -n "$LAST_MSG_ID" ]; then
            FALLBACK_ARGS+=(-d "reply_to_message_id=${LAST_MSG_ID}" -d "allow_sending_without_reply=true")
        fi
        RESPONSE=$(curl "${FALLBACK_ARGS[@]}")
    fi

    MSG_ID=$(printf '%s' "$RESPONSE" | python3 -c '
import sys, json
try:
    print(json.load(sys.stdin).get("result", {}).get("message_id", ""))
except Exception:
    pass
' 2>/dev/null)

    if [ -n "$MSG_ID" ]; then
        LAST_MSG_ID="$MSG_ID"
        if [ -z "$FIRST_MSG_ID" ]; then
            FIRST_MSG_ID="$MSG_ID"
        fi
    fi
done

rm -f "$CHUNKS_FILE"

if [ -z "$FIRST_MSG_ID" ] && [ -n "$DEDUPE_MARKER" ]; then
    python3 "$HOME/.claude/tg-integration/tg_hook_dedupe.py" release "$DEDUPE_MARKER" >/dev/null 2>&1
fi

if [ -n "$TMUX" ] && [ -n "$PANE_ID" ] && [ -n "$FIRST_MSG_ID" ]; then
    python3 "$HELPER" save_route "$FIRST_MSG_ID" "$PANE_ID" 2>/dev/null
fi
