from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import tg_agy_delivery as delivery
import tg_agy_permission_bridge as bridge
import tg_agy_status as status
import tg_reply_watcher as watcher
import tg_sessions

PANE = "%5"
SESSION = "antigravity-123"
SID = "43bacadb-3bb5-4ebe-a791-66f28f64aaf3"
TOPIC = 51
REAL_SCREEN = watcher._agy_permission_screen
MESSAGE = 70
PRIVATE = "not-for-telegram"


def menu(selected, command, session_prefix="run", persistent_prefix="run"):
    options = [
        "Yes, run command", f"Yes, and always allow in this conversation for commands that start with '{session_prefix}'",
        f"Yes, and always allow for commands that start with '{persistent_prefix}' (Persist to settings.json)", "No, cancel",
    ]
    rows = [f"Reason: The script runs outside the workspace in /private/{PRIVATE} and replaces or deletes pre-existing files.", "Requesting permission for:",
            "  " + command, "Run this command?"]
    rows += [f"{'> ' if i == selected else '  '}{i}. {item}" for i, item in enumerate(options, 1)]
    return "\n".join(rows + ["↑/↓ Navigate · tab Amend · ctrl+g edit/expand command"])


class PermissionBridgeTests(unittest.TestCase):
    def setUp(self):
        path = tempfile.TemporaryDirectory()
        self.addCleanup(path.cleanup)
        self.override(tg_sessions, "SESSIONS_FILE", str(Path(path.name) / "routes.json"))
        self.override(watcher, "BOT_TOKEN", "999:mock")
        self.override(watcher, "CHAT_ID", 123)
        self.override(watcher, "USER_ID", 456)
        self.override(status.tg_resume, "refresh_pane", Mock())
        self.keys = []
        self.selected = 2
        self.command = f"TOKEN={PRIVATE} ./build-test.sh --password {PRIVATE}"
        self.startup = {"session": SESSION, "native": True, "project": "/mock", "launcher": "/mock/agy"}
        tg_sessions.save_topic(PANE, TOPIC)
        tg_sessions.save_agent(PANE, "antigravity")
        tg_sessions.save_startup(PANE, self.startup)
        self.phase(True)
        self.send = self.override(watcher, "tg_send", Mock(return_value={"ok": True, "result": {"message_id": MESSAGE}}))
        self.edit = self.override(watcher, "tg_edit", Mock())
        self.api = self.override(watcher, "tg_api", Mock())
        self.screen = self.override(watcher, "_agy_permission_screen", Mock(side_effect=lambda *a: menu(self.selected, self.command)))
        self.override(watcher, "tmux_send_keys", self.send_keys)

    def override(self, obj, name, value):
        patcher = patch.object(obj, name, value)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def phase(self, pending, session=SESSION, conversation=SID):
        status.record_status(PANE, session, {"agent_state": "tool_use", "tool_confirmation_pending": pending,
                                             "conversation_id": conversation})

    def send_keys(self, pane, *keys):
        self.assertEqual(pane, PANE)
        for key in keys:
            self.keys.append(key)
            if key == "Down":
                self.selected += 1
            if key == "Up":
                self.selected -= 1
            if key == "Enter":
                self.assertIn(self.selected, (1, 2, 3, 4))
        return True

    def poll(self):
        bridge.poll(PANE, TOPIC, screen=watcher._agy_permission_screen, send=self.send, edit=self.edit)

    def buttons(self):
        return [b["callback_data"] for b in self.send.call_args.kwargs["reply_markup"]["inline_keyboard"][0]]

    def click(self, button, *, user=456, chat=123, topic=TOPIC, message=MESSAGE, **telegram_message):
        watcher.handle_callback({"id": "test", "data": button, "from": {"id": user},
                                 "message": {"chat": {"id": chat}, "message_thread_id": topic, "message_id": message, **telegram_message}})

    def test_notice_uses_native_pending_session_before_ready_and_hides_secrets(self):
        with patch.object(watcher.agy_models, "agy_pane_is_protected", return_value=True):
            watcher._poll_native_agy(PANE, self.startup | {"started_at": watcher.time.time()}, TOPIC)
        self.poll()
        self.send.assert_called_once()
        self.assertIn("build-test.sh", self.send.call_args.args[0])
        self.assertIn("за пределами проекта", self.send.call_args.args[0])
        self.assertIn("замена или удаление существующих файлов", self.send.call_args.args[0])
        self.assertEqual(self.send.call_args.kwargs["max_attempts"], 1)
        self.assertNotIn(PRIVATE, repr(self.send.call_args))
        self.assertNotIn(PRIVATE, Path(tg_sessions.SESSIONS_FILE).read_text())
        self.assertEqual(self.send.call_args.kwargs["topic_id"], TOPIC)
        self.assertTrue(all(len(b.encode()) <= 64 for b in self.buttons()))

    def test_each_click_is_authorized_and_single_use(self):
        self.poll()
        yes, no = self.buttons()
        for bad in ({"user": 100}, {"chat": 111}, {"topic": TOPIC + 1}, {"message": MESSAGE + 1}):
            self.click(yes, **bad)
        self.click("agyperm:y:" + "0" * 24)
        self.assertEqual(self.keys, [])
        self.click(yes)
        self.click(no)
        self.poll()
        self.assertEqual(self.keys, ["Up", "Enter"])
        self.assertEqual(self.send.call_count, 1)

    def test_decline_checks_actual_highlight(self):
        self.poll()
        self.click(self.buttons()[1])
        self.assertEqual(self.keys, ["Down", "Down", "Enter"])

    def test_menu_replaced_during_navigation_does_not_press_enter(self):
        self.poll()
        original = self.send_keys

        def replace(pane, *keys):
            original(pane, *keys)
            self.command = "rm old-file"
            return True

        self.override(watcher, "tmux_send_keys", replace)
        self.click(self.buttons()[1])
        self.assertNotIn("Enter", self.keys)
        self.assertTrue(self.api.call_args.args[1]["show_alert"])

    def test_replaced_prompt_expires_old_button_even_in_same_pane(self):
        self.poll()
        old = self.buttons()[0]
        self.command = "rm secret-file"
        self.click(old)
        self.poll()
        self.assertNotEqual(old, self.buttons()[0])
        self.click(old)
        self.assertEqual(self.keys, [])
        self.assertEqual(self.edit.call_count, 1)
        self.assertEqual(self.send.call_count, 2)

    def test_repeated_identical_prompt_after_manual_decision_has_new_token(self):
        self.poll()
        old = self.buttons()[0]
        self.phase(False)
        self.phase(True)
        self.click(old)
        self.poll()
        self.assertNotEqual(self.buttons()[0], old)
        self.assertEqual(self.keys, [])
        self.phase(False)
        self.poll()
        self.assertNotIn(PANE, tg_sessions._load()[bridge.MAP])

    def test_other_generation_or_conversation_cannot_use_card(self):
        self.poll()
        old = self.buttons()[0]
        self.phase(True, conversation="d" * 32)
        self.click(old)
        tg_sessions.save_startup(PANE, self.startup | {"status_session": "antigravity-345"})
        self.click(old)
        self.assertEqual(self.keys, [])

    def test_send_failure_is_retried_without_duplicate_on_next_tick_or_restart(self):
        self.send.side_effect = [{"ok": False}, {"ok": True, "result": {"message_id": MESSAGE}}]
        with patch.object(bridge.time, "time", return_value=100):
            self.poll()
            old = self.buttons()[0]
            self.poll()
        self.assertEqual(self.send.call_count, 1)
        with patch.object(bridge.time, "time", return_value=200):
            self.poll()
        self.assertEqual(old, self.buttons()[0])
        self.poll()
        self.assertEqual(self.send.call_count, 2)
        self.click(old)
        self.assertEqual(self.keys, ["Up", "Enter"])

    def test_navigation_can_retry_but_does_not_repeat_an_uncertain_enter(self):
        self.poll()
        yes = self.buttons()[0]
        with patch.object(watcher, "tmux_send_keys", return_value=False):
            self.click(yes)
        self.assertFalse(tg_sessions._load()[bridge.MAP][PANE].get("claimed"))
        self.selected = 1
        with patch.object(watcher, "tmux_send_keys", return_value=False) as keys:
            self.click(yes)
            self.click(yes)
        keys.assert_called_once_with(PANE, "Enter")
        self.assertEqual(self.edit.call_args.kwargs["reply_markup"], {"inline_keyboard": []})

    def test_unknown_genuine_modal_notifies_once_after_rendering_without_any_buttons(self):
        self.screen.side_effect = lambda *args: "Other native modal"
        with patch.object(bridge.time, "time", return_value=100):
            self.poll()
        self.send.assert_not_called()
        with patch.object(bridge.time, "time", return_value=105):
            self.poll()
            self.poll()
        self.send.assert_called_once()
        self.assertIsNone(self.send.call_args.kwargs["reply_markup"])
        self.assertIn("терминале", self.send.call_args.args[0])

    def test_authentic_keyboard_after_lost_receipt_can_decide_even_after_retry(self):
        for retry in (False, True):
            with self.subTest(retry=retry):
                self.phase(False)
                self.phase(True)
                self.keys.clear()
                self.selected = 1
                self.send.side_effect = [{"ok": False}, {"ok": True, "result": {"message_id": MESSAGE + 1}}]
                with patch.object(bridge.time, "time", return_value=100):
                    self.poll()
                yes, no = self.buttons()
                if retry:
                    with patch.object(bridge.time, "time", return_value=200):
                        self.poll()
                attrs = {"reply_markup": self.send.call_args.kwargs["reply_markup"],
                         "from": {"is_bot": True, "id": 999}}
                self.click(yes)
                self.click(yes, **{**attrs, "from": {"is_bot": True, "id": 12345}})
                self.click(yes, **attrs, forward_origin={"type": "user"})
                self.assertEqual(self.keys, [])
                self.click(yes, **attrs)
                self.click(no, message=MESSAGE + 1, **attrs)
                self.assertEqual(self.keys, ["Enter"])

    def current_card(self):
        return tg_sessions._load()[bridge.MAP][PANE]

    def legacy_card(self):
        self.poll()
        def mark_legacy(data):
            data[bridge.MAP][PANE].pop("menu_version")
        tg_sessions._with_lock(mark_legacy)
        card = self.current_card()
        return card, {"inline_keyboard": [bridge._keyboard(card["token"])["inline_keyboard"][0]]}

    def test_permanent_options_choose_the_native_scope_shown_to_owner(self):
        for decision, selection, label in (("c", 2, "этом разговоре"), ("p", 3, "на этом Mac")):
            with self.subTest(decision=decision):
                self.phase(False)
                self.phase(True)
                self.selected = 4
                self.keys.clear()
                self.poll()
                card = self.current_card()
                button = f"agyperm:{decision}:{card['token']}"
                attrs = {"reply_markup": self.send.call_args.kwargs["reply_markup"], "from": {"is_bot": True, "id": 999}}
                self.assertEqual(len([b for row in attrs["reply_markup"]["inline_keyboard"] for b in row]), 4)
                self.click(button)
                self.click(button, user=0, **attrs)
                self.click(button, chat=0, **attrs)
                self.click(button, topic=0, **attrs)
                self.click(button, message=MESSAGE + 1, **attrs)
                self.assertEqual(self.keys, [])
                self.click(button, **attrs)
                self.assertEqual(self.selected, selection)
                self.assertEqual(self.keys, ["Up"] * (4 - selection) + ["Enter"])
                self.assertIn(label, self.edit.call_args.args[1])
                self.click(button, **attrs)
                self.assertEqual(self.keys.count("Enter"), 1)

    def test_native_rule_prefix_is_visible_without_revealing_command_arguments(self):
        script = str(Path.home() / "projects/sample/scripts/build-libxray-android.sh")
        clipped = script[:script.index("android")] + "..."
        self.command = f"TOKEN={PRIVATE} {script} --password {PRIVATE}"
        self.screen.side_effect = lambda *a: menu(self.selected, self.command, script, clipped)
        self.poll()
        text = self.send.call_args.args[0]
        self.assertIn(script, text)
        self.assertIn(clipped, text)
        self.assertIn("сократил", text)
        self.assertNotIn(PRIVATE, repr(self.send.call_args))
        self.screen.side_effect = lambda *a: menu(self.selected, self.command, script + f" --password {PRIVATE}", "git")
        self.poll()
        self.assertNotIn(PRIVATE, repr(self.send.call_args))
        self.assertIn("Префикс для сохранения", self.send.call_args.args[0])
        self.assertIn("git", self.send.call_args.args[0])

    def test_rule_paths_outside_project_roots_do_not_disclose_directory_names(self):
        for script in (f"/tmp/{PRIVATE}/run.sh", f"./{PRIVATE}/run.sh", f"{PRIVATE}/subdir/git",
                       str(Path.home() / "projects" / ".." / PRIVATE / "run.sh"),
                       str(Path.home() / "projects" / ".credentials" / PRIVATE / "run.sh")):
            with self.subTest(script=script):
                self.command = script
                self.screen.side_effect = lambda *a: menu(self.selected, self.command, script, script)
                self.poll()
                text = self.send.call_args.args[0]
                self.assertIn("полный префикс виден в терминале", text)
                self.assertIn(Path(script).name, text)
                self.assertNotIn(PRIVATE, repr(self.send.call_args))

    def test_deployed_two_button_card_is_updated_in_place_once_even_after_lost_edit_receipt(self):
        card, old_keys = self.legacy_card()
        self.edit.side_effect = [{"ok": False}, {"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"}]
        with patch.object(bridge.time, "time", return_value=100):
            self.poll()
            self.poll()
        self.edit.assert_called_once()
        with patch.object(bridge.time, "time", return_value=131):
            self.poll()
            self.poll()
        self.assertEqual(self.edit.call_count, 2)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.edit.call_args.args[0], MESSAGE)
        self.assertEqual(self.current_card()["menu_version"], bridge.MENU_VERSION)
        self.assertEqual(self.current_card()["token"], card["token"])
        self.assertEqual(self.current_card()["message"], MESSAGE)
        rows = self.edit.call_args.kwargs["reply_markup"]["inline_keyboard"]
        self.assertEqual(rows[0], old_keys["inline_keyboard"][0])
        attrs = {"reply_markup": old_keys, "from": {"is_bot": True, "id": 999}}
        self.click(rows[2][0]["callback_data"], **attrs)
        self.assertEqual(self.keys, [])
        self.edit.side_effect = None
        self.click(rows[0][0]["callback_data"], **attrs)
        self.assertEqual(self.keys, ["Up", "Enter"])

    def test_lost_receipt_can_accept_permanent_choice_only_on_authentic_new_keyboard(self):
        self.send.return_value = {"ok": False}
        self.poll()
        token = self.current_card()["token"]
        button = f"agyperm:p:{token}"
        attrs = {"reply_markup": self.send.call_args.kwargs["reply_markup"], "from": {"is_bot": True, "id": 999}}
        self.click(button, **{**attrs, "reply_markup": {"inline_keyboard": [attrs["reply_markup"]["inline_keyboard"][0]]}})
        self.click(button, **{**attrs, "from": {"is_bot": True, "id": 998}})
        self.click(button, **attrs, forward_origin={"type": "user"})
        self.assertEqual(self.keys, [])
        self.click(button, **attrs)
        self.click(button, **attrs)
        self.assertEqual(self.keys, ["Down", "Enter"])

    def test_tmux_copy_mode_never_exposes_historical_surface(self):
        with patch.object(watcher.agy_models, "agy_pane_is_protected", return_value=True), \
                patch.object(watcher, "_agy_pane_matches_startup", return_value=True), \
                patch.object(watcher, "_capture_pane", return_value=menu(1, "make")), \
                patch.object(watcher.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "1\n"
            self.assertEqual(REAL_SCREEN(PANE, self.startup), "")
            run.return_value.stdout = "0\n"
            self.assertEqual(REAL_SCREEN(PANE, self.startup), menu(1, "make"))

    def test_confirm_wait_preserves_timed_out_turn_and_renews_response_timeout(self):
        status_data = status.native_status(PANE)
        turn = {"session": SESSION, "conversation": SID, "message_id": 14,
                "started_at": 1, "positions": {}, "chunks_sent": 0}
        tg_sessions._with_lock(lambda d: d.update(pane_to_agy_turn={PANE: turn}))
        with patch.object(delivery, "_read_turn", return_value=delivery.NativeResponse()):
            delivery.pump(PANE, SESSION, TOPIC, status_data, submit=Mock(), send=self.send)
            self.assertTrue(tg_sessions._load()["pane_to_agy_turn"][PANE]["waiting_for_permission"])
            self.phase(False)
            delivery.pump(PANE, SESSION, TOPIC, status.native_status(PANE), submit=Mock(), send=self.send)
        self.assertFalse(tg_sessions._load()["pane_to_agy_turn"][PANE]["waiting_for_permission"])
        self.assertGreater(tg_sessions._load()["pane_to_agy_turn"][PANE]["started_at"], 1)
        self.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
