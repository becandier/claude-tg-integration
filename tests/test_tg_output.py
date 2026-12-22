import unittest
from xml.etree import ElementTree

from tg_output import convert_md_to_tg_html, telegram_parts


class TelegramOutputTests(unittest.TestCase):
    def test_long_formatted_code_preserves_text_and_balances_tags(self):
        code = ("😀 <&> x\n" * 800).strip()
        parts = list(telegram_parts(f"**Пример**\n```py\n{code}\n```"))
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(plain for _, _, plain in parts), "Пример\n" + code)
        for markup, mode, plain in parts:
            self.assertEqual(mode, "HTML")
            self.assertLessEqual(len(plain.encode("utf-16-le")) // 2, 4096)
            self.assertEqual("".join(ElementTree.fromstring(f"<r>{markup}</r>").itertext()), plain)

    def test_markup_only_and_invalid_formatter_output_fall_back_to_original(self):
        for value in ("---", "**nested _overlap** here_"):
            self.assertEqual(list(telegram_parts(value)), [(value, None, value)])

    def test_file_links_are_shortened_for_telegram(self):
        self.assertEqual(
            convert_md_to_tg_html("См. [tg_output.py](file:///Users/me/.claude/tg-integration/tg_output.py)"),
            "См. tg_output.py",
        )
        self.assertEqual(
            convert_md_to_tg_html("Строки [tg_output.py](file:///Users/me/tg_output.py#L10-L20)"),
            "Строки tg_output.py:10-20",
        )
        self.assertEqual(
            convert_md_to_tg_html("Не дублируем [tg_output.py:10](file:///Users/me/tg_output.py#L10)"),
            "Не дублируем tg_output.py:10",
        )
        self.assertEqual(
            convert_md_to_tg_html("Код [`tg_output.py`](file:///Users/me/tg_output.py#L15)"),
            "Код <code>tg_output.py:15</code>",
        )
        self.assertEqual(
            convert_md_to_tg_html("См. [обработчик голоса](file:///Users/me/tg_reply_watcher.py#L526)"),
            "См. обработчик голоса (<code>tg_reply_watcher.py:526</code>)",
        )
        self.assertEqual(
            convert_md_to_tg_html("[/Users/me/proj/src/app.py](file:///Users/me/proj/src/app.py#L7)"),
            "<code>app.py:7</code>",
        )
        self.assertEqual(
            convert_md_to_tg_html("Файл [`__init__.py`](file:///Users/me/pkg/__init__.py#L1) и [mod](file:///Users/me/pkg/__init__.py)"),
            "Файл <code>__init__.py:1</code> и mod (<code>__init__.py</code>)",
        )
        self.assertEqual(
            convert_md_to_tg_html("IDE [foo.py](vscode://file/Users/me/foo.py#L12)"),
            "IDE foo.py:12",
        )

    def test_bare_file_urls_shortened_outside_code_and_preserved_inside_code(self):
        self.assertEqual(
            convert_md_to_tg_html("Открыл file:///Users/me/dir/notes.md#L3."),
            "Открыл <code>notes.md:3</code>.",
        )
        self.assertEqual(
            convert_md_to_tg_html("Пример `file:///Users/me/notes.md` и ```\nfile:///Users/me/a.py\n```"),
            "Пример <code>file:///Users/me/notes.md</code> и <pre><code>file:///Users/me/a.py</code></pre>",
        )

    def test_file_links_in_tables_and_external_links_preserved(self):
        md = (
            "| Файл | Детали |\n"
            "|---|---|\n"
            "| [app.py](file:///Users/me/app.py#L5) | [дока](https://example.com/docs) |"
        )
        rendered = convert_md_to_tg_html(md)
        self.assertIn("app.py:5", rendered)
        self.assertNotIn("file://", rendered)
        self.assertIn("дока (https://example.com/docs)", rendered)
        parts = list(telegram_parts(md))
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0][1], "HTML")
