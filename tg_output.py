"""Render agent replies for the Telegram Bot API."""

import html
import json
import os
import re
import sys
import urllib.parse
from xml.etree import ElementTree


_LOCAL_LINK_SCHEMES = ("file://", "vscode://", "cursor://", "antigravity://")
_INLINE_PLACEHOLDER_RE = re.compile(r"\x00INLINE(\d+)\x00")
_LINE_FRAGMENT_RE = re.compile(r"^L?(\d+)(?:C\d+)?(?:-L?(\d+)(?:C\d+)?)?$")
_HAS_LINE_REF_RE = re.compile(r"(?::\d+|#L\d+)")


def esc(text):
    """Экранирование HTML-спецсимволов."""
    return text.replace("&","&amp;").replace("<","&lt;").replace(">","&gt;")


def _extract_local_file_ref(url):
    """Извлекает (basename, ':start[-end]') из локального file:// / IDE URL."""
    raw_url = html.unescape(url)
    parsed = urllib.parse.urlsplit(raw_url)
    path = urllib.parse.unquote(parsed.path or "").rstrip("/")
    basename = os.path.basename(path) if path else ""
    line_suffix = ""
    frag = parsed.fragment or ""
    m = _LINE_FRAGMENT_RE.match(frag)
    if m:
        start, end = m.group(1), m.group(2)
        line_suffix = f":{start}-{end}" if end and end != start else f":{start}"
    return basename, line_suffix


def _plain_label_text(label, inline_codes):
    """Возвращает видимый текст label (раскрывая inline-code плейсхолдеры и теги)."""
    def _expand_inline(m):
        idx = int(m.group(1))
        if 0 <= idx < len(inline_codes):
            return inline_codes[idx]
        return ""
    expanded = _INLINE_PLACEHOLDER_RE.sub(_expand_inline, label)
    no_tags = re.sub(r"<[^>]+>", "", expanded)
    return html.unescape(no_tags).strip()


def _format_links(text, inline_codes):
    """Форматирует markdown-ссылки и укорачивает локальные file:// ссылки для Telegram."""
    def _push_inline_code(raw_text):
        idx = len(inline_codes)
        inline_codes.append(f"<code>{esc(raw_text)}</code>")
        return f"\x00INLINE{idx}\x00"

    def _replace_md_link(m):
        label, url = m.group(1), m.group(2)
        if not url.lower().startswith(_LOCAL_LINK_SCHEMES):
            return f"{label} ({url})"

        basename, line_suffix = _extract_local_file_ref(url)
        label_plain = _plain_label_text(label, inline_codes)
        if not basename:
            return label

        # Если сам текст ссылки — абсолютный путь (/Users/...) или file://..., укорачиваем его
        if label_plain.startswith("/") or label_plain.lower().startswith(_LOCAL_LINK_SCHEMES):
            short = f"{basename}{line_suffix}"
            only_inline = _INLINE_PLACEHOLDER_RE.fullmatch(label.strip())
            if only_inline:
                idx = int(only_inline.group(1))
                inline_codes[idx] = f"<code>{esc(short)}</code>"
                return label
            return _push_inline_code(short)

        # Если label уже содержит имя файла, убираем хвост (file:///...)
        if basename.lower() in label_plain.lower():
            if line_suffix and not _HAS_LINE_REF_RE.search(label_plain):
                only_inline = _INLINE_PLACEHOLDER_RE.fullmatch(label.strip())
                if only_inline:
                    idx = int(only_inline.group(1))
                    code_html = inline_codes[idx]
                    if code_html.endswith("</code>"):
                        inline_codes[idx] = f"{code_html[:-7]}{esc(line_suffix)}</code>"
                        return label
                return f"{label}{esc(line_suffix)}"
            return label

        # Описательная ссылка [подробнее](file:///.../foo.py#L10) -> подробнее (<code>foo.py:10</code>)
        return f"{label} ({_push_inline_code(basename + line_suffix)})"

    text = re.sub(r"\[([^\]]+)\]\(([^\)]+)\)", _replace_md_link, text)

    def _shorten_bare_file_url(m):
        raw_url = m.group(0)
        trailing = ""
        while raw_url and raw_url[-1] in ".,;:!?)":
            trailing = raw_url[-1] + trailing
            raw_url = raw_url[:-1]
        basename, line_suffix = _extract_local_file_ref(raw_url)
        if not basename:
            return m.group(0)
        return f"{_push_inline_code(basename + line_suffix)}{trailing}"

    text = re.sub(r"file:///[^\s<>]+", _shorten_bare_file_url, text)
    return text

