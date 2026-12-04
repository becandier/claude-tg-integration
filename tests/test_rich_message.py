import unittest

import tg_reply_watcher as watcher


class RichMessageTextTests(unittest.TestCase):
    def test_paragraph_and_numbered_list(self):
        rich = {"blocks": [
            {"type": "paragraph", "text": "Ответы"},
            {"type": "list", "items": [
                {"label": "1.", "blocks": [{"type": "paragraph", "text": "Первый"}], "type": "1", "value": 1},
                {"label": "2.", "blocks": [{"type": "paragraph", "text": ""}], "type": "1", "value": 2},
            ]},
        ]}
        self.assertEqual(watcher.rich_message_text(rich), "Ответы\n1. Первый\n2.")

    def test_nested_list_and_unknown_block(self):
        rich = {"blocks": [
            {"type": "quote", "blocks": [{"type": "paragraph", "text": "цитата"}]},
            {"type": "list", "items": [
                {"label": "•", "blocks": [
                    {"type": "paragraph", "text": "внешний"},
                    {"type": "list", "items": [{"label": "◦", "blocks": [{"type": "paragraph", "text": "внутренний"}]}]},
                ]},
            ]},
            {"type": "heading", "text": [{"text": "Заго"}, {"text": "ловок"}]},
        ]}
        self.assertEqual(
            watcher.rich_message_text(rich),
            "цитата\n• внешний\n   ◦ внутренний\nЗаголовок",
        )

    def test_garbage_is_empty(self):
        self.assertEqual(watcher.rich_message_text(None), "")
        self.assertEqual(watcher.rich_message_text({"blocks": "x"}), "")


if __name__ == "__main__":
    unittest.main()
