"""Exercise the native Antigravity launch and Telegram routing in isolation."""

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

import tg_agy_delivery
import tg_agy_status
import tg_reply_watcher as watcher
import tg_resume
import tg_sessions


class FinishedPolling(Exception):
    pass


class AntigravityRoutingTests(unittest.TestCase):
    def test_native_model_is_visible_before_first_turn_and_conversation_resumes(self):
        topic, chat, user = 801, -1001, 1901
        conversation = "13a4764b-b3b2-4ecc-aa2e-2ff4b1518fc4"
        panes = ["%71", "%72"]
        prompts = ["Keep this 'literal'.\nNext line.", "What did I say?"]
        message_ids = [104, 105]
        expected_prompts = [
            f"{watcher.PROMPT_MARKER} [tg-message-id:{message_id}] {prompt}"
            for message_id, prompt in zip(message_ids, prompts)
        ]
        model = {"id": "sample-high", "display_name": "Native Sample (High)", "effort": "high"}

        def update(message_id, text):
            return {"update_id": message_id, "message": {
                "chat": {"id": chat}, "from": {"id": user},
                "message_id": message_id, "message_thread_id": topic, "text": text,
            }}

        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            binary = root / "Library/Application Support/GeminiNetSwitch/bin/agy"
            binary.parent.mkdir(parents=True)
            binary.touch(mode=0o700)
            project = root / "project"
            project.mkdir()
            brain = root / "brain"
            transcript = brain / conversation / ".system_generated/logs/transcript.jsonl"
            transcript.parent.mkdir(parents=True)
            sessions_path = root / "sessions.json"
            offset = root / "offset"
            offset.write_text("0", encoding="utf-8")
            stack.enter_context(patch.dict(os.environ, {"PATH": str(root), "HOME": str(root)}))
            stack.enter_context(patch.object(tg_sessions, "SESSIONS_FILE", str(sessions_path)))
            stack.enter_context(patch.object(tg_resume, "RESUME_FILE", str(root / "resume.json")))
            stack.enter_context(patch.object(tg_agy_delivery, "BRAIN_DIR", brain))
            for name, value in {
                "BOT_TOKEN": "fake-token", "CHAT_ID": chat, "USER_ID": user,
                "PID_FILE": str(root / "watcher.pid"), "OFFSET_FILE": str(offset),
                "PROJECTS_ROOT": str(root), "TERMINAL_MODE": "none",
            }.items():
                stack.enter_context(patch.object(watcher, name, value))
            for name in ("setup_logging", "poll_codex_progress", "check_dead_panes"):
                stack.enter_context(patch.object(watcher, name))
            stack.enter_context(patch.object(watcher.signal, "signal"))
            stack.enter_context(redirect_stdout(io.StringIO()))
            launches = []
            live_panes = {}
            input_buffers = {}
            pasted = {}
            submitted = []
            trusted = []

            def publish_status(pane, *, session_id=conversation, pending_confirmation=False):
                registration = tg_sessions._load()["pane_to_startup"][pane]
                self.assertTrue(registration["native"])
                command = shlex.split(launches[panes.index(pane)]["statusLine"]["command"])
                self.assertEqual(command[:2], [sys.executable, tg_agy_status.__file__])
                payload = {"model": model, "conversation_id": session_id,
                           "agent_state": "idle", "tool_confirmation_pending": pending_confirmation}
                with patch.dict(os.environ, {"TMUX_PANE": pane}), \
                        patch.object(sys, "argv", command[1:]), \
                        patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode("utf-8")))):
                    tg_agy_status.main()
                self.assertEqual(tg_agy_status.native_status(pane)["display_name"], model["display_name"])

            def run(argv, **kwargs):
                if argv[0] == str(binary):
                    self.assertEqual(argv[-1], "models", f"Unexpected separate agy invocation: {argv}")
                    return subprocess.CompletedProcess(argv, 0, "sample-high  Sample (High)\n", "")
                self.assertEqual(argv[0], "tmux")
                command = argv[1]
                stdout = ""
                if command == "new-session":
                    session = argv[argv.index("-s") + 1]
                    self.assertEqual(argv[argv.index("-c") + 1], str(project.resolve()))
                    self.assertEqual(argv[7], str(binary))
                    self.assertNotIn("-p", argv[7:])
                    pane = panes[len(launches)]
                    if launches:
                        self.assertEqual(argv[argv.index("--conversation") + 1], conversation)
                    launches.append(json.loads(argv[argv.index("--settings") + 1]))
                    live_panes[pane] = session
                elif command == "list-panes":
                    if "-t" in argv:
                        session = argv[argv.index("-t") + 1]
                        stdout = next(pane for pane, name in live_panes.items() if name == session) + "\n"
                    elif argv[-1] == "#{pane_id} #{session_name}":
                        stdout = "\n".join(f"{pane} {name}" for pane, name in live_panes.items())
                    else:
                        stdout = "\n".join(live_panes)
                elif command == "display-message":
                    session = live_panes.get(argv[argv.index("-t") + 1], "")
                    if argv[-1] == "#{session_name} #{cursor_y} #{cursor_x} #{pane_in_mode}":
                        pane = argv[argv.index("-t") + 1]
                        text = pasted.get(pane, "")
                        lines = text.split("\n")
                        stdout = f"{session} {len(lines)} {2 + len(lines[-1])} 0\n"
                    elif argv[-1] == "#{pane_in_mode}":
                        stdout = "0\n"
                    elif argv[-1] == "#{session_name}\t#{pane_dead}\t#{pane_current_path}\t#{pane_start_command}":
                        stdout = f"{session}\t0\t{project.resolve()}\t{shlex.quote(str(binary))} --settings\n"
                    else:
                        self.assertEqual(argv[-1], "#{session_name}")
                        stdout = session + "\n"
                elif command == "capture-pane":
                    if "-J" in argv and not trusted:
                        stdout = (
                            f"Accessing workspace:\n\n  {project.resolve()}\n\n"
                            "Do you trust the contents of this project?\n\n"
                            "Antigravity CLI requires permission to read, edit, and execute files here.\n\n"
                            "> Yes, I trust this folder\n  No, exit\n\n  ↑/↓ Navigate · enter Confirm\n"
                        )
                    elif (text := pasted.get(argv[argv.index("-t") + 1])):
                        rows = text.split("\n")
                        stdout = "\n".join(["──────", "> " + rows[0], *("  " + row for row in rows[1:]), "──────"])
                    else:
                        stdout = (
                            "──────\n\x1b[94m>\x1b[39m \x1b[90m"
                            "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)"
                            "\x1b[39m\n──────\n"
                        )
                elif command == "load-buffer":
                    input_buffers[argv[argv.index("-b") + 1]] = kwargs["input"]
                elif command == "paste-buffer":
                    pasted[argv[argv.index("-t") + 1]] = input_buffers.pop(argv[argv.index("-b") + 1])
                elif command == "send-keys":
                    self.assertEqual(argv[-1], "Enter")
                    pane = argv[argv.index("-t") + 1]
                    if pane not in pasted:
                        self.assertEqual(trusted, [])
                        self.assertEqual(pane, panes[0])
                        trusted.append(pane)
                        return subprocess.CompletedProcess(argv, 0, stdout, "")
                    prompt = pasted.pop(pane)
                    index = len(submitted)
                    self.assertEqual(prompt, expected_prompts[index])
                    submitted.append((pane, prompt))
                    rows = [
                        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE",
                         "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>"},
                        {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                         "content": f"Answer {index + 1}"},
                    ]
                    with transcript.open("a", encoding="utf-8") as output:
                        for row in rows:
                            output.write(json.dumps(row) + "\n")
                    publish_status(pane)
                else:
                    self.fail(f"Unexpected tmux command: {argv}")
                return subprocess.CompletedProcess(argv, 0, stdout, "")

            stack.enter_context(patch.object(subprocess, "run", side_effect=run))
            outbound = []
            replies = []

            def poll_batches():
                yield [update(100, "/newgemini project")]
                self.assertEqual(len(launches), 1)
                self.assertEqual(submitted, [])
                yield []  # Confirm the native workspace dialog before CLI reports readiness.
                self.assertEqual(trusted, [panes[0]])
                self.assertEqual(submitted, [])
                publish_status(panes[0], session_id="")
                yield []
                self.assertTrue(any(model["display_name"] in text and "Effort: high" in text
                                    for text in outbound), outbound)
                messages_before_query = len(outbound)
                yield [update(101, "/model")]
                self.assertTrue(any("Сейчас в топике · Native Sample · High" in text
                                    for text in outbound[messages_before_query:]), outbound)
                self.assertEqual(submitted, [])
                publish_status(panes[0], session_id="", pending_confirmation=True)
                yield [update(message_ids[0], prompts[0])]
                self.assertEqual(submitted, [])
                publish_status(panes[0], session_id="")
                yield []  # Allow the watcher to submit the queued turn.
                yield []  # Let transcript polling collect the first response.
                self.assertEqual(replies, [(topic, message_ids[0], "Answer 1")])
                self.assertEqual(tg_resume.get(topic)["session_id"], conversation)
                live_panes.clear()
                sessions_path.unlink()
                yield [update(message_ids[1], prompts[1])]
                self.assertEqual(len(launches), 2)
                publish_status(panes[1])
                yield []  # One cycle for submission, another to collect the response.
                yield []
                raise FinishedPolling

            batches = poll_batches()

            def telegram(method, params=None, **_kwargs):
                if method == "getUpdates":
                    return {"ok": True, "result": next(batches)}
                if method == "createForumTopic":
                    return {"ok": True, "result": {"message_thread_id": topic}}
                if method == "sendMessage" and "reply_to_message_id" in params:
                    replies.append((params["message_thread_id"], params["reply_to_message_id"], params["text"]))
                elif method in ("sendMessage", "editMessageText"):
                    outbound.append(params["text"])
                return {"ok": True, "result": {"message_id": 700}}

            stack.enter_context(patch.object(watcher, "tg_api", side_effect=telegram))
            with self.assertRaises(FinishedPolling):
                watcher.main()

            self.assertEqual(submitted, list(zip(panes, expected_prompts)))
            self.assertEqual(replies, [(topic, message_ids[0], "Answer 1"),
                                       (topic, message_ids[1], "Answer 2")])
            self.assertEqual(int(offset.read_text(encoding="utf-8")), message_ids[1] + 1)