def convert_md_to_tg_html(msg):
    # --- 1. Извлекаем блоки кода, заменяем плейсхолдерами ---
    code_blocks = []
    def save_code_block(m):
        lang = m.group(1) or ""
        code = m.group(2)
        escaped = esc(code.strip("\n"))
        if lang:
            block = f"<pre><code class=\"language-{esc(lang)}\">{escaped}</code></pre>"
        else:
            block = f"<pre><code>{escaped}</code></pre>"
        idx = len(code_blocks)
        code_blocks.append(block)
        return f"\x00CODEBLOCK{idx}\x00"
    msg = re.sub(r"```(\w*)\n?([\s\S]*?)```", save_code_block, msg)

    # --- 2. Извлекаем inline code ---
    inline_codes = []
    def save_inline(m):
        code = m.group(1)
        idx = len(inline_codes)
        inline_codes.append(f"<code>{esc(code)}</code>")
        return f"\x00INLINE{idx}\x00"
    msg = re.sub(r"`([^`\n]+)`", save_inline, msg)

    # --- 3. Экранируем HTML в оставшемся тексте ---
    msg = esc(msg)

    # --- 4. Таблицы: конвертируем в структурированный список ---
    def format_table(m):
        block = m.group(0)
        rows = []
        for line in block.strip().split("\n"):
            line = line.strip()
            if not line.startswith("|"):
                continue
            if re.match(r"^\|[-:\s|]+\|$", line):
                continue
            cells = [c.strip() for c in line.strip("|").split("|")]
            rows.append(cells)
        if len(rows) < 2:
            return block
        header = rows[0]
        data = rows[1:]
        lines = []
        num_cols = len(header)
        for row in data:
            if num_cols == 2:
                col1 = row[0] if len(row) > 0 else ""
                col2 = row[1] if len(row) > 1 else ""
                if col2:
                    lines.append(f"\u25b8 {col1} \u2014 {col2}")
                else:
                    lines.append(f"\u25b8 {col1}")
            else:
                parts = []
                for i, cell in enumerate(row):
                    if cell:
                        h = header[i] if i < len(header) else ""
                        if h:
                            parts.append(f"{h}: {cell}")
                        else:
                            parts.append(cell)
                sep = ", "
                lines.append("\u25b8 " + sep.join(parts))
        content = "\n".join(lines)
        content = _format_links(content, inline_codes)
        content = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", content)
        content = re.sub(r"__(.+?)__", r"<b>\1</b>", content)
        content = re.sub(r"(?<!\w)\*([^\*\n]+?)\*(?!\w)", r"<i>\1</i>", content)
        content = re.sub(r"(?<!\w)_([^_\n]+?)_(?!\w)", r"<i>\1</i>", content)
        idx = len(code_blocks)
        code_blocks.append(f"<blockquote>{content}</blockquote>")
        return f"\x00CODEBLOCK{idx}\x00"
    msg = re.sub(r"(^\|.+\|$\n?){2,}", format_table, msg, flags=re.MULTILINE)

    # --- 5. Горизонтальные линии ---
    msg = re.sub(r"^-{3,}$", "", msg, flags=re.MULTILINE)

    # --- 6. Заголовки -> bold ---
    msg = re.sub(r"^#{1,6}\s+(.+)$", r"<b>\1</b>", msg, flags=re.MULTILINE)

    # --- 7. Ссылки [text](url): локальные file:// укорачиваем, внешние -> text (url) ---
    msg = _format_links(msg, inline_codes)

    # --- 8. Bold и italic ---
    msg = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", msg)
    msg = re.sub(r"__(.+?)__", r"<b>\1</b>", msg)
    msg = re.sub(r"(?<!\w)\*([^\*\n]+?)\*(?!\w)", r"<i>\1</i>", msg)
    msg = re.sub(r"(?<!\w)_([^_\n]+?)_(?!\w)", r"<i>\1</i>", msg)

    # --- 10. Убираем избыточные пустые строки ---
    msg = re.sub(r"\n{3,}", "\n\n", msg)

    # --- 11. Возвращаем code blocks и inline codes ---
    for idx, block in enumerate(code_blocks):
        msg = msg.replace(f"\x00CODEBLOCK{idx}\x00", block)
    for idx, code in enumerate(inline_codes):
        msg = msg.replace(f"\x00INLINE{idx}\x00", code)

    return msg.strip()


def _text_chunks(text, limit):
    """Split plain text on UTF-16 boundaries, preferring complete lines."""
    while text:
        if len(text) * 2 <= limit:
            yield text
            return
        candidate = text[:limit]
        candidate = candidate.encode("utf-16-le")[:limit * 2].decode("utf-16-le", errors="ignore")
        cut = len(candidate)
        if cut < len(text):
            newline = candidate.rfind("\n", cut // 2)
            if newline >= 0:
                cut = newline + 1
        yield text[:cut]
        text = text[cut:]


def _formatted_runs(node, wrappers=()):
    if node.text:
        yield node.text, wrappers
    for child in node:
        attrs = "".join(f' {k}="{html.escape(v, quote=True)}"' for k, v in child.attrib.items())
        tag = (f"<{child.tag}{attrs}>", f"</{child.tag}>")
        yield from _formatted_runs(child, (*wrappers, tag))
        if child.tail:
            yield child.tail, wrappers


def telegram_parts(response, limit=4096):
    """Yield (content, parse mode, plain fallback) within Telegram's text limit."""
    formatted = convert_md_to_tg_html(response)
    try:
        root = ElementTree.fromstring(f"<root>{formatted}</root>")
    except ElementTree.ParseError:
        for chunk in _text_chunks(response, limit):
            yield chunk, None, chunk
        return

    markup = []
    plain = []
    remaining = limit
    for value, wrappers in _formatted_runs(root):
        while value:
            if remaining < (2 if ord(value[0]) > 0xffff else 1):
                yield "".join(markup), "HTML", "".join(plain)
                markup, plain, remaining = [], [], limit
            chunk = next(_text_chunks(value, remaining))
            markup.append("".join(begin for begin, _ in wrappers))
            markup.append(html.escape(chunk, quote=False))
            markup.append("".join(end for _, end in reversed(wrappers)))
            plain.append(chunk)
            remaining -= len(chunk.encode("utf-16-le")) // 2
            value = value[len(chunk):]
    if plain:
        yield "".join(markup), "HTML", "".join(plain)
    elif response.strip():
        for chunk in _text_chunks(response, limit):
            yield chunk, None, chunk


if __name__ == "__main__":
    message = json.load(sys.stdin).get("last_assistant_message")
    if message:
        print(convert_md_to_tg_html(message))
