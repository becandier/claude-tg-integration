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
        metadata = subprocess.CompletedProcess([], 0, f"{SESSION} 1 {column} 0\n")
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

    def test_only_editor_text_can_trigger_a_draft_notice(self):
        for text, copy, footer, expected in (
            ("д", 0, "Carbon High", "draft"),
            ("д", 1, "Carbon High", "unavailable"),
            ("Yes, run command", 0, "↑/↓ Navigate · enter Confirm", "unavailable"),
            ("\x1b[90m" + self.HINT, 0, "", "empty"),
            (watcher.PROMPT_MARKER + " pending paste", 0, "", "unavailable"),
        ):
            with self.subTest(expected=expected, footer=footer):
                meta = subprocess.CompletedProcess([], 0, f"{SESSION} 1 2 {copy}\n")
                screen = "\n".join([self.BORDER, self.MARKER + text, self.BORDER, footer])
                with patch.object(subprocess, "run", return_value=meta), patch.object(watcher, "_capture_pane", return_value=screen):
                    self.assertEqual(watcher._agy_composer_state(PANE, SESSION), expected)

    def pasted(self, lines, text, *, copy_mode=0):
        meta = subprocess.CompletedProcess([], 0, f"{SESSION} {len(lines)} 4 {copy_mode}\n")
        screen = "\n".join([self.BORDER, self.MARKER + lines[0], *lines[1:], self.BORDER])
        with patch.object(subprocess, "run", return_value=meta), patch.object(watcher, "_capture_pane", return_value=screen):
            return watcher._agy_pasted_composer(PANE, SESSION, text)

    def test_submit_guard_recognizes_exact_multiline_wrapped_and_large_selection(self):
        text = "[TG] hello world\n   всё ок"
        self.assertTrue(self.pasted(["[TG] hello", "  world", "     всё ок"], text))
        self.assertTrue(self.pasted(["[TG] hel", "  lo world", "     всё ок"], text))
        self.assertFalse(self.pasted(["[TG] hello", "  world", "     всё ок!", "  user draft"], text))
        self.assertFalse(self.pasted(["[TG] hello", "  world"], text, copy_mode=1))
        long_paste = "line\n" * 19 + "end"
        self.assertTrue(self.pasted(["[Pasted text #4 +20 lines]"], long_paste))
        self.assertFalse(self.pasted(["[Pasted text #4 +30 lines]"], long_paste))
        self.assertTrue(self.pasted(["[Pasted text #1 1800 chars]"], "x" * 1800))
        self.assertFalse(self.pasted(["[Pasted text #1 1800 chars] manual"], "x" * 1800))


class NativeBusyInputTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.mock(tg_sessions, "SESSIONS_FILE", str(root / "sessions.json"))
        self.mock(tg_resume, "RESUME_FILE", str(root / "resume.json"))
        self.mock(watcher.tg_agy_delivery, "BRAIN_DIR", root / "brain")
        self.mock(watcher.agy_models, "agy_pane_is_protected", return_value=True)
        self.mock(watcher, "_agy_pane_matches_startup", return_value=True)
        self.composer = self.mock(watcher, "_agy_composer_state", return_value="empty")
        self.mock(watcher, "_agy_draft_wait", {})
        self.own_draft = self.mock(watcher, "_agy_pasted_composer", return_value=True)
        self.paste = self.mock(watcher, "_tmux_paste", return_value=True)
        self.enter = self.mock(watcher, "tmux_send_keys", return_value=True)
        self.mock(watcher, "tg_react")
        self.mock(watcher.tg_agy_permission_bridge, "poll")
        self.send = self.mock(watcher, "tg_send")
        tg_sessions.save_topic(PANE, 100)
        tg_sessions.save_agent(PANE, "antigravity")
        tg_sessions.save_project(PANE, "/fixture/project")
        tg_sessions.save_startup(PANE, {
            "session": SESSION, "project": "/fixture/project", "launcher": "/fixture/agy",
            "native": True, "ready": True,
        })
        self.report(0)

    def mock(self, target, attribute, *args, **kwargs):
        patcher = patch.object(target, attribute, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def report(self, pending, **changes):
        status.record_status(PANE, SESSION, {
            "agent_state": "working", "tool_confirmation_pending": False, "conversation_id": SID,
            "pending_input_count": pending, **changes,
        })

    def test_each_message_reaches_busy_cli_from_telegram_handler(self):
        texts = ["first", "second", "third"]
        for message_id, text in enumerate(texts, 1):
            self.assertFalse(watcher.queue_if_blocked(PANE, text, message_id, 100))
            self.report(message_id)
        self.assertEqual(self.paste.call_args_list, [
            call(PANE, watcher.tg_agy_delivery.literal_prompt(text, message_id), "tg-antigravity")
            for message_id, text in enumerate(texts, 1)
        ])
        self.assertEqual(self.enter.call_args_list, [call(PANE, "Enter")] * 3)
        self.assertFalse(tg_sessions._load().get("pane_to_pending", {}).get(PANE))
        self.send.assert_not_called()

    def test_review_delivers_queued_text_only_to_a_verified_empty_composer(self):
        self.report(0, agent_state="reviewing")
        self.composer.return_value = "unavailable"
        watcher.queue_if_blocked(PANE, "change the plan", 2, 100)
        startup = tg_sessions._load()["pane_to_startup"][PANE]
        self.composer.return_value = "draft"
        watcher._poll_native_agy(PANE, startup, 100)
        self.composer.return_value = "empty"
        self.report(0, agent_state="reviewing", tool_confirmation_pending=True)
        watcher._poll_native_agy(PANE, startup, 100)
        self.paste.assert_not_called()
        self.enter.assert_not_called()
        self.assertEqual([m["message_id"] for m in tg_sessions.pending_messages(PANE)], [2])
        self.report(0, agent_state="reviewing")
        watcher._poll_native_agy(PANE, startup, 100)
        watcher._poll_native_agy(PANE, startup, 100)
        self.paste.assert_called_once_with(PANE, watcher.tg_agy_delivery.literal_prompt("change the plan", 2),
                                           "tg-antigravity")
        self.enter.assert_called_once_with(PANE, "Enter")
        self.assertFalse(tg_sessions.pending_messages(PANE))

    def test_regular_poll_delivers_background_result_after_an_idle_reply(self):
        self.mock(watcher, "pane_exists", return_value=True)
        self.mock(watcher, "_topic_pane_is_live", return_value=True)
        self.send.side_effect = [{"ok": True, "result": {"message_id": mid}} for mid in (11, 12)]
        delivery = watcher.tg_agy_delivery
        watcher.queue_if_blocked(PANE, "build", 1, 100)
        log, _ = delivery.transcript_paths(SID)
        log.parent.mkdir(parents=True)

        def append(step, kind, source, text, **fields):
            record = dict(step_index=step, type=kind, source=source, status="DONE", content=text, **fields)
            with log.open("a") as stream:
                stream.write(json.dumps(record) + "\n")

        append(1, "USER_INPUT", "USER_EXPLICIT", delivery.literal_prompt("build", 1))
        append(2, "PLANNER_RESPONSE", "MODEL", "Build is queued")
        self.report(0, agent_state="idle")
        watcher.check_starting_sessions()
        self.assertFalse(tg_sessions._load().get("pane_to_agy_turn", {}).get(PANE))
        append(3, "SYSTEM_MESSAGE", "SYSTEM", "Background job resumed")
        append(4, "PLANNER_RESPONSE", "MODEL", None, tool_calls=[{"name": "check"}])
        self.report(0)
        watcher.check_starting_sessions()
        append(5, "PLANNER_RESPONSE", "MODEL", "Build finished")
        self.report(0, agent_state="idle")
        watcher.check_starting_sessions()
        watcher.check_starting_sessions()
        self.assertEqual(self.send.call_args_list, [
            call("Build is queued", topic_id=100, reply_to=1, parse_mode="HTML"),
            call("Build finished", topic_id=100, reply_to=1, parse_mode="HTML"),
        ])
        self.enter.assert_called_once_with(PANE, "Enter")

    def test_preserves_existing_manual_draft_until_field_clears(self):
        self.composer.return_value = "draft"
        watcher.queue_if_blocked(PANE, "next", 2, 100)
        self.paste.assert_not_called()
        self.enter.assert_not_called()
        self.assertEqual(tg_sessions._load()["pane_to_pending"][PANE][0]["message_id"], 2)
        self.composer.return_value = "empty"
        watcher._poll_native_agy(PANE, tg_sessions._load()["pane_to_startup"][PANE], 100)
        self.enter.assert_called_once_with(PANE, "Enter")

    def test_draft_notice_after_grace_once_per_queue_including_restart(self):
        clock = self.mock(watcher.time, "monotonic", return_value=100)
        self.composer.return_value = "draft"
        self.send.return_value = {"ok": True}
        watcher.queue_if_blocked(PANE, "first", 1, 100)
        clock.return_value += 4
        watcher.queue_if_blocked(PANE, "second", 2, 100)
        self.send.assert_not_called()
        clock.return_value += 3
        state = tg_sessions._load()["pane_to_startup"][PANE]
        watcher._poll_native_agy(PANE, state, 100)
        self.assertIn("Отправь или очисти черновик", self.send.call_args.args[0])
        self.assertEqual(self.send.call_args.kwargs, {"topic_id": 100})
        watcher._agy_draft_wait.clear()
        clock.return_value += 200
        watcher.queue_if_blocked(PANE, "third", 3, 100)
        clock.return_value += 20
        watcher._poll_native_agy(PANE, state, 100)
        self.send.assert_called_once()
        self.enter.assert_not_called()
        self.composer.return_value = "empty"
        watcher._poll_native_agy(PANE, state, 100)
        self.enter.assert_called_once_with(PANE, "Enter")

    def test_manual_draft_does_not_hold_a_finished_answer(self):
        delivery = watcher.tg_agy_delivery
        self.send.return_value = {"ok": True, "result": {"message_id": 25}}
        watcher.queue_if_blocked(PANE, "first", 1, 100)
        self.composer.return_value = "draft"
        watcher.queue_if_blocked(PANE, "second", 2, 100)
        transcript, _ = delivery.transcript_paths(SID)
        transcript.parent.mkdir(parents=True)
        with transcript.open("w") as stream:
            for kind, source, text in (
                ("USER_INPUT", "USER_EXPLICIT", delivery.literal_prompt("first", 1)),
                ("PLANNER_RESPONSE", "MODEL", "First answer"),
                ("USER_INPUT", "USER_EXPLICIT", "next terminal turn"),
            ):
                stream.write(json.dumps({"type": kind, "source": source, "status": "DONE", "content": text}) + "\n")
        watcher._poll_native_agy(PANE, tg_sessions._load()["pane_to_startup"][PANE], 100)
        self.send.assert_called_once_with("First answer", topic_id=100, reply_to=1, parse_mode="HTML")
        self.assertEqual(tg_sessions.pending_messages(PANE)[0]["message_id"], 2)

    def test_draft_timer_restarts_after_permission_or_modal(self):
        clock = self.mock(watcher.time, "monotonic", return_value=10)
        state = tg_sessions._load()["pane_to_startup"][PANE]
        self.composer.return_value = "draft"
        watcher.queue_if_blocked(PANE, "next", 2, 100)
        clock.return_value += 10
        self.report(0, tool_confirmation_pending=True)
        watcher._poll_native_agy(PANE, state, 100)
        self.report(0)
        self.composer.return_value = "unavailable"
        watcher._poll_native_agy(PANE, state, 100)
        clock.return_value += 10
        self.composer.return_value = "draft"
        watcher._poll_native_agy(PANE, state, 100)
        self.send.assert_not_called()

    def test_permission_arriving_after_paste_stops_enter_and_replay(self):
        def show_permission(*args):
            self.report(0, tool_confirmation_pending=True)
            return True

        self.own_draft.side_effect = show_permission
        watcher.queue_if_blocked(PANE, "next", 2, 100)
        watcher._poll_native_agy(PANE, tg_sessions._load()["pane_to_startup"][PANE], 100)
        self.paste.assert_called_once()
        self.enter.assert_not_called()

    def test_session_replaced_during_paste_stops_enter(self):
        def replace_session(*args):
            state = tg_sessions._load()["pane_to_startup"][PANE]
            tg_sessions.save_startup(PANE, {**state, "status_session": "antigravity-next"})
            return True

        self.paste.side_effect = replace_session
        watcher.queue_if_blocked(PANE, "next", 2, 100)
        self.paste.assert_called_once()
        self.enter.assert_not_called()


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
        payload = json.loads(argv[9])
        self.assertIs(payload["showFeedbackSurvey"], False)
        config = payload["statusLine"]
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

    def test_context_uses_native_gauge_and_resets_with_conversation(self):
        self.register()
        window = {
            "context_window_size": 1048576, "used_percentage": 14.24, "remaining_percentage": 85.76,
            "total_input_tokens": 88244, "total_output_tokens": 61074,
            "current_usage": {"input_tokens": 63382, "output_tokens": 346, "private": "private text"},
        }
        status.record_status(PANE, SESSION, {**self.payload, "context_window": window})
        self.assertEqual(status.native_status(PANE)["context_window"], {
            "size": 1048576, "used_tokens_estimate": 149317, "remaining_percentage": 85.76,
        })
        self.assertNotIn("private", Path(tg_sessions.SESSIONS_FILE).read_text())
        status.record_status(PANE, SESSION, {
            "conversation_id": "", "context_window": {**window, "current_usage": None},
        })
        self.assertEqual(status.native_status(PANE)["context_window"], {"awaiting_response": True})
        status.record_status(PANE, SESSION, {"context_window": {"context_window_size": 0}})
        self.assertNotIn("context_window", status.native_status(PANE))

    def test_context_handles_boundary_and_missing_percentages(self):
        for percentages, used, remaining in (
            ({"used_percentage": 0}, 0, 100),
            ({"remaining_percentage": 0}, 200000, 0),
            ({"remaining_percentage": 87.5}, 25000, 87.5),
        ):
            with self.subTest(percentages=percentages):
                window = {"context_window_size": 200000, "current_usage": {}, **percentages}
                context = status._normalize(SESSION, {"context_window": window})["context_window"]
                self.assertEqual(context, {
                    "size": 200000, "used_tokens_estimate": used, "remaining_percentage": remaining,
                })

    def test_unavailable_or_malformed_window_never_becomes_a_zero_measurement(self):
        valid = {"context_window_size": 200000, "current_usage": {}, "used_percentage": 10}
        for window in (
            None, {}, {**valid, "context_window_size": 0}, {**valid, "context_window_size": True},
            {**valid, "current_usage": "bad"}, {**valid, "used_percentage": float("nan")},
            {**valid, "used_percentage": 101}, {**valid, "used_percentage": False},
        ):
            with self.subTest(window=window):
                self.assertNotIn("context_window", status._normalize(SESSION, {"context_window": window}))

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


class NativeFeedbackSurveyTests(unittest.TestCase):
    SURVEY_SCREEN = (
        "  Готово.\n"
        "\n"
        " \x1b[1mHow's the CLI experience so far? Help us improve:\x1b[0m\n"
        " \x1b[94m[1] Good  [2] Fine  [3] Bad  [0] Skip\x1b[39m\n"
        "\n"
        "\x1b[90m? for shortcuts\x1b[39m   \x1b[32maccept-edits\x1b[2m\x1b[39m · Gemini 4 Neon · high · 1 task(s) · /tasks\n"
    )
    QUOTED_IN_CHAT = (
        "  How's the CLI experience so far? Help us improve:\n"
        "  [1] Good  [2] Fine  [3] Bad  [0] Skip\n"
        "──────────────────────────────────────────────────\n"
        "> \n"
        "──────────────────────────────────────────────────\n"
        "? for shortcuts   accept-edits · Gemini 4 Neon · high\n"
    )

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for target, attr, val in (
            (tg_sessions, "SESSIONS_FILE", str(root / "sessions.json")),
            (tg_resume, "RESUME_FILE", str(root / "resume.json")),
            (watcher.tg_agy_delivery, "BRAIN_DIR", root / "brain"),
            (watcher, "_last_agy_reconcile_probe", {}),
            (watcher, "_last_agy_rt_poll", {}),
            (watcher, "_last_agy_survey_dismiss", {}),
            (watcher, "_agy_draft_wait", {}),
        ):
            p = patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)
        tg_sessions.save_topic(PANE, 100)
        tg_sessions.save_agent(PANE, "antigravity")
        tg_sessions.save_project(PANE, "/fixture/project")
        tg_sessions.save_startup(PANE, {
            "session": SESSION, "project": "/fixture/project", "launcher": "/fixture/agy",
            "native": True, "ready": True, "display_name": "Gemini 4 Neon (High)", "live_effort": "high",
        })
        status.record_status(PANE, SESSION, {
            "agent_state": "idle", "tool_confirmation_pending": False, "conversation_id": SID,
            "model": {"id": "Gemini 4 Neon (High)", "display_name": "Gemini 4 Neon (High)", "effort": "high"},
        })

    def test_detector_matches_active_survey_and_ignores_quoted_text_above_composer(self):
        self.assertTrue(watcher.is_agy_feedback_survey_screen(self.SURVEY_SCREEN))
        self.assertTrue(watcher.is_agy_feedback_survey_screen(
            "How's the CLI experience so far? Help us improve:\n[1] Good  [2] Fine  [3] Bad  [0] Skip\n"
        ))
        self.assertFalse(watcher.is_agy_feedback_survey_screen(self.QUOTED_IN_CHAT))
        self.assertFalse(watcher.is_agy_feedback_survey_screen("Requesting permission for:\n  ls\nRun this command?\n"))

    def test_poll_auto_answers_1_with_cooldown_and_skips_when_permission_pending(self):
        state = tg_sessions._load()["pane_to_startup"][PANE]
        with patch.object(watcher.agy_models, "agy_pane_is_protected", return_value=True), \
                patch.object(watcher, "_agy_pane_matches_startup", return_value=True), \
                patch.object(watcher, "_probe_agy_tui", return_value=None), \
                patch.object(watcher, "_agy_permission_screen", return_value=self.SURVEY_SCREEN), \
                patch.object(watcher.tg_agy_permission_bridge, "poll"), \
                patch.object(watcher, "tmux_send_keys", return_value=True) as send_keys, \
                patch.object(watcher.time, "monotonic", side_effect=[10.0, 10.0, 12.1, 12.1, 15.0, 15.0]):
            watcher._poll_native_agy(PANE, state, 100)
            # Within 3s cooldown: must not send a second '1' into the reopened composer.
            watcher._poll_native_agy(PANE, state, 100)
            # After 3s cooldown: if survey still shown, retries '1'.
            watcher._poll_native_agy(PANE, state, 100)
        self.assertEqual(send_keys.call_args_list, [call(PANE, "1"), call(PANE, "1")])

        status.record_status(PANE, SESSION, {
            "agent_state": "tool_use", "tool_confirmation_pending": True, "conversation_id": SID,
        })
        watcher._last_agy_reconcile_probe.clear()
        watcher._last_agy_survey_dismiss.clear()
        with patch.object(watcher.agy_models, "agy_pane_is_protected", return_value=True), \
                patch.object(watcher, "_agy_pane_matches_startup", return_value=True), \
                patch.object(watcher, "_probe_agy_tui", return_value=None), \
                patch.object(watcher, "_agy_permission_screen", return_value=self.SURVEY_SCREEN), \
                patch.object(watcher.tg_agy_permission_bridge, "poll"), \
                patch.object(watcher, "tmux_send_keys", return_value=True) as send_keys:
            watcher._poll_native_agy(PANE, state, 100)
        send_keys.assert_not_called()

    def test_pending_message_triggers_immediate_survey_dismiss_then_delivers(self):
        tg_sessions.queue_message(PANE, "продолжай", 77)
        state = tg_sessions._load()["pane_to_startup"][PANE]
        watcher._last_agy_reconcile_probe[PANE] = 100.0
        with patch.object(watcher.agy_models, "agy_pane_is_protected", return_value=True), \
                patch.object(watcher, "_agy_pane_matches_startup", return_value=True), \
                patch.object(watcher, "_agy_composer_state", return_value="unavailable"), \
                patch.object(watcher, "_agy_permission_screen", return_value=self.SURVEY_SCREEN), \
                patch.object(watcher.tg_agy_permission_bridge, "poll"), \
                patch.object(watcher, "tmux_send_keys", return_value=True) as send_keys, \
                patch.object(watcher.time, "monotonic", return_value=100.5):
            watcher._poll_native_agy(PANE, state, 100)
        self.assertEqual(send_keys.call_args_list, [call(PANE, "1")])
        self.assertEqual(len(tg_sessions.pending_messages(PANE)), 1)


class NativeStartupModelSyncTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for target, attr, val in (
            (tg_sessions, "SESSIONS_FILE", str(root / "sessions.json")),
            (tg_resume, "RESUME_FILE", str(root / "resume.json")),
            (watcher.tg_agy_delivery, "BRAIN_DIR", root / "brain"),
            (watcher, "_last_header_digest", {}),
            (watcher, "_last_agy_reconcile_probe", {}),
            (watcher, "_last_agy_rt_poll", {}),
            (watcher, "_last_agy_survey_dismiss", {}),
            (watcher, "CHAT_ID", 12345),
        ):
            p = patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)
        tg_sessions.save_topic(PANE, 100)
        tg_sessions.save_agent(PANE, "antigravity")
        tg_sessions.save_project(PANE, "/fixture/sharaputdinimanov")
        tg_sessions.save_model_settings(PANE, "gemini-4-neon-high", "high")
        tg_sessions.save_header_msg(PANE, 555)
        tg_sessions.save_startup(PANE, {
            "session": SESSION, "project": "/fixture/sharaputdinimanov", "launcher": "/fixture/agy",
            "native": True, "ready": False, "started_at": 1000.0, "message_id": 555, "resume_id": "",
        })

    def test_waits_for_requested_model_instead_of_rendering_early_default_model(self):
        models = [
            watcher.agy_models.AgyModel("gemini-4-neon-high", "Gemini 4 Neon (High)"),
            watcher.agy_models.AgyModel("gemini-4-carbon-low", "Gemini 4 Carbon (Low)"),
        ]
        status.record_status(PANE, SESSION, {
            "agent_state": "idle", "tool_confirmation_pending": False,
            "model": {"id": "Gemini 4 Carbon (Low)", "display_name": "Gemini 4 Carbon (Low)"},
        })
        with patch.object(watcher.agy_models, "agy_pane_is_protected", return_value=True), \
                patch.object(watcher.agy_models, "_load_catalog_cache", return_value=(1.0, models, models[1])), \
                patch.object(watcher.tg_agy_permission_bridge, "poll"), \
                patch.object(watcher, "_probe_agy_tui", return_value=None), \
                patch.object(watcher, "_agy_permission_screen", return_value=""), \
                patch.object(watcher, "tg_edit", return_value={"ok": True}) as edit, \
                patch.object(watcher.time, "time", return_value=1002.0):
            state = tg_sessions._load()["pane_to_startup"][PANE]
            watcher._poll_native_agy(PANE, state, 100)
            self.assertFalse(tg_sessions._load()["pane_to_startup"][PANE]["ready"])
            edit.assert_not_called()

            # CLI finishes applying --model gemini-4-neon-high
            status.record_status(PANE, SESSION, {
                "agent_state": "idle", "tool_confirmation_pending": False,
                "model": {"id": "Gemini 4 Neon (High)", "display_name": "Gemini 4 Neon (High)", "effort": "high"},
            })
            state = tg_sessions._load()["pane_to_startup"][PANE]
            watcher._poll_native_agy(PANE, state, 100)
            self.assertTrue(tg_sessions._load()["pane_to_startup"][PANE]["ready"])
            edit.assert_called_once()
            rendered = edit.call_args.args[1]
            self.assertIn("Gemini 4 Neon (High)", rendered)
            self.assertIn("Effort: high", rendered)
            self.assertNotIn("Carbon", rendered)

    def test_timeout_falls_back_to_ready_and_refreshes_header_when_live_model_updates(self):
        models = [
            watcher.agy_models.AgyModel("gemini-4-neon-high", "Gemini 4 Neon (High)"),
            watcher.agy_models.AgyModel("gemini-4-carbon-low", "Gemini 4 Carbon (Low)"),
        ]
        status.record_status(PANE, SESSION, {
            "agent_state": "idle", "tool_confirmation_pending": False,
            "model": {"id": "Gemini 4 Carbon (Low)", "display_name": "Gemini 4 Carbon (Low)"},
        })
        with patch.object(watcher.agy_models, "agy_pane_is_protected", return_value=True), \
                patch.object(watcher.agy_models, "_load_catalog_cache", return_value=(1.0, models, models[1])), \
                patch.object(watcher.tg_agy_permission_bridge, "poll"), \
                patch.object(watcher, "_probe_agy_tui", return_value=None), \
                patch.object(watcher, "_agy_permission_screen", return_value=""), \
                patch.object(watcher, "tg_edit", return_value={"ok": True}) as edit, \
                patch.object(watcher.time, "time", return_value=1010.0):
            state = tg_sessions._load()["pane_to_startup"][PANE]
            watcher._poll_native_agy(PANE, state, 100)
            self.assertTrue(tg_sessions._load()["pane_to_startup"][PANE]["ready"])
            self.assertEqual(edit.call_count, 1)
            self.assertIn("Gemini 4 Carbon (Low)", edit.call_args.args[1])

            # Later CLI reports the real applied model: header card must update automatically.
            status.record_status(PANE, SESSION, {
                "agent_state": "idle", "tool_confirmation_pending": False,
                "model": {"id": "Gemini 4 Neon (High)", "display_name": "Gemini 4 Neon (High)", "effort": "high"},
            })
            state = tg_sessions._load()["pane_to_startup"][PANE]
            watcher._poll_native_agy(PANE, state, 100)
            self.assertEqual(edit.call_count, 2)
            self.assertIn("Gemini 4 Neon (High)", edit.call_args.args[1])
            self.assertIn("Effort: high", edit.call_args.args[1])

            # Another poll with unchanged model must not spam tg_edit.
            state = tg_sessions._load()["pane_to_startup"][PANE]
            watcher._poll_native_agy(PANE, state, 100)
            self.assertEqual(edit.call_count, 2)


class NativeUnavailableComposerAndErrorReadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for target, attr, val in (
            (tg_sessions, "SESSIONS_FILE", str(root / "sessions.json")),
            (tg_resume, "RESUME_FILE", str(root / "resume.json")),
            (watcher.tg_agy_delivery, "BRAIN_DIR", root / "brain"),
            (watcher, "_agy_unavailable_wait", {}),
            (watcher, "_agy_draft_wait", {}),
            (watcher, "_last_agy_error_probe", {}),
            (watcher, "_last_agy_reconcile_probe", {}),
            (watcher, "_last_agy_rt_poll", {}),
            (watcher, "_last_agy_survey_dismiss", {}),
        ):
            p = patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)
        tg_sessions.save_topic(PANE, 100)
        tg_sessions.save_agent(PANE, "antigravity")
        tg_sessions.save_project(PANE, "/fixture/project")
        tg_sessions.save_startup(PANE, {
            "session": SESSION, "project": "/fixture/project", "launcher": "/fixture/agy",
            "native": True, "ready": True, "display_name": "Gemini 4 Neon (High)", "live_effort": "high",
        })
        status.record_status(PANE, SESSION, {
            "agent_state": "idle", "tool_confirmation_pending": False, "conversation_id": SID,
            "model": {"id": "Gemini 4 Neon (High)", "display_name": "Gemini 4 Neon (High)", "effort": "high"},
        })

    def test_unavailable_composer_alerts_once_after_15s_with_reason_and_logs(self):
        tg_sessions.queue_message(PANE, "продолжай", 801)
        state = tg_sessions._load()["pane_to_startup"][PANE]
        watcher._last_agy_reconcile_probe[PANE] = 1000.0
        watcher._last_agy_rt_poll[PANE] = 1000.0
        with patch.object(watcher.agy_models, "agy_pane_is_protected", return_value=True), \
                patch.object(watcher, "_agy_pane_matches_startup", return_value=True), \
                patch.object(watcher, "_agy_composer_state", return_value="unavailable"), \
                patch.object(watcher, "_agy_permission_screen", return_value=""), \
                patch.object(watcher, "_agy_unavailable_reason", return_value=(
                    "включён режим прокрутки tmux (copy-mode — нажми q или Esc)", "copy_mode mode=1"
                )), \
                patch.object(watcher.tg_agy_permission_bridge, "poll"), \
                patch.object(watcher, "tg_send", return_value={"ok": True}) as send, \
                patch.object(watcher.logger, "warning") as warn:
            with patch.object(watcher.time, "monotonic", return_value=100.0):
                watcher._poll_native_agy(PANE, state, 100)
            send.assert_not_called()
            with patch.object(watcher.time, "monotonic", return_value=110.0):
                watcher._poll_native_agy(PANE, state, 100)
            send.assert_not_called()
            with patch.object(watcher.time, "monotonic", return_value=116.0):
                watcher._poll_native_agy(PANE, state, 100)
            send.assert_called_once()
            self.assertIn("copy-mode", send.call_args.args[0])
            self.assertEqual(send.call_args.kwargs["reply_to"], 801)
            warn.assert_called_once()
            self.assertTrue(tg_sessions.pending_messages(PANE)[0].get("unavailable_notice_sent"))
            # Subsequent polls do not spam.
            with patch.object(watcher.time, "monotonic", return_value=140.0):
                watcher._poll_native_agy(PANE, state, 100)
            self.assertEqual(send.call_count, 1)

    def test_read_agy_terminal_error_works_even_when_composer_replaced_by_survey(self):
        survey_error_screen = "\n".join([
            "────────────────────────────────────────────────────────────",
            "> [TG | ~/.claude/tg-integration] [tg-message-id:901] deploy",
            "⚠ agent executor error: Bad Gateway",
            "Error ID: err-901",
            "",
            " How's the CLI experience so far? Help us improve:",
            " [1] Good  [2] Fine  [3] Bad  [0] Skip",
            "? for shortcuts",
        ])
        meta_ok = subprocess.CompletedProcess([], 0, stdout=f"{SESSION} 0\n", stderr="")
        cap_ok = subprocess.CompletedProcess([], 0, stdout=survey_error_screen, stderr="")
        with patch.object(watcher.subprocess, "run", side_effect=[meta_ok, cap_ok]):
            msg = watcher._read_agy_terminal_error(PANE, SESSION, 901)
        self.assertIn("Bad Gateway", msg)
        self.assertIn("err-901", msg)
