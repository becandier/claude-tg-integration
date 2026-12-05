import json
import os
import threading
import tempfile
import unittest
from unittest.mock import patch

import agent_runtime as runtime
import tg_reply_watcher as watcher
import tg_resume
import tg_sessions


AGENT = runtime.AgentKind.ANTIGRAVITY
CONVERSATION = "464cdc52-68d7-480b-b569-8df294336644"


class AntigravityRoutingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = temporary.name
        for target, name, filename in (
            (tg_resume, "RESUME_FILE", "resume.json"),
            (tg_sessions, "SESSIONS_FILE", "sessions.json"),
        ):
            override = patch.object(target, name, os.path.join(self.directory, filename))
            override.start()
            self.addCleanup(override.stop)

    def test_selects_antigravity_and_keeps_provider_in_picker(self):
        for command in ("/newgemini", "/newagy@helper", "/newstart gemini"):
            with self.subTest(command=command):
                self.assertEqual(runtime.parse_newstart_args(f"{command} my project"),
                                 (AGENT, "my project"))
        self.assertEqual(runtime.parse_newstart_args("/newgemini"), (AGENT, None))
        for action in ("start", "nav"):
            callback = runtime.project_callback_data(AGENT, "team/app", action)
            self.assertEqual(runtime.parse_project_callback(callback.split(":", 1)[1]),
                             (AGENT, "team/app"))

    def test_launch_registers_native_session_with_settings_and_conversation(self):
        spec = runtime.LaunchSpec(AGENT, "antigravity-123", self.directory,
                                  "gemini-pro", "max", resume_session_id=CONVERSATION)
        with patch.object(watcher.subprocess, "run") as run, \
                patch.object(runtime.agy_models, "agy_binary", return_value="/opt/agy"):
            run.return_value.returncode = 0
            run.return_value.stdout = "%7"
            self.assertEqual(watcher.spawn_agent_session(spec, 101), ("%7", None))

        argv = run.call_args_list[0].args[0]
        self.assertEqual(argv[:7], ["tmux", "new-session", "-d", "-s", "antigravity-123",
                                    "-c", self.directory])
        self.assertEqual(argv[7], "/opt/agy")
        self.assertIn("tg_agy_status.py", argv[argv.index("--settings") + 1])
        self.assertEqual(argv[argv.index("--conversation") + 1], CONVERSATION)
        self.assertNotIn("-p", argv)
        self.assertEqual(tg_sessions.get_agent("%7"), AGENT.value)
        self.assertEqual(tg_sessions.get_topic("%7"), 101)
        self.assertEqual(tg_sessions.get_model_settings("%7"), ("gemini-pro", "max"))
        self.assertEqual(tg_sessions.get_session_id("%7"), CONVERSATION)
        self.assertEqual(tg_sessions._load()["pane_to_startup"]["%7"]["session"], "antigravity-123")

    def test_text_and_media_queue_without_terminal_input(self):
        tg_sessions.save_topic("%7", 101)
        tg_sessions.save_agent("%7", AGENT.value)
        attachment = watcher.agent_prompt("[Файл: /tmp/captioned.jpg] caption", AGENT, 9)
        tg_sessions.save_startup("%7", {"launcher": "/mock/agy"})
        with patch.object(watcher.agy_models, "agy_binary", return_value="/mock/agy"), \
                patch.object(watcher, "pane_exists", return_value=True), \
                patch.object(watcher, "tg_react") as react, \
                patch.object(watcher, "_capture_pane") as capture:
            self.assertFalse(watcher.queue_if_blocked("%7", "first prompt", 8, 101))
            self.assertFalse(watcher.queue_if_blocked("%7", attachment, 9, 101))
            watcher.check_starting_sessions()
        self.assertEqual(tg_sessions.pending_messages("%7"), [
            {"text": "first prompt", "message_id": 8},
            {"text": attachment, "message_id": 9},
        ])
        self.assertEqual(react.call_count, 2)
        capture.assert_not_called()

    def test_snapshot_preserves_conversation_but_honors_reset_to_defaults(self):
        tg_sessions.save_topic("%7", 101)
        tg_sessions.save_agent("%7", AGENT.value)
        tg_sessions.save_project("%7", self.directory)
        tg_sessions.save_session_id("%7", CONVERSATION)
        tg_sessions.save_model_settings("%7", "gemini-pro", "max")
        tg_resume.refresh_pane(tg_sessions._load(), "%7")
        tg_sessions.save_model_settings("%7", "", "")
        tg_resume.refresh_pane(tg_sessions._load(), "%7")

        record = tg_resume.get(101)
        self.assertEqual((record["session_id"], record["model"], record["effort"]),
                         (CONVERSATION, "", ""))
        self.assertEqual(tg_resume.resume_decision(record), tg_resume.RESTORE)
        self.assertEqual(tg_resume.resume_decision(dict(record, session_id="")),
                         tg_resume.RESTORE)

    def test_restore_carries_conversation_and_pending_media_without_tui_startup(self):
        tg_sessions.save_topic("%7", 101)
        tg_sessions.save_agent("%7", AGENT.value)
        tg_sessions.save_project("%7", self.directory)
        tg_sessions.save_session_id("%7", CONVERSATION)
        tg_sessions.save_model_settings("%7", "gemini-pro", "max")
        media_path = os.path.join(watcher.media_dir_for_pane("%7"), "8_photo.jpg")
        tg_sessions.queue_message("%7", media_path, 8)
        tg_resume.refresh_pane(tg_sessions._load(), "%7")

        with patch.object(runtime.agy_models, "agy_binary", return_value="/opt/agy"), \
                patch.object(watcher, "pane_exists", side_effect=lambda pane: pane == "%9"), \
                patch.object(watcher.subprocess, "run") as run, \
                patch.object(watcher, "tg_send", return_value={"ok": True, "result": {"message_id": 10}}), \
                patch.object(watcher, "open_terminal_with_tmux"):
            run.return_value.returncode = 0
            run.return_value.stdout = "%9"
            self.assertEqual(watcher.restore_topic_session(101, 9), "%9")

        self.assertEqual(tg_sessions.get_model_settings("%9"), ("gemini-pro", "max"))
        self.assertEqual(tg_sessions.get_session_id("%9"), CONVERSATION)
        self.assertEqual(tg_sessions.pending_messages("%9"), [{"text": media_path, "message_id": 8}])
        self.assertFalse(tg_sessions.get_topic("%7"))
        self.assertEqual(watcher.media_dir_for_pane("%9"), os.path.dirname(media_path))
        startup = tg_sessions._load()["pane_to_startup"]["%9"]
        self.assertTrue(startup["native"])
        self.assertEqual(startup["message_id"], 10)
        self.assertEqual(startup["resume_id"], CONVERSATION)

    def test_stats_reads_native_usage_and_saved_settings_without_tui(self):
        tg_sessions.save_topic("%7", 101)
        tg_sessions.save_agent("%7", AGENT.value)
        tg_sessions.save_project("%7", self.directory)
        tg_sessions.save_model_settings("%7", "gemini-pro", "max")
        with patch.object(watcher.agy_models, "agy_binary", return_value="/opt/agy"), \
                patch.object(watcher, "pane_exists", return_value=True), \
                patch.object(watcher, "tg_react"), \
                patch.object(watcher, "tg_send") as send, \
                patch.object(watcher, "_capture_pane") as capture, \
                patch.object(watcher.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stderr = ""
            run.return_value.stdout = json.dumps({"status": "SUCCESS", "command": {"data": {"groups": [
                {"name": "Gemini Pro", "buckets": [{"id": "5h-pro", "window": "5h",
                 "remaining_fraction": 0.75, "reset_time": "2099-01-02T03:04:05Z"}]},
            ]}}})
            watcher.handle_stats({"message_thread_id": 101, "message_id": 14}).result(timeout=2)
        self.assertEqual(run.call_args.args[0], ["/opt/agy", "usage", "--json"])
        self.assertEqual(run.call_args.kwargs["cwd"], self.directory)
        self.assertEqual(run.call_args.kwargs["timeout"], 30)
        self.assertEqual(send.call_args.kwargs, {"topic_id": 101})
        self.assertIn("gemini-pro", send.call_args.args[0])
        self.assertIn("Effort: max", send.call_args.args[0])
        self.assertIn("Gemini Pro", send.call_args.args[0])
        self.assertIn("75%", send.call_args.args[0])
        self.assertNotIn("\x1b", send.call_args.args[0])
        capture.assert_not_called()

    def test_slow_stats_does_not_block_updates_or_send_to_a_reassigned_topic(self):
        tg_sessions.save_topic("%7", 101)
        tg_sessions.save_agent("%7", AGENT.value)
        started, release = threading.Event(), threading.Event()

        def wait_for_usage(_pane):
            started.set()
            release.wait(timeout=3)
            return "quota"

        with patch.object(watcher, "pane_exists", return_value=True), patch.object(watcher, "tg_react"), \
                patch.object(watcher, "_antigravity_stats", side_effect=wait_for_usage) as stats, \
                patch.object(watcher, "tg_send") as send:
            request = {"message_thread_id": 101, "message_id": 14}
            task = watcher.handle_stats(request)
            try:
                self.assertTrue(started.wait(timeout=2))
                self.assertFalse(task.done())
                self.assertIs(task, watcher.handle_stats(request))
                tg_sessions.save_topic("%7", 102)
            finally:
                release.set()
                task.result(timeout=2)
            stats.assert_called_once_with("%7")
            send.assert_not_called()

    def test_long_project_names_use_short_picker_callbacks(self):
        project = "корень/" + "проект" * 10
        with patch.object(watcher, "_project_callbacks", {}), \
                patch.object(watcher, "tg_api") as api, \
                patch.object(watcher, "handle_newstart") as start:
            callback = watcher._project_callback(AGENT, project)
            self.assertLessEqual(len(callback.encode("utf-8")), 64)
            update = {"id": 12, "data": callback, "message": {}}
            watcher.handle_callback(update)
            start.assert_called_once_with({}, f"/newgemini {project}")

            watcher._project_callbacks.clear()
            watcher.handle_callback(update)
            self.assertTrue(api.call_args.args[1]["show_alert"])
            start.assert_called_once()

    def test_reserved_provider_name_can_still_be_a_claude_project(self):
        self.assertEqual(runtime.parse_project_callback("codex"), (runtime.AgentKind.CLAUDE, "codex"))
