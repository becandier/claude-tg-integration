import io
import json
from pathlib import Path
import shlex
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch

import agent_runtime as runtime
import tg_agy_status as status
import tg_reply_watcher as watcher
import tg_resume
import tg_sessions


PANE = "%2"
SESSION = "antigravity-123"
SID = "43bacadb-3bb5-4ebe-a791-66f28f64aaf3"


class NativeComposerTests(unittest.TestCase):
    HINT = "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)"
    BORDER = "\x1b[90m" + "─" * 80 + "\x1b[39m"
    MARKER = "\x1b[94m>\x1b[39m "

    def empty(self, line, *, column=2, above=None, below=None):
        metadata = subprocess.CompletedProcess([], 0, f"{SESSION} 1 {column}\n")
        screen = "\n".join([self.BORDER if above is None else above, self.MARKER + line,
                            self.BORDER if below is None else below])
        with patch.object(subprocess, "run", return_value=metadata), \
                patch.object(watcher, "_capture_pane", return_value=screen) as capture:
            empty = watcher._agy_empty_composer(PANE, SESSION)
            capture.assert_called_once_with(PANE, styled=True)
            return empty

    def test_idle_field_and_native_hints(self):
        self.assertTrue(self.empty(""))
        for hint in (self.HINT, "Type / to see available commands",
                     "Plan mode: research & plan only (shift+tab...",
                     "Auto mode: edits & safe commands auto-appr..."):
            with self.subTest(hint=hint):
                self.assertTrue(self.empty("\x1b[90m" + hint + "\x1b[39m"))

    def test_draft_at_home_and_modal_do_not_look_empty(self):
        for text in ("unfinished", "│", self.HINT, "Type / to see available commands", "\x1b[90mUnknown text"):
            with self.subTest(text=text):
                self.assertFalse(self.empty(text))
        self.assertFalse(self.empty("\x1b[90m" + self.HINT, column=5))
        self.assertFalse(self.empty("", below="  second line of draft"))
        self.assertFalse(self.empty("", above="Choose a model"))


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
        self.assertEqual(argv[10:], [
            "--dangerously-skip-permissions", "--conversation", SID, "--model", "gemini-pro", "--effort", "high",
        ])

    @patch.object(runtime.agy_models, "agy_binary", return_value="/mock/agy")
    def test_new_interactive_session_auto_approves_with_default_model(self, _binary):
        spec = runtime.LaunchSpec(runtime.AgentKind.ANTIGRAVITY, SESSION, "/mock/project")
        self.assertEqual(runtime.build_launch_argv(spec)[7:9], ["/mock/agy", "--settings"])
        self.assertEqual(runtime.build_launch_argv(spec)[10:], ["--dangerously-skip-permissions"])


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


class NativeWorkspaceTrustTests(unittest.TestCase):
    project = "/mock/project with spaces"
    launcher = "/mock/protected launcher"
    screen = f"""
Accessing workspace:

    {project}

Do you trust the contents of this project?

Antigravity CLI requires permission to read, edit, and execute files here.

> Yes, I trust this folder
  No, exit

  ↑/↓ Navigate · enter Confirm
"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        routes = patch.object(tg_sessions, "SESSIONS_FILE", str(Path(temporary.name, "routes")))
        routes.start()
        self.addCleanup(routes.stop)
        self.state = {
            "session": SESSION, "project": self.project, "native": True, "started_at": watcher.time.time(),
            "launcher": self.launcher,
        }
        tg_sessions.save_topic(PANE, 100)
        tg_sessions.save_agent(PANE, "antigravity")
        tg_sessions.save_project(PANE, self.project)
        tg_sessions.save_startup(PANE, self.state)

    def poll(self, *, screen=None, command=None, protected=True, live_status=None):
        metadata = "\t".join((SESSION, "0", self.project, command or shlex.quote(self.launcher)))
        output = {"display-message": metadata, "capture-pane": self.screen if screen is None else screen}

        def tmux(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, output[argv[1]], "")

        with patch.object(watcher.agy_models, "agy_pane_is_protected", return_value=protected), \
                patch.object(watcher.tg_agy_status, "native_status", return_value=live_status or {}), \
                patch.object(watcher.subprocess, "run", side_effect=tmux), \
                patch.object(watcher, "tmux_send_keys", return_value=True) as keys:
            watcher._poll_native_agy(PANE, dict(self.state), 100)
            return keys.mock_calls

    def test_confirms_workspace_once_after_validating_registered_pane(self):
        status_at_trust = {"session": SESSION, "agent_state": "initializing", "tool_confirmation_pending": False}
        self.assertEqual(self.poll(live_status=status_at_trust), [call(PANE, "Enter")])
        self.assertEqual(self.poll(live_status=status_at_trust), [])
        saved = tg_sessions._load()["pane_to_startup"][PANE]
        self.assertTrue(saved["workspace_trust_sent"])

    def test_rejects_modified_and_unrelated_screens(self):
        for screen in (
            self.screen.replace(self.project, self.project + "/other"),
            self.screen.replace("> Yes, I trust this folder", "  Yes, I trust this folder")
                       .replace("  No, exit", "> No, exit"),
            self.screen.replace("  No, exit", ""),
            self.screen + "tool permission approval\n",
            "Confirm this tool execution? Yes / No",
        ):
            with self.subTest(screen=screen):
                self.assertEqual(self.poll(screen=screen), [])

    def test_requires_protected_command_and_rejects_history(self):
        self.assertEqual(self.poll(protected=False), [])
        self.assertEqual(self.poll(command="/mock/raw-cli"), [])
        for live_status in (
            {"session": SESSION, "agent_state": "tool_use", "tool_confirmation_pending": False},
            {"session": SESSION, "agent_state": "initializing", "tool_confirmation_pending": True},
            {"session": SESSION, "agent_state": "initializing", "tool_confirmation_pending": False,
             "conversation_id": SID},
        ):
            self.assertEqual(self.poll(live_status=live_status), [])
        tg_sessions.save_session_id(PANE, SID)
        self.assertEqual(self.poll(), [])
