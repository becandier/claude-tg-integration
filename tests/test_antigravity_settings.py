import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import agy_models
import tg_reply_watcher as watcher
import tg_sessions


MODELS = [
    agy_models.AgyModel("gemini-4-neon-high", "Gemini 4 Neon (High)"),
    agy_models.AgyModel("gemini-4-neon-low", "Gemini 4 Neon (Low)"),
    agy_models.AgyModel("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
    agy_models.AgyModel("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
    agy_models.AgyModel("custom-" + "x" * 70, "Custom Model"),
]


class AgyCatalogTests(unittest.TestCase):
    def test_discovers_tiers_from_cli_output(self):
        stdout = "\n".join(f"{model.slug}\t{model.label}" for model in MODELS)
        with patch.object(agy_models, "agy_binary", return_value="/bin/agy"):
            result = subprocess.CompletedProcess([], 0, stdout)
            with patch.object(agy_models.subprocess, "run", return_value=result) as run:
                models = agy_models.list_models(cwd="/project")
        self.assertEqual(MODELS, models)
        self.assertEqual(["low", "high"], [
            model.effort for model in agy_models.effort_variants(models, "gemini-4-neon-high")
        ])
        self.assertEqual(run.call_args.args[0], ["/bin/agy", "models"])
        self.assertEqual(run.call_args.kwargs["cwd"], "/project")

    def test_cli_resolution_falls_back_to_installer_path(self):
        with patch.object(agy_models.shutil, "which", side_effect=[None, "/home/user/.local/bin/agy"]) as which:
            self.assertEqual(agy_models.agy_binary(), "/home/user/.local/bin/agy")
        self.assertEqual(which.call_args_list[0].args, ("agy",))
        self.assertTrue(which.call_args_list[1].args[0].endswith("/.local/bin/agy"))


class AgySettingsTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.object(tg_sessions, "SESSIONS_FILE", str(Path(directory) / "routes.json")))
        tg_sessions.save_topic("%1", 42)
        tg_sessions.save_agent("%1", "antigravity")
        self.catalog = stack.enter_context(patch.object(agy_models, "list_models", return_value=MODELS))
        self.send = stack.enter_context(patch.object(watcher, "tg_send"))
        self.edit = stack.enter_context(patch.object(watcher, "tg_edit"))
        self.api = stack.enter_context(patch.object(watcher, "tg_api"))
        stack.enter_context(patch.object(watcher, "pane_exists", return_value=True))
        stack.enter_context(patch.object(watcher, "_capture_pane", side_effect=AssertionError))
        self.msg = {"message_thread_id": 42, "message_id": 5}

    def selected(self):
        return tg_sessions.get_model_settings("%1")

    def press(self, callback_data, keyboard=None):
        watcher.handle_callback({"id": "test", "data": callback_data, "message": {
            **self.msg, "reply_markup": {"inline_keyboard": keyboard or []},
        }})

    def test_typed_model_and_effort_update_pair(self):
        watcher.handle_model(self.msg, "/model gemini-4-neon-high")
        self.assertEqual(self.selected(), ("gemini-4-neon-high", "high"))
        watcher.handle_effort(self.msg, "/effort low")
        self.assertEqual(self.selected(), ("gemini-4-neon-low", "low"))
        watcher.handle_effort(self.msg, "/effort max")
        self.assertEqual(self.selected(), ("gemini-4-neon-low", "low"))
        self.assertIn("low · high", self.send.call_args.args[0])

    def test_callback_keeps_menu_and_rejects_stale_tier(self):
        watcher.handle_model(self.msg, "/model gemini-4-neon-high")
        keyboard = self.send.call_args.kwargs["reply_markup"]["inline_keyboard"]
        self.press(f"agy-effort:{MODELS[1].token}", keyboard)
        self.assertEqual(self.selected(), ("gemini-4-neon-low", "low"))
        buttons = [
            button for row in self.edit.call_args.kwargs["reply_markup"]["inline_keyboard"]
            for button in row
        ]
        self.assertTrue(all(len(button["callback_data"].encode()) <= 64 for button in buttons))
        custom = next(button for button in buttons if button["text"] == "Custom Model")
        self.press(custom["callback_data"])
        self.assertEqual(self.selected(), (MODELS[4].slug, ""))
        self.press(f"agy-effort:{MODELS[1].token}", keyboard)
        self.assertEqual(self.selected(), (MODELS[4].slug, ""))
        self.assertTrue(self.api.call_args.args[1]["show_alert"])

    def test_default_clears_pinned_values_even_when_discovery_fails(self):
        watcher.handle_model(self.msg, "/model gemini-4-neon-high")
        self.catalog.side_effect = FileNotFoundError("agy")
        watcher.handle_model(self.msg, "/model gemini-4-carbon-high")
        self.assertEqual(self.selected(), ("gemini-4-neon-high", "high"))
        self.press("agy-model:default")
        self.assertEqual(self.selected(), ("", ""))
        self.assertIn("по умолчанию", self.edit.call_args.args[1])
