"""Exercise Telegram polling and the Antigravity worker with a fake agy CLI."""

import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import tg_antigravity as worker
import tg_reply_watcher as watcher
import tg_resume
import tg_sessions


class FinishedPolling(Exception):
    pass


class AntigravityRoutingTests(unittest.TestCase):
    def test_two_topic_messages_use_selected_model_and_continue_conversation(self):
        first_pane, second_pane = "%71", "%72"
        topic = 801
        chat = -1001
        user = 1901
        conversation = "13a4764b-b3b2-4ecc-aa2e-2ff4b1518fc4"
        prompts = ["Keep this 'literal'.\nNext line.", "What did I say?"]
        cli_prompts = [f"{watcher.PROMPT_MARKER} {prompt}" for prompt in prompts]
        first_message = 104
        second_message = 105

        def update(message_id, text):
            return {"update_id": message_id, "message": {
                "chat": {"id": chat}, "from": {"id": user},
                "message_id": message_id, "message_thread_id": topic, "text": text,
            }}

        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            argv_log = root / "agy.jsonl"
            binary = root / "agy"
            binary.write_text(
                "#!/bin/sh\n"
                f"exec {shlex.quote(sys.executable)} - \"$@\" <<'PYTHON'\n"
                "import json, sys\n"
                "args = sys.argv[1:]\n"
                "if args == ['models']:\n"
                "    print('sample-low  Sample (Low)')\n"
                "    print('sample-high  Sample (High)')\n"
                "else:\n"
                f"    with open({str(argv_log)!r}, 'a') as output:\n"
                "        print(json.dumps(args), file=output)\n"
                f"    print(json.dumps(dict(status='SUCCESS', conversation_id={conversation!r},"
                " response='Echo: ' + args[1])))\n"
                "PYTHON\n",
                encoding="utf-8",
            )
            binary.chmod(0o700)
            stack.enter_context(patch.dict(os.environ, {"PATH": str(root)}))
            stack.enter_context(patch.object(tg_sessions, "SESSIONS_FILE", str(root / "sessions.json")))
            stack.enter_context(patch.object(tg_resume, "RESUME_FILE", str(root / "resume.json")))
            project = root / "project"
            project.mkdir()
            for name, value in {
                "BOT_TOKEN": "fake-token", "CHAT_ID": chat, "USER_ID": user,
                "PID_FILE": str(root / "watcher.pid"), "OFFSET_FILE": str(root / "offset"),
                "PROJECTS_ROOT": str(root), "TERMINAL_MODE": "none",
            }.items():
                stack.enter_context(patch.object(watcher, name, value))
            for name in ("setup_logging", "sync_topic_titles", "poll_codex_progress", "check_dead_panes"):
                stack.enter_context(patch.object(watcher, name))
            stack.enter_context(patch.object(watcher.signal, "signal"))
            stack.enter_context(redirect_stdout(io.StringIO()))
            tmux_send = stack.enter_context(patch.object(watcher, "tmux_send"))
            codex_send = stack.enter_context(patch.object(watcher, "tmux_send_codex"))

            (root / "offset").write_text("0", encoding="utf-8")
            launches = []
            live_panes = {}
            real_run = subprocess.run

            def run(argv, **kwargs):
                if argv[0] == str(binary):
                    return real_run(argv, **kwargs)
                self.assertEqual(argv[0], "tmux")
                command = argv[1]
                stdout = ""
                if command == "new-session":
                    session = argv[argv.index("-s") + 1]
                    self.assertEqual(argv[argv.index("-c") + 1], str(project.resolve()))
                    self.assertEqual(argv[-2:], [sys.executable, worker.__file__])
                    pane = first_pane if not launches else second_pane
                    launches.append(session)
                    live_panes[pane] = session
                elif command == "list-panes":
                    if "-t" in argv:
                        session = argv[argv.index("-t") + 1]
                        stdout = next(pane for pane, name in live_panes.items() if name == session) + "\n"
                    else:
                        stdout = "\n".join(live_panes)
                elif command == "display-message":
                    pane = argv[argv.index("-t") + 1]
                    self.assertEqual(argv[-1], "#{session_name}")
                    stdout = live_panes[pane] + "\n"
                else:
                    self.fail(f"Unexpected tmux command: {argv}")
                return subprocess.CompletedProcess(argv, 0, stdout, "")

            stack.enter_context(patch.object(subprocess, "run", side_effect=run))

            def run_worker(pane, message_id, cli_prompt):
                self.assertEqual(tg_sessions.pending_messages(pane), [{"text": cli_prompt, "message_id": message_id}])
                with patch.dict(os.environ, {"TMUX_PANE": pane}), \
                        patch.object(worker.time, "sleep", side_effect=worker.WorkerStopped):
                    worker.main()
                self.assertEqual(tg_sessions.pending_messages(pane), [])
                self.assertEqual(tg_sessions.get_session_id(pane), conversation)

            def poll_batches():
                yield [update(100, "/newgemini project"), update(101, "/model sample-low"),
                       update(102, "/effort high"), update(first_message, prompts[0])]
                self.assertEqual(tg_sessions.get_model_settings(first_pane), ("sample-high", "high"))
                run_worker(first_pane, first_message, cli_prompts[0])
                self.assertEqual(tg_resume.get(topic)["session_id"], conversation)
                # Simulate the tmux server and temporary session state being lost on reboot.
                live_panes.clear()
                Path(tg_sessions.SESSIONS_FILE).unlink()
                yield [update(second_message, prompts[1])]
                run_worker(second_pane, second_message, cli_prompts[1])
                raise FinishedPolling

            batches = poll_batches()
            replies = []

            def telegram(method, params=None, **_kwargs):
                if method == "getUpdates":
                    return {"ok": True, "result": next(batches)}
                if method == "createForumTopic":
                    return {"ok": True, "result": {"message_thread_id": topic}}
                if method == "sendMessage" and "reply_to_message_id" in params:
                    replies.append((params["message_thread_id"], params["reply_to_message_id"], params["text"]))
                return {"ok": True, "result": {"message_id": 700}}

            stack.enter_context(patch.object(watcher, "tg_api", side_effect=telegram))
            with self.assertRaises(FinishedPolling):
                watcher.main()

            tmux_send.assert_not_called()
            codex_send.assert_not_called()
            self.assertEqual(replies, [(topic, first_message, "Echo: " + cli_prompts[0]),
                                       (topic, second_message, "Echo: " + cli_prompts[1])])
            self.assertEqual(int((root / "offset").read_text()), second_message + 1)
            first, second = [json.loads(line) for line in argv_log.read_text().splitlines()]
            for args, prompt in zip((first, second), cli_prompts):
                self.assertEqual(args[:2], ["-p", prompt])
                flags = dict(zip(args[2::2], args[3::2]))
                self.assertEqual(flags["--output-format"], "json")
                self.assertEqual(flags["--model"], "sample-high")
                self.assertEqual(flags["--effort"], "high")
            self.assertNotIn("--conversation", first)
            self.assertEqual(second[second.index("--conversation") + 1], conversation)
