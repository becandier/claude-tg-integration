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
        def fake_models(argv, **kwargs):
            self.assertEqual(argv[:2], ["/bin/agy", "--log-file"])
            self.assertEqual(argv[3:], ["--model", MODELS[1].slug, "models"])
            Path(argv[2]).write_text(
                'I1204 15:01:07.820066     154 model_config_manager.go:375] '
                'Propagating selected model override to backend: label="Gemini 4 Neon (Low)"\n',
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(argv, 0, stdout)

        with patch.object(agy_models, "agy_binary", return_value="/bin/agy"):
            with patch.object(agy_models.subprocess, "run", side_effect=fake_models) as run:
                models, selected = agy_models.model_catalog(cwd="/project", model=MODELS[1].slug)
        self.assertEqual(MODELS, models)
        self.assertEqual(selected, MODELS[1])
        self.assertEqual(["low", "high"], [
            model.effort for model in agy_models.effort_variants(models, "gemini-4-neon-high")
        ])
        self.assertEqual(run.call_args.kwargs["cwd"], "/project")

    def test_catalog_order_does_not_imply_selection(self):
        result = subprocess.CompletedProcess([], 0, "test-model  Test Model\n")
        with patch.object(agy_models, "agy_binary", return_value="/bin/agy"), \
                patch.object(agy_models.subprocess, "run", return_value=result):
            models, selected = agy_models.model_catalog()
        self.assertEqual(len(models), 1)
        self.assertIsNone(selected)


class AgySettingsTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.object(tg_sessions, "SESSIONS_FILE", str(Path(directory) / "routes.json")))
        tg_sessions.save_topic("%1", 42)
        tg_sessions.save_agent("%1", "antigravity")
        self.catalog = stack.enter_context(patch.object(agy_models, "model_catalog", return_value=(MODELS, MODELS[1])))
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

    def buttons(self, call):
        return {button["text"]: button["callback_data"]
                for row in call.kwargs["reply_markup"]["inline_keyboard"] for button in row}

    def test_family_navigation_and_back_only_edit_the_card(self):
        _, status = self.setup_native()
        with patch.object(watcher.tg_agy_status, "native_status", return_value=status), \
                patch.object(watcher, "_switch_agy_native_model") as switch:
            watcher.handle_model(self.msg, "/model")
            root = self.buttons(self.send.call_args)
            self.assertIn("✓ Gemini 4 Neon", root)
            self.assertIn("По умолчанию в agy", root)
            self.assertNotIn("Gemini 4 Neon (Low)", root)
            self.assertEqual(self.send.call_args.kwargs["parse_mode"], "HTML")
            self.press(root["✓ Gemini 4 Neon"])
            variants = self.buttons(self.edit.call_args)
            self.assertEqual(list(variants), ["Low", "✓ High", "‹ Все модели"])
            self.press(variants["‹ Все модели"])
            self.assertEqual(self.buttons(self.edit.call_args), root)
            switch.assert_not_called()
            self.assertEqual(self.selected(), ("", ""))

    def test_group_level_applies_exact_slug_and_orchestrator_is_not_an_effort(self):
        extra = agy_models.AgyModel("gemini-pro-orchestrator-neon", "Orchestrator (Neon)")
        self.catalog.return_value = (MODELS + [extra], MODELS[0])
        watcher.handle_model(self.msg, "/model")
        root = self.buttons(self.send.call_args)
        self.press(root["Gemini 4 Neon"])
        self.assertEqual(self.selected(), ("", ""))
        self.press(self.buttons(self.edit.call_args)["Low"])
        self.assertEqual(self.selected(), (MODELS[1].slug, "low"))
        self.press(root["Orchestrator"])
        choices = self.buttons(self.edit.call_args)
        self.assertEqual(list(choices), ["Carbon", "Neon", "‹ Все модели"])
        self.assertIn("Выбери вариант", self.edit.call_args.args[1])
        self.assertEqual(self.selected(), (MODELS[1].slug, "low"))
        self.press(choices["Neon"])
        self.assertEqual(self.selected(), (extra.slug, ""))

    def test_effort_menu_uses_active_family_and_recovers_through_back(self):
        _, status = self.setup_native()
        tg_sessions.save_model_settings("%1", MODELS[2].slug, "high")
        with patch.object(watcher.tg_agy_status, "native_status", return_value=status):
            watcher.handle_effort(self.msg, "/effort")
        buttons = self.buttons(self.send.call_args)
        self.assertEqual(list(buttons), ["Low", "✓ High", "‹ Все модели"])
        self.assertTrue(buttons["Low"].endswith(MODELS[1].token))

    def test_scoped_button_and_removed_family_are_rejected_without_writing(self):
        watcher.handle_model(self.msg, "/model")
        buttons = self.buttons(self.send.call_args)
        self.catalog.return_value = ([MODELS[2]], MODELS[2])
        self.press(buttons["Gemini 4 Neon"])
        self.assertTrue(self.api.call_args.args[1]["show_alert"])
        self.edit.assert_not_called()
        self.assertEqual(self.selected(), ("", ""))
        self.catalog.return_value = (MODELS, MODELS[1])
        tg_sessions.save_topic("%1", 43)
        tg_sessions.save_topic("%2", 42)
        tg_sessions.save_agent("%2", "antigravity")
        self.press(buttons["Custom Model"])
        self.assertTrue(self.api.call_args.args[1]["show_alert"])
        self.assertEqual(tg_sessions.get_model_settings("%2"), ("", ""))
        self.edit.assert_not_called()

    def test_missing_catalog_offers_refresh_and_preserves_choice(self):
        tg_sessions.save_model_settings("%1", MODELS[0].slug, "high")
        self.catalog.side_effect = FileNotFoundError("agy")
        watcher.handle_model(self.msg, "/model")
        buttons = self.buttons(self.send.call_args)
        self.assertEqual(list(buttons), ["Обновить список"])
        self.press(buttons["Обновить список"])
        self.assertEqual(self.selected(), (MODELS[0].slug, "high"))
        self.catalog.side_effect = None
        self.press(buttons["Обновить список"])
        self.assertIn("✓ Gemini 4 Neon", self.buttons(self.edit.call_args))
        self.assertEqual(self.selected(), (MODELS[0].slug, "high"))

    def test_confirmed_pinned_variant_can_be_selected_again_without_restarting(self):
        _, status = self.setup_native()
        tg_sessions.save_model_settings("%1", MODELS[0].slug, "high")
        with patch.object(watcher.tg_agy_status, "native_status", return_value=status), \
                patch.object(watcher, "_switch_agy_native_model") as switch:
            watcher.handle_effort(self.msg, "/effort")
            self.press(self.buttons(self.send.call_args)["✓ High"])
            self.assertIn("✓ High", self.buttons(self.edit.call_args))
            self.assertIn("Сейчас в топике · Gemini 4 Neon · High", self.edit.call_args.args[1])
            switch.assert_not_called()

    def test_unknown_custom_labels_are_escaped_in_card(self):
        custom = agy_models.AgyModel("special", "A < B & C")
        self.catalog.return_value = ([custom], custom)
        watcher.handle_model(self.msg, "/model")
        self.assertIn("A &lt; B &amp; C", self.send.call_args.args[0])
        self.assertIn("A < B & C", self.buttons(self.send.call_args))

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
        self.assertIn("По умолчанию в agy", self.edit.call_args.args[1])

    def test_model_menu_names_default_without_pinning_it(self):
        watcher.handle_model(self.msg, "/model")
        self.assertIn("По умолчанию в agy · Gemini 4 Neon · Low", self.send.call_args.args[0])
        buttons = self.buttons(self.send.call_args)
        self.assertEqual([label for label in buttons if label.startswith("✓ ")], ["✓ По умолчанию в agy"])
        self.assertEqual(self.selected(), ("", ""))

    def test_default_probe_timeout_is_reported_as_unknown(self):
        self.catalog.side_effect = subprocess.TimeoutExpired("agy models", 5)
        default = watcher._agy_default_model("/project")
        self.assertIsNone(default)
        watcher.handle_model(self.msg, "/model")
        self.assertIn("не удалось определить", self.send.call_args.args[0])

    def setup_native(self, **status_overrides):
        registration = {
            "native": True, "session": "antigravity-123", "project": "/project",
            "started_at": 1, "ready": True,
        }
        tg_sessions.save_startup("%1", registration)
        conversation = "12345678-abcd-ef01-2345-6789abcdef01"
        tg_sessions.save_session_id("%1", conversation)
        status = {
            "session": registration["session"], "agent_state": "idle", "tool_confirmation_pending": False,
            "model_id": MODELS[0].label, "display_name": MODELS[0].label,
            "effort": "high", "conversation_id": conversation, **status_overrides,
        }
        return registration, status

    def setup_unready(self, **status_overrides):
        startup, _ = self.setup_native()
        startup.update(ready=False, launcher="/guard/agy", message_id=88, startup_diagnosed=True,
                       notified=True, workspace_trust_sent=True)
        tg_sessions.save_project("%1", startup["project"])
        tg_sessions.save_startup("%1", startup)
        tg_sessions.save_session_id("%1", "")
        tg_sessions.save_model_settings("%1", MODELS[0].slug, "high")
        watcher.tg_agy_status.record_status("%1", startup["session"], {
            "agent_state": "idle", **status_overrides,
        })
        return startup

    def test_native_unready_menu_keeps_saved_model(self):
        self.setup_unready()
        watcher.handle_effort(self.msg, "/effort")
        text = self.send.call_args.args[0]
        self.assertIn("Сохранено · Gemini 4 Neon · High", text)
        self.assertIn("CLI ещё не сообщил активную модель", text)

    def test_selected_model_effort_or_default_restarts_in_same_pane(self):
        for setting, choice, model, effort in (
            ("model", MODELS[0].slug, MODELS[0].slug, "high"),
            ("effort", "low", MODELS[1].slug, "low"),
            ("model", "default", "", ""),
        ):
            with self.subTest(setting=setting, choice=choice):
                startup = self.setup_unready()

                def tmux(argv, **kwargs):
                    if argv[1] == "display-message":
                        output = f"{startup['session']}\t0\t{startup['project']}\t/guard/agy --settings 'old'\n"
                    elif argv[1] == "show-options":
                        output = ""
                    elif argv[1] == "set-option":
                        self.assertEqual(argv[-2:], ["remain-on-exit", "on"])
                        output = ""
                    else:
                        self.assertEqual(argv[:8], [
                            "tmux", "respawn-pane", "-k", "-t", "%1", "-c", "/project", "/guard/agy",
                        ])
                        self.assertNotIn("--conversation", argv)
                        self.assertNotIn("--effort", argv)
                        if model:
                            self.assertEqual(argv[argv.index("--model") + 1], model)
                        else:
                            self.assertNotIn("--model", argv)
                        current = tg_sessions._load()["pane_to_startup"]["%1"]
                        self.assertNotEqual(current["status_session"], startup["session"])
                        watcher.tg_agy_status.record_status(
                            "%1", startup["session"], {"agent_state": "working"},
                        )
                        self.assertEqual(watcher.tg_agy_status.native_status("%1"), {})
                        output = ""
                    return subprocess.CompletedProcess(argv, 0, output, "")

                with patch.object(watcher.agy_models, "agy_binary", return_value="/guard/agy"), \
                        patch.object(watcher, "_agy_empty_composer", return_value=True), \
                        patch.object(subprocess, "run", side_effect=tmux) as run:
                    text, _ = watcher._agy_settings("%1", setting, choice)
                self.assertIn("перезапущен в этом топике", text)
                self.assertEqual([item.args[0][1] for item in run.call_args_list],
                                 ["display-message", "show-options", "set-option", "respawn-pane"])
                current = tg_sessions._load()["pane_to_startup"]["%1"]
                self.assertFalse(current["ready"])
                self.assertFalse(current["notified"])
                self.assertEqual(current["migration_hold"], "")
                self.assertEqual(current["message_id"], 88)
                self.assertNotIn("startup_diagnosed", current)
                self.assertNotIn("workspace_trust_sent", current)
                self.assertEqual(tg_sessions.get_pane_by_topic(42), "%1")
                self.assertEqual(tg_sessions.get_session_id("%1"), "")
                self.assertEqual(self.selected(), (model, effort))

    def test_unready_restart_never_replaces_busy_or_unverified_pane(self):
        startup = self.setup_unready(tool_confirmation_pending=True)
        with patch.object(subprocess, "run") as run:
            watcher._agy_settings("%1", "model", MODELS[0].slug)
        run.assert_not_called()

        startup = self.setup_unready()
        tg_sessions.queue_message("%1", "Queued request", 31)
        with patch.object(subprocess, "run") as run:
            watcher._agy_settings("%1", "model", MODELS[0].slug)
        run.assert_not_called()
        self.assertEqual(tg_sessions.pending_messages("%1")[0]["message_id"], 31)

        tg_sessions.ack_message("%1", 31)
        with patch.object(watcher.agy_models, "agy_binary", return_value="/guard/agy"), \
                patch.object(watcher, "_agy_pane_matches_startup", return_value=True), \
                patch.object(watcher, "_agy_empty_composer", return_value=False), \
                patch.object(subprocess, "run") as run:
            watcher._agy_settings("%1", "model", MODELS[0].slug)
        run.assert_not_called()
        self.assertEqual(tg_sessions._load()["pane_to_startup"]["%1"], startup)

    def test_unready_card_distinguishes_catalog_selection_from_backend(self):
        registration, _ = self.setup_native()
        start = {**registration, "ready": False, "started_at": 1, "notified": True}
        tg_sessions.save_startup("%1", start)
        tg_sessions.save_model_settings("%1", MODELS[0].slug, "high")
        self.catalog.return_value = (MODELS, MODELS[0])
        usage = subprocess.CompletedProcess([], 1, "", watcher._AGY_REGION_DENIAL + ".")
        status = {"session": start["session"], "agent_state": "idle", "tool_confirmation_pending": False}
        with patch.object(watcher.tg_agy_status, "native_status", return_value=status), \
                patch.object(watcher.agy_models, "agy_pane_is_protected", return_value=True), \
                patch.object(watcher, "_run_agy_usage", return_value=usage), \
                patch.object(watcher, "_native_startup_notice") as notice:
            watcher._poll_native_agy("%1", start, 42)
            watcher._poll_native_agy("%1", start, 42)
        notice.assert_called_once()
        self.assertIn("Выбор подтверждён каталогом CLI: Gemini 4 Neon (High)", notice.call_args.args[3])
        self.assertIn("регионального ограничения Antigravity", notice.call_args.args[3])
        self.assertFalse(start["ready"])
        self.catalog.assert_called_once_with(cwd=start["project"], model=MODELS[0].slug)

    def test_native_model_menu_uses_active_tui_model(self):
        _, status = self.setup_native()
        with patch.object(watcher.tg_agy_status, "native_status", return_value=status):
            watcher.handle_model(self.msg, "/model")
        self.assertIn("Сейчас в топике · Gemini 4 Neon · High", self.send.call_args.args[0])
        self.assertEqual(self.selected(), ("", ""))

    def test_native_model_switch_uses_same_pane_and_preserves_thread_and_queue(self):
        _, status = self.setup_native()
        tg_sessions.queue_message("%1", "Queued Telegram prompt", 71)
        expected = MODELS[1]

        def fake_respawn(argv, **kwargs):
            self.assertEqual(argv[:8], ["tmux", "respawn-pane", "-k", "-t", "%1", "-c", "/project", "/bin/agy"])
            self.assertEqual(argv[argv.index("--conversation") + 1], status_before["conversation_id"])
            self.assertEqual(argv[argv.index("--model") + 1], expected.slug)
            self.assertNotIn("--effort", argv)
            new = tg_sessions._load()["pane_to_startup"]["%1"]
            status.update(session=new["status_session"], model_id=expected.label,
                          display_name=expected.label, effort=expected.effort)
            return subprocess.CompletedProcess(argv, 0)

        status_before = dict(status)
        with patch.object(watcher.tg_agy_status, "native_status", side_effect=lambda _: dict(status)), \
                patch.object(watcher, "_agy_empty_composer", return_value=True), \
                patch.object(agy_models, "agy_binary", return_value="/bin/agy"), \
                patch.object(watcher.tg_resume, "refresh_pane"), \
                patch.object(subprocess, "run", side_effect=fake_respawn):
            watcher.handle_effort(self.msg, "/effort low")
        self.assertEqual(self.selected(), (expected.slug, expected.effort))
        self.assertEqual(tg_sessions.get_session_id("%1"), status_before["conversation_id"])
        self.assertEqual(tg_sessions.pending_messages("%1")[0]["message_id"], 71)
        self.assertIn("Сейчас в топике · Gemini 4 Neon · Low", self.send.call_args.args[0])

    def test_native_model_switch_rejects_pending_permissions(self):
        _, status = self.setup_native(tool_confirmation_pending=True)
        with patch.object(watcher.tg_agy_status, "native_status", return_value=status), \
                patch.object(subprocess, "run", side_effect=AssertionError):
            watcher.handle_model(self.msg, "/model gemini-4-neon-low")
        self.assertIn("закроет диалоги", self.send.call_args.args[0])
        self.assertEqual(self.selected(), ("", ""))

    def test_native_default_waits_for_confirmation_before_clearing_override(self):
        registration, status = self.setup_native()
        tg_sessions.save_model_settings("%1", MODELS[0].slug, "high")
        with patch.object(watcher.tg_agy_status, "native_status", return_value=status), \
                patch.object(watcher, "_agy_empty_composer", return_value=True), \
                patch.object(agy_models, "agy_binary", return_value="/bin/agy"), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run, \
                patch.object(watcher.time, "monotonic", side_effect=[0, 6]):
            watcher.handle_model(self.msg, "/model default")
        self.assertNotIn("--model", run.call_args.args[0])
        self.assertNotIn("--effort", run.call_args.args[0])
        self.assertEqual(self.selected(), (MODELS[0].slug, "high"))
        self.assertIn("ещё не подтвердил", self.send.call_args.args[0])
        startup = tg_sessions._load()["pane_to_startup"]["%1"]
        self.assertNotEqual(startup["status_session"], registration["session"])
        self.assertEqual(startup["resume_id"], status["conversation_id"])
