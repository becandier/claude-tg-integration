"""Перевод rich_message (форматированные сообщения Telegram, Bot API 10.1+) в Markdown.

Спецификация: https://core.telegram.org/bots/api#richmessage — RichMessage,
RichText и RichBlock*. Агенту нужен текст, поэтому оформление передаётся
Markdown-разметкой, а вложенные медиа — через resolver, который скачивает файл
и возвращает строку-ссылку. Неизвестные типы (Telegram добавляет новые) не
теряются: из них собираются поля text/blocks.
"""

# Блоки с медиа: тип блока -> (поле с объектом, подпись для агента, расширение по умолчанию)
RICH_MEDIA_BLOCKS = {
    "photo": ("photo", "Фото", ".jpg"),
    "video": ("video", "Видео", ".mp4"),
    "animation": ("animation", "GIF", ".mp4"),
    "audio": ("audio", "Аудио", ".mp3"),
    "document": ("document", None, ".bin"),
    "voice_note": ("voice_note", "Голосовое", ".ogg"),
}

_WRAP = {
    "bold": "**",
    "italic": "_",
    "strikethrough": "~~",
    "spoiler": "||",
    "marked": "==",
    "underline": "",
    "subscript": "",
    "superscript": "",
}


def rich_text(value):
    """RichText: строка, массив RichText или объект RichText* -> Markdown-строка."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(rich_text(v) for v in value)
    if not isinstance(value, dict):
        return ""
    kind = value.get("type")
    inner = rich_text(value.get("text"))
    if kind in _WRAP:
        mark = _WRAP[kind]
        if not inner.strip() or not mark:
            return inner
        return f"{mark}{inner}{mark}"
    if kind == "code":
        return f"`{inner}`" if inner else ""
    if kind == "url":
        url = value.get("url") or ""
        if not url or inner == url:
            return inner or url
        return f"[{inner}]({url})"
    if kind == "email_address":
        return inner or value.get("email_address", "")
    if kind == "phone_number":
        return inner or value.get("phone_number", "")
    if kind == "bank_card_number":
        return inner or value.get("bank_card_number", "")
    if kind == "ton_address":
        return inner or value.get("address", "")
    if kind == "mention":
        return inner or ("@" + value["username"] if value.get("username") else "")
    if kind == "hashtag":
        return inner or value.get("hashtag", "")
    if kind == "cashtag":
        return inner or value.get("cashtag", "")
    if kind == "bot_command":
        return inner or value.get("bot_command", "")
    if kind == "custom_emoji":
        return value.get("alternative_text", "")
    if kind == "mathematical_expression":
        expr = value.get("expression", "")
        return f"${expr}$" if expr else ""
    if kind == "button":
        return f"[кнопка: {_button_text(value.get('button'))}]"
    if kind == "anchor":
        return ""
    # text_mention, date_time, anchor_link, reference, reference_link и новые типы
    if inner:
        return inner
    return "".join(rich_text(v) for k, v in value.items() if k in ("blocks", "items"))


def _button_text(button):
    if not isinstance(button, dict):
        return ""
    for key in ("text", "label", "title"):
        if button.get(key):
            return rich_text(button[key])
    return ""


def _caption(caption):
    """RichBlockCaption или RichText -> строка «подпись — автор»."""
    if isinstance(caption, dict) and "type" not in caption and "text" in caption:
        text = rich_text(caption.get("text"))
        credit = rich_text(caption.get("credit"))
        return f"{text} — {credit}" if text and credit else text or credit
    return rich_text(caption)


def _cell(cell):
    if not isinstance(cell, dict):
        return ""
    text = rich_text(cell.get("text")).replace("\n", " ").replace("|", "\\|").strip()
    return f"**{text}**" if cell.get("is_header") and text else text


def _table(block):
    rows = [r for r in block.get("cells") or [] if isinstance(r, list)]
    lines = []
    caption = _caption(block.get("caption"))
    if caption:
        lines.append(caption)
    if not rows:
        return lines
    width = max(sum(max(int(c.get("colspan") or 1), 1) if isinstance(c, dict) else 1 for c in r) for r in rows)
    for index, row in enumerate(rows):
        cells = []
        for cell in row:
            cells.append(_cell(cell))
            span = cell.get("colspan") if isinstance(cell, dict) else 1
            cells.extend([""] * (max(int(span or 1), 1) - 1))
        cells.extend([""] * (width - len(cells)))
        lines.append("| " + " | ".join(cells) + " |")
        if index == 0:
            lines.append("|" + "---|" * width)
    return lines


def _render_blocks(blocks, resolver):
    lines = []
    for block in blocks or []:
        if isinstance(block, dict):
            lines.extend(_render_block(block, resolver))
    return lines


def _quote(lines):
    return [f"> {line}" if line else ">" for line in lines]


def _render_block(block, resolver):
    kind = block.get("type")
    if kind == "paragraph" or kind == "footer":
        text = rich_text(block.get("text"))
        return text.split("\n") if text else []
    if kind == "heading":
        size = block.get("size")
        level = min(max(int(size), 1), 6) if isinstance(size, int) else 2
        text = rich_text(block.get("text"))
        return [f"{'#' * level} {text}"] if text else []
    if kind == "pre":
        text = rich_text(block.get("text"))
        return [f"```{block.get('language') or ''}", *text.split("\n"), "```"]
    if kind == "divider":
        return ["---"]
    if kind == "mathematical_expression":
        expr = block.get("expression", "")
        return [f"$${expr}$$"] if expr else []
    if kind == "anchor":
        return []
    if kind == "list":
        return _list(block, resolver)
    if kind in ("blockquote", "expandable_blockquote"):
        inner = _render_blocks(block.get("blocks"), resolver)
        credit = rich_text(block.get("credit"))
        if credit:
            inner.append(f"— {credit}")
        return _quote(inner)
    if kind == "pullquote":
        inner = rich_text(block.get("text")).split("\n")
        credit = rich_text(block.get("credit"))
        if credit:
            inner.append(f"— {credit}")
        return _quote(inner)
    if kind == "thinking":
        text = rich_text(block.get("text"))
        return _quote(["💭 " + line for line in text.split("\n")]) if text else []
    if kind in ("collage", "slideshow"):
        lines = _render_blocks(block.get("blocks"), resolver)
        caption = _caption(block.get("caption"))
        return lines + ([caption] if caption else [])
    if kind == "table":
        return _table(block)
    if kind == "details":
        summary = rich_text(block.get("summary"))
        lines = [f"▸ **{summary}**"] if summary else []
        return lines + ["  " + line for line in _render_blocks(block.get("blocks"), resolver)]
    if kind == "map":
        loc = block.get("location") or {}
        lines = [f"[Карта: {loc.get('latitude')}, {loc.get('longitude')}]"]
        caption = _caption(block.get("caption"))
        return lines + ([caption] if caption else [])
    if kind == "buttons":
        names = [_button_text(b) for b in block.get("buttons") or []]
        return [f"[кнопки: {', '.join(n for n in names if n)}]"] if names else []
    if kind in RICH_MEDIA_BLOCKS:
        field, label, ext = RICH_MEDIA_BLOCKS[kind]
        media = block.get(field)
        if kind == "photo" and isinstance(media, list):
            media = media[-1] if media else None
        line = resolver(kind, media, label, ext) if resolver and isinstance(media, dict) else f"[{label or 'Файл'}]"
        caption = _caption(block.get("caption"))
        return [line] + ([caption] if caption else [])
    # Неизвестный тип блока: берём то, что похоже на содержимое.
    lines = []
    text = rich_text(block.get("text"))
    if text:
        lines.extend(text.split("\n"))
    lines.extend(_render_blocks(block.get("blocks"), resolver))
    if isinstance(block.get("items"), list):
        lines.extend(_list(block, resolver))
    return lines


def _list(block, resolver):
    lines = []
    for item in block.get("items") or []:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "•")
        if item.get("has_checkbox"):
            label = "[x]" if item.get("is_checked") else "[ ]"
        inner = _render_blocks(item.get("blocks"), resolver)
        first = inner[0] if inner else ""
        lines.append(f"{label} {first}".rstrip())
        pad = " " * (len(label) + 1)
        lines.extend(f"{pad}{line}" if line else "" for line in inner[1:])
    return lines


def rich_message_to_markdown(rich, resolver=None):
    """RichMessage -> Markdown. resolver(kind, media, label, ext) -> строка для медиаблока."""
    if isinstance(rich, dict):
        blocks = rich.get("blocks")
    elif isinstance(rich, list):
        blocks = rich
    else:
        return ""
    if not isinstance(blocks, list):
        return ""
    lines = _render_blocks(blocks, resolver)
    # Схлопываем подряд идущие пустые строки.
    out = []
    for line in lines:
        if not line.strip() and out and not out[-1].strip():
            continue
        out.append(line.rstrip())
    return "\n".join(out).strip()
