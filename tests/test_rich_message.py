import json
import os
import unittest

import tg_rich


def md(blocks, resolver=None):
    return tg_rich.rich_message_to_markdown({"blocks": blocks}, resolver)


def p(text):
    return {"type": "paragraph", "text": text}


class RichTextTests(unittest.TestCase):
    def test_inline_formatting(self):
        text = [
            {"type": "bold", "text": "ж"}, " ",
            {"type": "italic", "text": [{"type": "underline", "text": "к"}]}, " ",
            {"type": "strikethrough", "text": "з"}, " ",
            {"type": "spoiler", "text": "с"}, " ",
            {"type": "code", "text": "x()"}, " ",
            {"type": "url", "text": "сайт", "url": "https://e.x"}, " ",
            {"type": "custom_emoji", "custom_emoji_id": "1", "alternative_text": "🔥"}, " ",
            {"type": "mathematical_expression", "expression": "a^2"}, " ",
            {"type": "mention", "text": "@bob", "username": "bob"},
            {"type": "anchor", "name": "x"},
            {"type": "something_new", "text": " новое"},
        ]
        self.assertEqual(
            tg_rich.rich_text(text),
            "**ж** _к_ ~~з~~ ||с|| `x()` [сайт](https://e.x) 🔥 $a^2$ @bob новое",
        )


class RichBlockTests(unittest.TestCase):
    def test_real_form_answers(self):
        rich = {"blocks": [
            p("Ответы"),
            {"type": "list", "items": [
                {"label": "1.", "blocks": [p("Первый")], "type": "1", "value": 1},
                {"label": "2.", "blocks": [p("")], "type": "1", "value": 2},
            ]},
        ]}
        self.assertEqual(tg_rich.rich_message_to_markdown(rich), "Ответы\n1. Первый\n2.")

    def test_structure_blocks(self):
        out = md([
            {"type": "heading", "text": "Заголовок", "size": 1},
            {"type": "pre", "text": "a\nb", "language": "py"},
            {"type": "divider"},
            {"type": "blockquote", "blocks": [p("цитата")], "credit": "автор"},
            {"type": "expandable_blockquote", "blocks": [p("длинная")]},
            {"type": "details", "summary": "Подробнее", "blocks": [p("скрыто")]},
            {"type": "list", "items": [
                {"label": "•", "has_checkbox": True, "is_checked": True, "blocks": [p("готово")]},
                {"label": "•", "has_checkbox": True, "blocks": [
                    p("не готово"),
                    {"type": "list", "items": [{"label": "◦", "blocks": [p("вложенный")]}]},
                ]},
            ]},
            {"type": "mathematical_expression", "expression": "E=mc^2"},
            {"type": "footer", "text": "подвал"},
        ])
        self.assertEqual(out, "\n".join([
            "# Заголовок",
            "```py", "a", "b", "```",
            "---",
            "> цитата", "> — автор",
            "> длинная",
            "▸ **Подробнее**", "  скрыто",
            "[x] готово",
            "[ ] не готово",
            "    ◦ вложенный",
            "$$E=mc^2$$",
            "подвал",
        ]))

    def test_table(self):
        out = md([{"type": "table", "caption": "Цены", "cells": [
            [{"text": "Тариф", "is_header": True}, {"text": "Цена", "is_header": True}],
            [{"text": "a|b"}, {"text": "100"}],
            [{"text": "итого", "colspan": 2}],
        ]}])
        self.assertEqual(out, "\n".join([
            "Цены",
            "| **Тариф** | **Цена** |",
            "|---|---|",
            "| a\\|b | 100 |",
            "| итого |  |",
        ]))

    def test_media_blocks_use_resolver(self):
        calls = []

        def resolver(kind, media, label, ext):
            calls.append((kind, media["file_id"], label, ext))
            return f"[{kind}:{media['file_id']}]"

        out = md([
            {"type": "photo", "photo": [{"file_id": "small"}, {"file_id": "big"}],
             "caption": {"text": "подпись", "credit": "фотограф"}},
            {"type": "document", "document": {"file_id": "d1", "file_name": "a.pdf"}},
            {"type": "voice_note", "voice_note": {"file_id": "v1"}},
            {"type": "collage", "blocks": [{"type": "video", "video": {"file_id": "vid"}}], "caption": {"text": "коллаж"}},
        ], resolver)
        self.assertEqual(out, "[photo:big]\nподпись — фотограф\n[document:d1]\n[voice_note:v1]\n[video:vid]\nколлаж")
        self.assertEqual([c[0] for c in calls], ["photo", "document", "voice_note", "video"])

    def test_media_without_resolver_is_placeholder(self):
        self.assertEqual(md([{"type": "photo", "photo": [{"file_id": "x"}]}]), "[Фото]")

    def test_map_buttons_unknown_and_garbage(self):
        out = md([
            {"type": "map", "location": {"latitude": 42.9, "longitude": 47.5}, "zoom": 10, "width": 1, "height": 1},
            {"type": "buttons", "buttons": [{"text": "Купить"}]},
            {"type": "future_block", "text": "текст", "blocks": [p("вложено")]},
            "мусор",
        ])
        self.assertEqual(out, "[Карта: 42.9, 47.5]\n[кнопки: Купить]\nтекст\nвложено")
        self.assertEqual(tg_rich.rich_message_to_markdown(None), "")
        self.assertEqual(tg_rich.rich_message_to_markdown({"blocks": "x"}), "")


if __name__ == "__main__":
    unittest.main()
