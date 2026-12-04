import io
import json
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

import agent_runtime as runtime
import tg_agy_status as status
import tg_resume
import tg_sessions


PANE = "%2"
SESSION = "antigravity-123"
SID = "43bacadb-3bb5-4ebe-a791-66f28f64aaf3"


class NativeLaunchTests(unittest.TestCase):
    @patch.object(runtime.agy_models, "agy_binary", return_value="/mock/agy")
    def test_runs_interactive_cli_with_quoted_status_command(self, _binary):
        spec = runtime.LaunchSpec(
            runtime.AgentKind.ANTIGRAVITY, SESSION, "/mock/with spaces",
            model="gemini-pro", effort="high", resume_session_id=SID,
        )
        with patch.object(runtime, "__file__", "/mock/path with 'quotes'/agent_runtime.py"):
            argv = runtime.build_launch_argv(spec)
        self.assertEqual(argv[:9], [
            "tmux", "new-session", "-d", "-s", SESSION,
            "-c", "/mock/with spaces", "/mock/agy", "--settings",
        ])
        config = json.loads(argv[9])["statusLine"]
        self.assertTrue(config["enabled"])
        self.assertTrue(config["stack_with_default"])
        self.assertEqual(shlex.split(config["command"]), [
            sys.executable, "/mock/path with 'quotes'/tg_agy_status.py", SESSION,
        ])
        self.assertEqual(argv[10:], ["--conversation", SID, "--model", "gemini-pro", "--effort", "high"])

    @patch.object(runtime.agy_models, "agy_binary", return_value="/mock/agy")
    def test_leaves_settings_and_conversation_unpinned(self, _binary):
        spec = runtime.LaunchSpec(runtime.AgentKind.ANTIGRAVITY, SESSION, "/mock/project")
        self.assertEqual(runtime.build_launch_argv(spec)[7:9], ["/mock/agy", "--settings"])
        self.assertEqual(len(runtime.build_launch_argv(spec)), 10)


class NativeStatusTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        for module, attribute, path in (
            (tg_sessions, "SESSIONS_FILE", "sessions.json"),
            (tg_resume, "RESUME_FILE", "resume.json"),
        ):
            patcher = patch.object(module, attribute, str(Path(temporary.name, path)))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.payload = {
            "product": "antigravity",
            "model": {"id": "gemini-pro", "display_name": "Gemini Pro (High)", "effort": "high"},
            "agent_state": "tool_use",
            "tool_confirmation_pending": True,
            "pending_input_count": 1,
            "task_count": 2,
            "conversation_id": SID,
            "email": "private@example.test",
            "cwd": "/private/cwd",
            "transcript_path": "/private/log",
            "conversation_title": "private title",
        }

    def register(self, **overrides):
        tg_sessions.save_topic(PANE, 100)
        tg_sessions.save_agent(PANE, "antigravity")
        tg_sessions.save_project(PANE, "/mock/project")
        tg_sessions.save_startup(PANE, {"session": SESSION, "native": True, **overrides})

    def test_saves_allowlisted_report_and_resume_id(self):
        self.register()

        status.record_status(PANE, SESSION, self.payload)

        self.assertEqual(status.native_status(PANE), {
            "session": SESSION, "model_id": "gemini-pro", "display_name": "Gemini Pro (High)",
            "effort": "high", "agent_state": "tool_use", "tool_confirmation_pending": True,
            "conversation_id": SID, "pending_input_count": 1, "task_count": 2,
        })
        self.assertEqual(tg_sessions.get_session_id(PANE), SID)
        self.assertEqual(tg_resume.get(100)["session_id"], SID)
        self.assertNotIn("private", Path(tg_sessions.SESSIONS_FILE).read_text())

    def test_ignores_report_from_reused_pane_or_old_generation(self):
        self.register(status_session="antigravity-456")

        status.record_status(PANE, SESSION, self.payload)

        self.assertEqual(status.native_status(PANE), {})
        self.assertEqual(tg_sessions.get_session_id(PANE), "")
        status.record_status(PANE, "antigravity-456", self.payload)
        self.assertEqual(status.native_status(PANE)["conversation_id"], SID)
        tg_sessions.cleanup_pane(PANE)
        self.assertFalse(tg_sessions._load().get("pane_to_agy_status"))

    def test_empty_or_invalid_id_does_not_clear_saved_resume(self):
        self.register()
        tg_sessions.save_session_id(PANE, SID)

        status.record_status(PANE, SESSION, {"conversation_id": "../../file", "agent_state": "initializing"})

        self.assertEqual(status.native_status(PANE)["conversation_id"], "")
        self.assertEqual(tg_sessions.get_session_id(PANE), SID)

    def test_main_waits_for_matching_registration(self):
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps(self.payload).encode()))
        with patch.dict(status.os.environ, {"TMUX_PANE": PANE}), (
            patch.object(status.sys, "argv", ["tg_agy_status.py", SESSION])
        ), patch.object(status.sys, "stdin", stdin), (
            patch.object(status.time, "sleep", side_effect=lambda _: self.register())
        ):
            status.main()

        self.assertEqual(status.native_status(PANE)["conversation_id"], SID)
