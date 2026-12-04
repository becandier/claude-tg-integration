"""Render agent replies for the Telegram Bot API."""

import html
import json
import re
import sys
from xml.etree import ElementTree


def esc(text):
    """Экранирование HTML-спецсимволов."""
    return text.replace("&","&amp;").replace("<","&lt;").replace(">","&gt;")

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

    # --- 7. Bold и italic ---
    msg = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", msg)
    msg = re.sub(r"__(.+?)__", r"<b>\1</b>", msg)
    msg = re.sub(r"(?<!\w)\*([^\*\n]+?)\*(?!\w)", r"<i>\1</i>", msg)
    msg = re.sub(r"(?<!\w)_([^_\n]+?)_(?!\w)", r"<i>\1</i>", msg)

    # --- 8. Ссылки [text](url) -> text (url) ---
    msg = re.sub(r"\[([^\]]+)\]\(([^\)]+)\)", r"\1 (\2)", msg)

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
