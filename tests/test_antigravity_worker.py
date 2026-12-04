import json
import os
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import tg_antigravity as worker
import tg_sessions


PANE = "%14"
SESSION = "antigravity-123"
TOPIC = 222
MESSAGE = 987
PROMPT = "Read this:\n$(printf literal)"
SID = "43bacadb-3bb5-4ebe-a791-66f28f64aaf3"


class AntigravityTurnTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        session_file = os.path.join(temporary.name, "sessions.json")
        sessions = patch.object(tg_sessions, "SESSIONS_FILE", session_file)
        sessions.start()
        self.addCleanup(sessions.stop)
        tg_sessions.save_agent(PANE, "antigravity")
        tg_sessions.save_topic(PANE, TOPIC)
        tg_sessions.save_startup(PANE, {"session": SESSION})
        tg_sessions.save_model(PANE, "gemini-pro")
        tg_sessions.save_effort(PANE, "high")
        tg_sessions.queue_message(PANE, PROMPT, MESSAGE)
        self.item = tg_sessions.pending_messages(PANE)[0]
        self.send = Mock(return_value={"ok": True, "result": {"message_id": 321}})

    @patch.object(worker, "log")
    @patch.object(worker.tg_resume, "refresh_pane")
    @patch.object(worker, "run_cli")
    def test_consumes_prompt_once_saves_conversation_and_chunks_reply(self, run, refresh, _log):
        response = "😀" * 2500

        def run_turn(prompt, model, effort, conversation_id, still_current):
            self.assertEqual((prompt, model, effort, conversation_id), (PROMPT, "gemini-pro", "high", ""))
            self.assertEqual(tg_sessions.pending_messages(PANE), [])
            self.assertTrue(still_current())
            return 0, json.dumps({"status": "SUCCESS", "response": response, "conversation_id": SID}), ""

        run.side_effect = run_turn
        worker.handle_turn(PANE, SESSION, TOPIC, self.item, self.send)

        refresh.assert_called_once()
        self.assertEqual(tg_sessions.get_session_id(PANE), SID)
        self.assertEqual(tg_sessions.get_pane(321), PANE)
        self.assertEqual(
            [call.args[0] for call in self.send.call_args_list],
            [response[:2048], response[2048:]],
        )
        for call in self.send.call_args_list:
            self.assertEqual(call.kwargs, {"topic_id": TOPIC, "reply_to": MESSAGE, "parse_mode": "HTML"})

    @patch.object(worker, "log")
    @patch.object(worker, "run_cli")
    def test_explicit_entity_error_falls_back_to_plain_text(self, run, _log):
        run.return_value = (0, json.dumps({"status": "SUCCESS", "response": "**Answer**"}), "")
        self.send.side_effect = [
            {"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities"},
            {"ok": True},
        ]

        worker.handle_turn(PANE, SESSION, TOPIC, self.item, self.send)

        self.assertEqual([call.args[0] for call in self.send.call_args_list], ["<b>Answer</b>", "Answer"])
        self.assertIsNone(self.send.call_args.kwargs["parse_mode"])

    @patch.object(worker, "log")
    @patch.object(worker, "run_cli", side_effect=FileNotFoundError("agy"))
    def test_cli_failure_replies_and_does_not_retry(self, run, _log):
        tg_sessions.save_session_id(PANE, SID)

        worker.handle_turn(PANE, SESSION, TOPIC, self.item, self.send)

        self.assertEqual(run.call_args.args[3], SID)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(tg_sessions.pending_messages(PANE), [])
        self.assertEqual(tg_sessions.get_session_id(PANE), SID)
        self.assertIn("не удалось запустить agy", self.send.call_args.args[0])

    @patch.object(worker, "log")
    @patch.object(worker, "run_cli")
    def test_discards_response_if_pane_is_remapped(self, run, _log):
        def run_turn(*_args):
            tg_sessions.cleanup_pane(PANE)
            tg_sessions.save_agent(PANE, "antigravity")
            tg_sessions.save_topic(PANE, TOPIC + 1)
            tg_sessions.save_session_id(PANE, "replacement")
            return 0, json.dumps({"status": "SUCCESS", "response": "Old answer", "conversation_id": SID}), ""

        run.side_effect = run_turn

        with self.assertRaises(worker.WorkerStopped):
            worker.handle_turn(PANE, SESSION, TOPIC, self.item, self.send)

        self.send.assert_not_called()
        self.assertEqual(tg_sessions.get_session_id(PANE), "replacement")

    @patch.object(worker, "run_cli")
    def test_ignores_queue_from_reused_pane_id_until_registered(self, run):
        with patch.object(worker.time, "sleep", side_effect=worker.WorkerStopped):
            with self.assertRaises(worker.WorkerStopped):
                worker.worker_loop(PANE, "antigravity-999", self.send)
        run.assert_not_called()
        self.assertEqual(tg_sessions.pending_messages(PANE), [self.item])


class AntigravityCliTests(unittest.TestCase):
    @patch.object(worker, "agy_binary", return_value="/mock/agy")
    @patch.object(worker.subprocess, "Popen")
    def test_passes_literal_prompt_and_existing_conversation(self, popen, _binary):
        process = popen.return_value.__enter__.return_value
        process.communicate.return_value = ("{}", "")
        process.returncode = 0

        self.assertEqual(worker.run_cli(PROMPT, "gemini-pro", "high", SID, lambda: True), (0, "{}", ""))

        self.assertEqual(popen.call_args.args[0], [
            "/mock/agy", "-p", PROMPT, "--output-format", "json", "--conversation", SID,
            "--model", "gemini-pro", "--effort", "high",
        ])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)

    @patch.object(worker, "agy_binary", return_value="/mock/agy")
    @patch.object(worker.subprocess, "Popen")
    @patch.object(worker.os, "killpg")
    def test_stops_process_group_on_cancellation(self, killpg, popen, _binary):
        process = popen.return_value.__enter__.return_value
        process.communicate.side_effect = [subprocess.TimeoutExpired("agy", 0.5), ("", "")]
        still_current = Mock(side_effect=[True, False])

        with self.assertRaises(worker.WorkerStopped):
            worker.run_cli(PROMPT, "", "", "", still_current)

        killpg.assert_called_once_with(process.pid, signal.SIGTERM)
        self.assertEqual(popen.call_args.args[0], ["/mock/agy", "-p", PROMPT, "--output-format", "json"])

    @patch.object(worker, "log")
    def test_missing_login_has_actionable_reply(self, _log):
        _, error = worker.parse_result(1, "", "authentication required")
        self.assertIn("войди в Google", error)

    def test_reports_failed_json_result(self):
        payload = json.dumps({"status": "ERROR", "error": "Login required"})
        self.assertEqual(worker.parse_result(1, payload, ""), ("", "❌ Antigravity: Login required"))


if __name__ == "__main__":
    unittest.main()
