import unittest
from xml.etree import ElementTree

from tg_output import telegram_parts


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
