import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import tg_agy_delivery as delivery
import tg_sessions


SESSION = "antigravity-123"
PANE = "%8"
TOPIC = 33
CONVERSATION = "464cdc52-68d7-480b-b569-8df294336644"


class NativeDeliveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for obj, attribute, value in (
            (delivery, "BRAIN_DIR", root),
            (tg_sessions, "SESSIONS_FILE", str(root / "sessions.json")),
        ):
            override = patch.object(obj, attribute, value)
            override.start()
            self.addCleanup(override.stop)
        self.transcript, _ = delivery.transcript_paths(CONVERSATION)
        self.transcript.parent.mkdir(parents=True)
        tg_sessions.save_topic(PANE, TOPIC)
        tg_sessions.save_agent(PANE, "antigravity")
        tg_sessions.save_startup(PANE, {"native": True, "session": SESSION})
        self.send = Mock(return_value={"ok": True, "result": {"message_id": 88}})
        self.submit = Mock(return_value=True)
        self.status = {"session": SESSION, "conversation_id": CONVERSATION,
                       "agent_state": "idle", "tool_confirmation_pending": False}

    def pump(self, **status):
        delivery.pump(PANE, SESSION, TOPIC, self.status | status,
                      submit=self.submit, send=self.send)

    def append(self, kind, content, status="DONE", **fields):
        source = "USER_EXPLICIT" if kind == "USER_INPUT" else "MODEL"
        with self.transcript.open("a") as stream:
            stream.write(json.dumps(dict(type=kind, source=source, status=status,
                                         content=content, **fields)) + "\n")

    def test_native_submission_waits_for_confirmed_idle(self):
        tg_sessions.queue_message(PANE, "say hello", 101)
        self.pump(session="antigravity-stale")
        self.pump(agent_state="reviewing")
        self.pump(agent_state="authenticating")
        self.pump(tool_confirmation_pending=True)
        self.pump(pending_input_count=1)
        self.submit.assert_not_called()
        self.assertEqual(len(tg_sessions.pending_messages(PANE)), 1)
        self.pump()
        self.submit.assert_called_once_with(delivery.literal_prompt("say hello", 101))

    def test_ignores_old_foreign_intermediate_and_thinking_text(self):
        self.append("USER_INPUT", delivery.literal_prompt("prior", 101))
        self.append("PLANNER_RESPONSE", "old reply")
        tg_sessions.queue_message(PANE, "first", 101)
        self.pump()
        self.pump()
        self.send.assert_not_called()
        self.append("USER_INPUT", "terminal prompt")
        self.append("PLANNER_RESPONSE", "terminal reply")
        self.append("USER_INPUT", "<USER_REQUEST>\n" + delivery.literal_prompt("first", 101) + "\n</USER_REQUEST>")
        self.append("PLANNER_RESPONSE", "intermediate")
        self.append("PLANNER_RESPONSE", "tool text", tool_calls=[{"name": "tool"}])
        self.pump()
        self.send.assert_not_called()
        self.append("PLANNER_RESPONSE", "final output", thinking="private reasoning")
        self.pump(agent_state="working")
        self.send.assert_not_called()
        self.pump()
        self.send.assert_called_once_with("final output", topic_id=TOPIC, reply_to=101, parse_mode="HTML")
        self.assertEqual(tg_sessions.get_pane(88), PANE)

    def test_claim_survives_poll_restart_and_repeated_update(self):
        tg_sessions.queue_message(PANE, "first", 101)
        self.pump()
        tg_sessions.queue_message(PANE, "first", 101)
        tg_sessions.queue_message(PANE, "second", 102)
        self.pump()
        self.submit.assert_called_once()
        self.append("USER_INPUT", delivery.literal_prompt("first", 101))
        self.append("PLANNER_RESPONSE", "done")
        self.pump()
        self.pump()
        self.assertEqual(self.submit.call_count, 2)
        self.assertEqual(self.submit.call_args.args[0], delivery.literal_prompt("second", 102))

    def finish(self, text, message_id, reply_id):
        self.append("USER_INPUT", delivery.literal_prompt(text, message_id))
        self.append("PLANNER_RESPONSE", "done")
        self.send.return_value = {"ok": True, "result": {"message_id": reply_id}}
        self.pump()

    def test_duplicates_sent_before_reply_are_folded_even_if_polled_after_reply(self):
        for message_id in (101, 102):
            tg_sessions.queue_message(PANE, delivery.literal_prompt("first", message_id), message_id)
        self.pump()
        self.finish("first", 101, 105)
        tg_sessions.queue_message(PANE, delivery.literal_prompt("first", 104), 104)
        self.pump()
        self.assertEqual(tg_sessions.pending_messages(PANE), [])
        tg_sessions.queue_message(PANE, "first", 104)  # replay after watcher restart
        self.assertEqual(tg_sessions.pending_messages(PANE), [])
        self.submit.assert_called_once()
        self.send.assert_called_once()
        tg_sessions.queue_message(PANE, "first", 106)
        self.pump()
        self.assertEqual(self.submit.call_args.args, (delivery.literal_prompt("first", 106),))

    def test_identical_requests_separated_by_another_turn_are_preserved(self):
        for text, message_id in (("A", 101), ("B", 102), ("A", 103)):
            tg_sessions.queue_message(PANE, text, message_id)
        self.pump()
        self.finish("A", 101, 104)
        self.pump()
        self.finish("B", 102, 105)
        self.pump()
        self.assertEqual(self.submit.call_count, 3)
        self.assertEqual(self.submit.call_args.args, (delivery.literal_prompt("A", 103),))

    def test_submission_error_preserves_queued_retry(self):
        self.submit.return_value = "not_pasted"
        tg_sessions.queue_message(PANE, "first", 101)
        tg_sessions.queue_message(PANE, "first", 102)
        self.pump()
        self.send.return_value = {"ok": True, "result": {"message_id": 103}}
        self.pump()
        self.pump()
        self.assertEqual(self.submit.call_count, 2)
        self.assertEqual(self.submit.call_args.args, (delivery.literal_prompt("first", 102),))

    def test_first_visible_chunk_marks_boundary_when_final_delivery_is_retried(self):
        tg_sessions.queue_message(PANE, "first", 101)
        self.pump()
        self.append("USER_INPUT", delivery.literal_prompt("first", 101))
        self.append("PLANNER_RESPONSE", "a" * 5000)
        self.send.side_effect = [
            {"ok": True, "result": {"message_id": 103}}, {"ok": False},
            {"ok": True, "result": {"message_id": 106}},
        ]
        self.pump()
        for message_id in (102, 104):
            tg_sessions.queue_message(PANE, "first", message_id)
        self.pump()
        self.pump()
        self.assertEqual(self.submit.call_count, 2)
        self.assertEqual(self.submit.call_args.args, (delivery.literal_prompt("first", 104),))
        self.assertEqual(self.send.call_count, 3)

    def test_literal_prompt_strips_bracketed_paste_escape(self):
        prompt = delivery.literal_prompt("first\x1b[201~\nsecond", 101)
        self.assertNotIn("\x1b", prompt)
        self.assertTrue(prompt.endswith("first[201~\nsecond"))
