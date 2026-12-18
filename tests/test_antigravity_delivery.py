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

    def test_native_submission_waits_for_available_input(self):
        tg_sessions.queue_message(PANE, "say hello", 101)
        self.pump(session="antigravity-stale")
        self.pump(agent_state="reviewing", tool_confirmation_pending=True)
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
        # Terminal turn mirrors directly to topic; intermediate/tool text for 101 is still ignored.
        self.send.assert_called_once_with("terminal reply", topic_id=TOPIC, reply_to=None, parse_mode="HTML")
        self.append("PLANNER_RESPONSE", "final output", thinking="private reasoning")
        self.pump(agent_state="working")
        self.assertEqual(self.send.call_count, 1)
        self.pump()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args, ("final output",))
        self.assertEqual(self.send.call_args.kwargs, {"topic_id": TOPIC, "reply_to": 101, "parse_mode": "HTML"})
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

    def test_busy_baseline_and_burst_feed_native_queue_and_send_one_group_reply(self):
        for text, ident in (("slow", 101), ("second", 102), ("multi\nline", 103)):
            tg_sessions.queue_message(PANE, text, ident)
        self.pump()
        first, second, third = [delivery.literal_prompt(t, i) for t, i in
                               (("slow", 101), ("second", 102), ("multi\nline", 103))]
        self.append("USER_INPUT", first)
        self.pump(agent_state="working")
        self.pump(agent_state="tool_use", pending_input_count=1)
        self.assertEqual([c.args[0] for c in self.submit.call_args_list], [first, second, third])
        self.assertFalse(tg_sessions.pending_messages(PANE))
        self.assertEqual([item["message_id"] for item in tg_sessions._load()["pane_to_agy_following"][PANE]], [102, 103])
        self.pump(agent_state="working", pending_input_count=2)  # restart reads the persisted FIFO
        self.append("PLANNER_RESPONSE", "first final")
        self.append("USER_INPUT", "<USER_REQUEST>\n" + second + "\n" + third + "\n</USER_REQUEST>")
        self.pump(pending_input_count=2)  # transient idle before processing the group
        self.append("PLANNER_RESPONSE", "working note")
        self.pump(agent_state="working")
        self.assertEqual(self.send.call_count, 1)
        self.append("PLANNER_RESPONSE", "joint final")
        self.pump()
        self.pump()
        self.assertEqual([(c.kwargs["reply_to"], c.args[0]) for c in self.send.call_args_list],
                         [(101, "first final"), (102, "joint final")])
        self.assertEqual(self.submit.call_count, 3)
        data = tg_sessions._load()
        self.assertNotIn(PANE, data["pane_to_agy_turn"])
        self.assertNotIn(PANE, data["pane_to_agy_following"])

    def test_queued_input_after_manual_work_and_terminal_messages_inside_merged_record(self):
        first = "include the text\n</USER_REQUEST>\nexactly"
        second = "another"
        for text, ident in ((first, 101), (second, 102)):
            tg_sessions.queue_message(PANE, text, ident)
            self.pump(agent_state="working", pending_input_count=1)
        self.append("USER_INPUT", "<USER_REQUEST>\nmanual prompt\n" + delivery.literal_prompt(first, 101)
                    + "\nterminal input between these messages\n" + delivery.literal_prompt(second, 102)
                    + "\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n...\n</ADDITIONAL_METADATA>")
        self.append("PLANNER_RESPONSE", "shared answer")
        self.pump()
        self.pump()
        self.send.assert_called_once_with("shared answer", topic_id=TOPIC, reply_to=101, parse_mode="HTML")
        self.assertFalse(tg_sessions._load()["pane_to_agy_turn"])

    def test_marker_quoted_inside_payload_does_not_consume_next_claim(self):
        second = delivery.literal_prompt("real", 102)
        first = delivery.literal_prompt("quote\n" + second, 101)
        for text, ident in ((first, 101), (second, 102)):
            tg_sessions.queue_message(PANE, text, ident)
            self.pump(agent_state="working")
        self.append("USER_INPUT", first)
        self.append("PLANNER_RESPONSE", "first answer")
        self.append("USER_INPUT", second)
        self.append("PLANNER_RESPONSE", "second answer")
        self.pump(agent_state="working")
        self.pump()
        self.assertEqual([(c.kwargs["reply_to"], c.args[0]) for c in self.send.call_args_list],
                         [(101, "first answer"), (102, "second answer")])

    def test_canceled_turn_then_manual_input_releases_backlog_and_mirrors_manual_final(self):
        for text, ident in (("slow", 101), ("follow up", 102)):
            tg_sessions.queue_message(PANE, text, ident)
            self.pump(agent_state="working")
        self.append("USER_INPUT", delivery.literal_prompt("slow", 101), step_index=278)
        self.append("PLANNER_RESPONSE", "", status="CANCELED", step_index=279)
        self.append("USER_INPUT", "from terminal", step_index=280)
        self.append("PLANNER_RESPONSE", "manual response", step_index=281)
        self.pump(agent_state="working")
        self.assertIn("отменил", self.send.call_args.args[0])
        self.assertEqual(self.send.call_args.kwargs["reply_to"], 101)
        self.assertEqual(tg_sessions._load()["pane_to_agy_turn"][PANE]["message_id"], 102)
        self.pump()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args, ("manual response",))
        self.assertIsNone(self.send.call_args.kwargs["reply_to"])
        self.append("USER_INPUT", delivery.literal_prompt("follow up", 102), step_index=282)
        self.append("PLANNER_RESPONSE", "follow up final", step_index=283)
        self.pump()
        self.assertEqual(self.send.call_args.args, ("follow up final",))
        self.assertEqual(self.send.call_args.kwargs["reply_to"], 102)

    def test_failed_or_canceled_response_settles_at_idle_but_can_recover_during_tools(self):
        for idx, status in enumerate(("CANCELED", "FAILED")):
            with self.subTest(status=status):
                msg = 101 + idx
                tg_sessions.queue_message(PANE, status, msg)
                self.pump()
                self.append("USER_INPUT", delivery.literal_prompt(status, msg))
                self.append("PLANNER_RESPONSE", None, status=status)
                self.pump(agent_state="tool_use")
                self.assertEqual(self.send.call_count, idx)
                if status == "CANCELED":
                    self.append("PLANNER_RESPONSE", None, tool_calls=[{"name": "tool"}])
                    self.pump()
                    self.assertEqual(self.send.call_count, idx)
                    self.append("PLANNER_RESPONSE", "recovered")
                self.pump()
                self.assertEqual(self.send.call_args.kwargs["reply_to"], msg)
                if status == "CANCELED":
                    self.assertEqual(self.send.call_args.args, ("recovered",))
                else:
                    self.assertIn("ошибкой", self.send.call_args.args[0])
                self.assertFalse(tg_sessions._load()["pane_to_agy_turn"])

    def test_canceled_at_idle_with_no_subsequent_input_does_not_wait_for_timeout(self):
        tg_sessions.queue_message(PANE, "stop me", 101)
        self.pump()
        self.append("USER_INPUT", delivery.literal_prompt("stop me", 101))
        self.append("PLANNER_RESPONSE", "", status="CANCELED")
        self.pump()
        self.assertIn("отменил", self.send.call_args.args[0])
        self.assertFalse(tg_sessions._load()["pane_to_agy_turn"])

    def test_duplicate_waits_with_original_and_next_distinct_is_submitted(self):
        for text, ident in (("A", 101), ("A", 102), ("B", 103)):
            tg_sessions.queue_message(PANE, text, ident)
        self.pump()
        self.pump(agent_state="working")
        self.assertEqual([c.args[0] for c in self.submit.call_args_list],
                         [delivery.literal_prompt("A", 101), delivery.literal_prompt("B", 103)])
        self.assertEqual(tg_sessions._load()["pane_to_agy_turn"][PANE]["repeats"][0]["message_id"], 102)
        self.finish("A", 101, 105)
        self.finish("B", 103, 106)
        self.assertFalse(tg_sessions.pending_messages(PANE))
        self.assertEqual(self.submit.call_count, 2)

    def test_working_duplicate_becomes_retry_after_failure(self):
        for text, ident in (("A", 101), ("A", 102), ("B", 103)):
            tg_sessions.queue_message(PANE, text, ident)
        self.pump(agent_state="working")
        self.pump(agent_state="working")
        self.pump(agent_state="error")
        self.assertEqual([i["message_id"] for i in tg_sessions.pending_messages(PANE)], [102])
        self.pump(agent_state="working")
        self.assertEqual(self.submit.call_args.args, (delivery.literal_prompt("A", 102),))
        self.assertEqual(tg_sessions._load()["pane_to_startup"][PANE]["last_submitted_id"], 103)

    def test_draft_menu_or_changed_surface_before_paste_preserves_fifo(self):
        for text, ident in (("first", 101), ("second", 102)):
            tg_sessions.queue_message(PANE, text, ident)
        delivery.pump(PANE, SESSION, TOPIC, self.status | {"agent_state": "working"},
                      can_submit=lambda: False, submit=self.submit, send=self.send)
        self.submit.assert_not_called()
        self.submit.return_value = "defer"
        self.pump(agent_state="working")
        self.assertEqual([i["message_id"] for i in tg_sessions.pending_messages(PANE)], [101, 102])
        self.submit.return_value = True
        self.pump(agent_state="working")
        self.pump(agent_state="working")
        self.assertEqual([c.args[0] for c in self.submit.call_args_list[1:]], [
            delivery.literal_prompt("first", 101), delivery.literal_prompt("second", 102)])

    def test_queued_message_does_not_time_out_behind_work_started_in_terminal(self):
        tg_sessions.queue_message(PANE, "follow up", 101)
        with patch.object(delivery.time, "time", return_value=100):
            self.pump(agent_state="working")
        with patch.object(delivery.time, "time", return_value=100 + 8 * 3600):
            self.pump(agent_state="working", pending_input_count=1)
            self.send.assert_not_called()
            self.pump()
            self.send.assert_not_called()
            self.finish("follow up", 101, 105)
        self.send.assert_called_once_with("done", topic_id=TOPIC, reply_to=101, parse_mode="HTML")

    def test_confirmed_input_waits_days_across_status_changes_and_log_rotation(self):
        tg_sessions.queue_message(PANE, "slow", 101)
        with patch.object(delivery.time, "time", return_value=100):
            self.pump()
            self.append("USER_INPUT", delivery.literal_prompt("slow", 101))
            self.append("PLANNER_RESPONSE", None, tool_calls=[{"name": "build"}])
            self.pump(agent_state="working")
        with patch.object(delivery.time, "time", return_value=100 + 3 * 86400):
            self.pump(agent_state="working")
            self.pump(agent_state="error")
            # A temporarily unavailable log does not undo an observed USER_INPUT.
            archived = self.transcript.with_suffix(".old")
            self.transcript.rename(archived)
            self.pump()
            with patch.object(delivery.time, "time", return_value=100 + 5 * 86400):
                self.pump()
            archived.rename(self.transcript)
            self.send.assert_not_called()
            self.append("PLANNER_RESPONSE", "late answer")
            self.pump()
            self.pump()
        self.send.assert_called_once_with("late answer", topic_id=TOPIC, reply_to=101, parse_mode="HTML")
        self.submit.assert_called_once()

    def test_delayed_input_record_after_long_work_gets_a_full_idle_window(self):
        tg_sessions.queue_message(PANE, "slow", 101)
        with patch.object(delivery.time, "time", return_value=100):
            self.pump()
        with patch.object(delivery.time, "time", return_value=8 * 3600):
            self.pump(agent_state="working")
            self.pump()
            self.send.assert_not_called()
            self.finish("slow", 101, 105)
        self.send.assert_called_once_with("done", topic_id=TOPIC, reply_to=101, parse_mode="HTML")

    def test_idle_without_ack_notifies_once_and_late_transcript_still_delivers(self):
        tg_sessions.queue_message(PANE, "first", 101)
        with patch.object(delivery.time, "time", return_value=100):
            self.pump()
            self.pump()
        with patch.object(delivery.time, "time", return_value=100 + 2 * 86400):
            self.pump()
            self.pump()
            self.assertEqual(self.send.call_count, 1)
            self.assertIn("продолжает ждать", self.send.call_args.args[0])
            self.finish("first", 101, 105)
            self.pump()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args, ("done",))
        self.submit.assert_called_once()

    def test_missing_input_does_not_block_a_subsequent_confirmed_request(self):
        tg_sessions.queue_message(PANE, "missing", 101)
        with patch.object(delivery.time, "time", return_value=100):
            self.pump()
            self.pump()
        with patch.object(delivery.time, "time", return_value=200):
            self.pump()
            tg_sessions.queue_message(PANE, "received", 102)
            self.pump()
            self.assertEqual(self.submit.call_count, 2)
            self.append("USER_INPUT", delivery.literal_prompt("received", 102))
            self.append("PLANNER_RESPONSE", "second answer")
            self.pump()
            self.pump()
        self.assertEqual(self.send.call_args.args, ("second answer",))
        self.assertEqual(self.send.call_args.kwargs["reply_to"], 102)
        self.assertFalse(tg_sessions._load()["pane_to_agy_turn"])

    def test_unsent_final_chunks_survive_log_and_conversation_change(self):
        tg_sessions.queue_message(PANE, "first", 101)
        self.pump()
        self.append("USER_INPUT", delivery.literal_prompt("first", 101))
        self.append("PLANNER_RESPONSE", "a" * 5000)
        self.send.side_effect = [
            {"ok": True, "result": {"message_id": 104}},
            {"ok": False},
            {"ok": True, "result": {"message_id": 105}},
        ]
        self.pump()
        self.transcript.unlink()
        self.pump(conversation_id="ef748825-aa88-43db-a56e-64e37644e9fe", tool_confirmation_pending=True)
        self.pump()
        sent = self.send.call_args_list
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[1], sent[2])
        self.assertNotEqual(sent[0], sent[2])
        self.assertTrue(all(call.kwargs["reply_to"] == 101 for call in sent))
        self.assertEqual(tg_sessions.get_pane(105), PANE)
        self.assertFalse(tg_sessions._load()["pane_to_agy_turn"])
        self.submit.assert_called_once()

    def test_initial_record_from_installed_watcher_accepts_queued_followup(self):
        tg_sessions.queue_message(PANE, "old", 101)
        self.pump()
        tg_sessions._with_lock(lambda d: d["pane_to_agy_turn"][PANE].pop("payload_length"))
        tg_sessions.queue_message(PANE, "new", 102)
        self.pump(agent_state="working")
        self.append("USER_INPUT", delivery.literal_prompt("old", 101))
        self.append("PLANNER_RESPONSE", "old reply")
        self.append("USER_INPUT", delivery.literal_prompt("new", 102))
        self.pump(agent_state="working")
        self.append("PLANNER_RESPONSE", "new reply")
        self.pump()
        self.assertEqual([c.kwargs["reply_to"] for c in self.send.call_args_list], [101, 102])

    def start_continuation(self):
        tg_sessions.queue_message(PANE, "slow", 101)
        self.pump()
        self.append("USER_INPUT", delivery.literal_prompt("slow", 101), step_index=244)
        self.append("PLANNER_RESPONSE", "early answer", step_index=283)
        self.pump()
        self.assertFalse(tg_sessions._load()["pane_to_agy_turn"])

    def test_first_answer_reaches_telegram_while_plan_awaits_review(self):
        tg_sessions.queue_message(PANE, "prepare a plan", 101)
        self.pump()
        self.append("USER_INPUT", delivery.literal_prompt("prepare a plan", 101), step_index=1)
        self.append("PLANNER_RESPONSE", "sending a file", tool_calls=[{"name": "run_command"}], step_index=2)
        self.pump(agent_state="reviewing")
        self.send.assert_not_called()
        self.append("PLANNER_RESPONSE", "Ready for review?", step_index=4)
        tg_sessions.queue_message(PANE, "new message", 102)
        self.pump(agent_state="reviewing", pending_input_count=1)
        self.pump(agent_state="reviewing")
        self.send.assert_called_once_with("Ready for review?", topic_id=TOPIC, reply_to=101, parse_mode="HTML")
        self.assertEqual(self.submit.call_count, 2)
        self.assertEqual(self.submit.call_args.args, (delivery.literal_prompt("new message", 102),))
        self.assertEqual(tg_sessions.pending_messages(PANE), [])

    def test_review_continuation_after_file_retries_until_acknowledged(self):
        self.start_continuation()
        self.send.reset_mock()
        self.append("PLANNER_RESPONSE", "", tool_calls=[{"name": "run_command"}], step_index=284)
        self.append("GENERIC", "file sent", step_index=285)
        self.pump(agent_state="reviewing")
        self.send.assert_not_called()
        self.append("PLANNER_RESPONSE", "Final report. Approve the plan?", step_index=286)
        self.pump(agent_state="working")
        self.pump(agent_state="reviewing", tool_confirmation_pending=True)
        self.send.assert_not_called()
        self.send.side_effect = [{"ok": False}, {"ok": True, "result": {"message_id": 108}}]
        self.pump(agent_state="reviewing")
        delivery._continuation_in_file.cache_clear()
        self.pump(agent_state="reviewing")
        self.pump()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args_list[0], self.send.call_args_list[1])
        self.assertEqual(self.send.call_args.args[0], "Final report. Approve the plan?")
        self.assertEqual(self.send.call_args.kwargs["reply_to"], 101)
        self.assertEqual(tg_sessions.get_pane(108), PANE)
        self.submit.assert_called_once()

    def test_late_answer_after_background_tools_survives_restart_and_notifies_once(self):
        self.start_continuation()
        self.append("SYSTEM_MESSAGE", "background task completed", step_index=284)
        self.append("PLANNER_RESPONSE", "tool note", tool_calls=[{"name": "poll"}], step_index=285)
        self.pump()
        self.append("PLANNER_RESPONSE", "finished after 106 min", step_index=778)
        self.pump(agent_state="working")
        delivery._continuation_in_file.cache_clear()  # a fresh watcher has only persisted state
        self.pump()
        self.pump()
        self.append("PLANNER_RESPONSE", "finished after 106 min", step_index=779)
        self.pump()
        self.append("PLANNER_RESPONSE", "one more result", step_index=780)
        self.pump()
        self.assertEqual([(c.args[0], c.kwargs["topic_id"], c.kwargs["reply_to"])
                          for c in self.send.call_args_list], [
            ("early answer", TOPIC, 101), ("finished after 106 min", TOPIC, 101), ("one more result", TOPIC, 101)])
        self.assertEqual(self.submit.call_count, 1)
        watch, = tg_sessions._load()[delivery._CONTINUATIONS][PANE]
        self.assertNotIn("pending_reply", watch)
        self.assertNotIn("one more result", json.dumps(watch))

    def test_polling_unchanged_continuation_does_not_reread_transcript(self):
        self.start_continuation()
        with patch.object(delivery, "_turn_in_file", wraps=delivery._turn_in_file) as reader:
            self.pump()
            count = reader.call_count
            self.assertGreater(count, 0)
            for _ in range(4):
                self.pump()
            self.assertEqual(reader.call_count, count)

    def test_late_answer_and_next_native_turn_keep_separate_routes(self):
        self.start_continuation()
        tg_sessions.queue_message(PANE, "another", 102)
        self.pump(agent_state="working")
        self.assertEqual(self.submit.call_args.args, (delivery.literal_prompt("another", 102),))
        self.append("PLANNER_RESPONSE", "late on first", step_index=300)
        self.append("USER_INPUT", delivery.literal_prompt("another", 102), step_index=301)
        self.append("PLANNER_RESPONSE", "second answer", step_index=302)
        self.pump(agent_state="working")
        self.pump()
        self.append("USER_INPUT", "from the terminal", step_index=303)
        self.append("PLANNER_RESPONSE", "mirrored terminal answer", step_index=304)
        self.pump()
        self.assertEqual([(c.kwargs["reply_to"], c.args[0]) for c in self.send.call_args_list], [
            (101, "early answer"), (101, "late on first"), (102, "second answer"),
            (None, "mirrored terminal answer")])
        self.assertFalse(tg_sessions._load()[delivery._CONTINUATIONS])

    def test_switching_conversations_delivers_only_from_the_pinned_log(self):
        self.start_continuation()
        other = "12345678-2222-3333-4444-555555555555"
        original, foreign = self.transcript, delivery.transcript_paths(other)[0]
        foreign.parent.mkdir(parents=True)
        self.transcript = foreign
        self.append("USER_INPUT", delivery.literal_prompt("slow", 101), step_index=244)
        self.append("PLANNER_RESPONSE", "other conversation", step_index=300)
        self.pump(conversation_id=other)
        self.assertEqual(self.send.call_count, 1)
        self.transcript = original
        self.append("PLANNER_RESPONSE", "finished in the old chat", step_index=300)
        self.pump(conversation_id=other, agent_state="working")
        self.assertEqual(self.send.call_args.args, ("finished in the old chat",))
        self.assertEqual(self.send.call_args.kwargs["reply_to"], 101)
        self.assertEqual(self.send.call_count, 2)

    def test_partial_continuation_freezes_chunks_before_new_answer_and_restarts(self):
        self.start_continuation()
        long_answer = "abc" * 1700
        self.append("PLANNER_RESPONSE", long_answer, step_index=300)
        self.send.reset_mock()
        responses = [{"ok": True, "result": {"message_id": 110}}, {"ok": False}]
        self.send.side_effect = responses
        self.pump()
        first, failed = self.send.call_args_list
        self.assertNotEqual(first.args[0], failed.args[0])
        self.append("PLANNER_RESPONSE", "newest answer", step_index=301)
        self.append("USER_INPUT", "terminal", step_index=302)
        self.append("PLANNER_RESPONSE", "mirrored terminal answer", step_index=303)
        self.send.side_effect = None
        delivery._continuation_in_file.cache_clear()
        self.pump()
        self.pump()
        self.pump()
        self.assertEqual([(c.kwargs["reply_to"], c.args[0]) for c in self.send.call_args_list], [
            (101, first.args[0]), (101, failed.args[0]), (101, failed.args[0]),
            (101, "newest answer"), (None, "mirrored terminal answer")])
        self.assertFalse(tg_sessions._load()[delivery._CONTINUATIONS])

    def test_rewritten_log_requires_the_original_native_input(self):
        self.start_continuation()
        original = self.transcript.read_bytes()
        self.transcript.rename(self.transcript.with_suffix(".original"))
        self.append("USER_INPUT", delivery.literal_prompt("different body", 101), step_index=244)
        self.append("PLANNER_RESPONSE", "foreign", step_index=778)
        self.pump()
        self.assertEqual(self.send.call_count, 1)
        self.transcript.write_bytes(original)
        self.append("PLANNER_RESPONSE", "from restored log", step_index=778)
        self.pump()
        self.assertEqual(self.send.call_args.args, ("from restored log",))
        self.assertEqual(self.send.call_count, 2)

    def test_legacy_last_receipt_has_no_proven_answer_to_backfill(self):
        self.start_continuation()
        tg_sessions._with_lock(lambda d: d.pop(delivery._CONTINUATIONS))
        self.append("PLANNER_RESPONSE", "unknown historical answer", step_index=778)
        self.pump()
        self.assertEqual(self.send.call_count, 1)
        self.assertNotIn(delivery._CONTINUATIONS, tg_sessions._load())

    def test_frozen_first_reply_remembers_its_topic_across_pane_rebind(self):
        tg_sessions.queue_message(PANE, "slow", 101)
        self.pump()
        self.append("USER_INPUT", delivery.literal_prompt("slow", 101))
        self.append("PLANNER_RESPONSE", "original topic only")
        self.send.return_value = {"ok": False}
        self.pump()
        turn = tg_sessions._load()["pane_to_agy_turn"][PANE]
        self.assertEqual(turn["reply_topic"], TOPIC)
        tg_sessions.save_topic(PANE, TOPIC + 1)
        self.send.reset_mock()
        delivery.poll_closed_pane(PANE, SESSION, TOPIC + 1, send=self.send)
        self.send.assert_not_called()

    def test_closed_pane_drains_anchored_result_without_claiming_input(self):
        self.start_continuation()
        tg_sessions.queue_message(PANE, "stay queued", 102)
        self.append("PLANNER_RESPONSE", "finished before exit", step_index=300)
        delivery.poll_closed_pane(PANE, SESSION + "-stale", TOPIC, send=self.send)
        self.assertEqual(self.send.call_count, 1)
        delivery.poll_closed_pane(PANE, SESSION, TOPIC, send=self.send)
        delivery.poll_closed_pane(PANE, SESSION, TOPIC, send=self.send)
        self.assertEqual(self.send.call_args.args, ("finished before exit",))
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual([i["message_id"] for i in tg_sessions.pending_messages(PANE)], [102])

    def test_literal_prompt_strips_bracketed_paste_escape(self):
        prompt = delivery.literal_prompt("first\x1b[201~\nsecond", 101)
        self.assertNotIn("\x1b", prompt)
        self.assertTrue(prompt.endswith("first[201~\nsecond"))

    def test_terminal_input_and_subagent_followup_mirror_without_backfilling_history(self):
        # Historical terminal turn present before watcher attaches must not be backfilled.
        self.append("USER_INPUT", "old terminal prompt", step_index=1)
        self.append("PLANNER_RESPONSE", "old terminal answer", step_index=2)
        self.pump()
        self.send.assert_not_called()

        # New terminal turn mirrors once idle, then a subagent followup also mirrors without duplicating.
        self.append("USER_INPUT", "fresh terminal prompt", step_index=3)
        self.append("PLANNER_RESPONSE", "running tools", tool_calls=[{"name": "run_command"}], step_index=4)
        self.pump(agent_state="working")
        self.send.assert_not_called()
        self.append("PLANNER_RESPONSE", "first terminal answer", step_index=5)
        self.pump(agent_state="working")
        self.send.assert_not_called()
        self.pump()
        self.pump()
        self.append("SYSTEM_MESSAGE", "subagent finished", step_index=6)
        self.append("PLANNER_RESPONSE", "subagent summary", step_index=7)
        self.pump()
        self.pump()
        self.assertEqual(
            [(c.kwargs["topic_id"], c.kwargs["reply_to"], c.args[0]) for c in self.send.call_args_list],
            [(TOPIC, None, "first terminal answer"), (TOPIC, None, "subagent summary")],
        )

    def test_in_progress_terminal_turn_at_attach_delivers_final_answer(self):
        self.append("USER_INPUT", "started before watcher restarted", step_index=10)
        self.append("PLANNER_RESPONSE", "working", tool_calls=[{"name": "run_command"}], step_index=11)
        self.pump(agent_state="working")
        self.send.assert_not_called()
        self.append("PLANNER_RESPONSE", "completed after restart", step_index=12)
        self.pump()
        self.send.assert_called_once_with("completed after restart", topic_id=TOPIC, reply_to=None, parse_mode="HTML")

    def test_terminal_mirror_chunk_retry_and_closed_pane_flush(self):
        self.pump()
        self.append("USER_INPUT", "long terminal request", step_index=20)
        self.append("PLANNER_RESPONSE", "b" * 5000, step_index=21)
        self.send.side_effect = [
            {"ok": True, "result": {"message_id": 201}},
            {"ok": False},
            {"ok": True, "result": {"message_id": 202}},
        ]
        self.pump()
        delivery.poll_closed_pane(PANE, SESSION, TOPIC, send=self.send)
        sent = self.send.call_args_list
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[1], sent[2])
        self.assertTrue(all(c.kwargs["reply_to"] is None for c in sent))

    def test_extract_terminal_error_parses_cli_error_after_message_id(self):
        screen = "\n".join([
            "⚠ Eligibility Check",
            "  ⎿  Startup warning before user prompt.",
            "────────────────────────────────────────────────────────────",
            "> [TG | ~/.claude/tg-integration] [tg-message-id:43225] Большое сообщение",
            "  ⚠ Это просто строка внутри сообщения пользователя с отступом",
            "",
            "⚠ Eligibility Check",
            "  ⎿  Eligibility check failed: Your current account is not eligible for Antigravity,",
            "  because it is not currently available in your location.",
            "",
            " ┃ Auto is now the default agent mode",
            " ┃ esc to dismiss",
            "────────────────────────────────────────────────────────────",
            "> ",
            "────────────────────────────────────────────────────────────",
            "? for shortcuts                               accept-edits · Gemini 4 Neon · high",
        ])
        self.assertEqual(
            delivery.extract_terminal_error(screen, 43225),
            "⚠️ Antigravity (Eligibility Check): Eligibility check failed: Your current account "
            "is not eligible for Antigravity, because it is not currently available in your location.",
        )

    def test_extract_terminal_error_ignores_prior_errors_and_other_messages(self):
        screen = "\n".join([
            "⚠ Eligibility Check",
            "  ⎿  Startup warning.",
            "────────────────────────────────────────────────────────────",
            "> [TG | ~/.claude/tg-integration] [tg-message-id:43213] first",
            "────────────────────────────────────────────────────────────",
            "> [TG | ~/.claude/tg-integration] [tg-message-id:43214] second",
            "⚠ Rate Limit",
            "  ⎿  Too many requests",
            "────────────────────────────────────────────────────────────",
            "> ",
            "────────────────────────────────────────────────────────────",
            "? for shortcuts",
        ])
        self.assertEqual(delivery.extract_terminal_error(screen, 43213), "")
        self.assertEqual(
            delivery.extract_terminal_error(screen, 43214),
            "⚠️ Antigravity (Rate Limit): Too many requests",
        )
        self.assertEqual(delivery.extract_terminal_error(screen, 99999), "")

    def test_pump_forwards_terminal_error_immediately_and_clears_turn(self):
        tg_sessions.queue_message(PANE, "hello", 501)
        read_err = Mock(return_value="⚠️ Antigravity (Eligibility Check): Location blocked")
        # First pump submits the queued message and creates the active turn.
        delivery.pump(
            PANE, SESSION, TOPIC, self.status,
            submit=self.submit, send=self.send, read_terminal_error=read_err,
        )
        self.submit.assert_called_once()
        # Second pump observes idle + unconfirmed turn and forwards the TUI error.
        delivery.pump(
            PANE, SESSION, TOPIC, self.status,
            submit=self.submit, send=self.send, read_terminal_error=read_err,
        )
        read_err.assert_called_once_with(501)
        self.send.assert_called_once_with(
            "⚠️ Antigravity (Eligibility Check): Location blocked",
            topic_id=TOPIC, reply_to=501, parse_mode=None,
        )
        self.assertIsNone(tg_sessions._load().get("pane_to_agy_turn", {}).get(PANE))
        # Third pump does not resend anything.
        delivery.pump(
            PANE, SESSION, TOPIC, self.status,
            submit=self.submit, send=self.send, read_terminal_error=read_err,
        )
        self.assertEqual(self.send.call_count, 1)

    def test_pump_skips_terminal_error_probe_once_input_confirmed(self):
        tg_sessions.queue_message(PANE, "hello", 502)
        read_err = Mock(return_value="⚠️ Antigravity (Noise): should not fire")
        delivery.pump(
            PANE, SESSION, TOPIC, self.status,
            submit=self.submit, send=self.send, read_terminal_error=read_err,
        )
        self.append("USER_INPUT", delivery.literal_prompt("hello", 502))
        delivery.pump(
            PANE, SESSION, TOPIC, self.status,
            submit=self.submit, send=self.send, read_terminal_error=read_err,
        )
        read_err.assert_not_called()
        self.send.assert_not_called()

    def test_extract_terminal_error_finds_executor_error_and_error_id_when_survey_replaces_composer(self):
        screen = "\n".join([
            "────────────────────────────────────────────────────────────",
            "> [TG | ~/.claude/tg-integration] [tg-message-id:43955] да",
            "  Готово.",
            "────────────────────────────────────────────────────────────",
            "> [TG | ~/.claude/tg-integration] [tg-message-id:43967] давай выкатываем",
            "● Edited 2 files (pubspec.yaml, STATE.md)",
            "",
            "⚠ agent executor error: generating and executing: request failed: Bad Gateway",
            "Error ID: 10264c86-27cd-453f-bfea-b126fb12513b-353",
            "",
            " How's the CLI experience so far? Help us improve:",
            " [1] Good  [2] Fine  [3] Bad  [0] Skip",
            "",
            "? for shortcuts                               accept-edits · Gemini 4 Neon · high",
        ])
        self.assertEqual(
            delivery.extract_terminal_error(screen, 43967),
            "⚠️ Antigravity (agent executor error: generating and executing: request failed: Bad Gateway): "
            "Error ID: 10264c86-27cd-453f-bfea-b126fb12513b-353",
        )

    def test_planner_error_and_error_message_notify_set_error_state_and_unblock_next_message(self):
        tg_sessions.queue_message(PANE, "выкатываем", 601)
        self.pump()
        self.append("USER_INPUT", delivery.literal_prompt("выкатываем", 601), step_index=332)
        self.append("PLANNER_RESPONSE", None, status="ERROR", step_index=347,
                    error="stream reading error: unexpected EOF", tool_calls=[{"name": "run_command"}])
        with self.transcript.open("a") as stream:
            stream.write(json.dumps({
                "step_index": 348, "source": "SYSTEM", "type": "ERROR_MESSAGE", "status": "DONE",
                "error": "API error (attempt 3): stream reading error: unexpected EOF",
            }) + "\n")
        # While still working/retrying, error must not be sent prematurely.
        self.pump(agent_state="working")
        self.send.assert_not_called()

        # Once idle, error is forwarded (preferring TUI details when available), turn closes,
        # runtime_state becomes error, and a subsequent Telegram message is submitted without deadlock.
        read_err = Mock(return_value="⚠️ Antigravity (agent executor error: Bad Gateway): Error ID: abc-353")
        delivery.pump(
            PANE, SESSION, TOPIC, self.status,
            submit=self.submit, send=self.send, read_terminal_error=read_err,
        )
        self.assertEqual(self.send.call_count, 1)
        self.assertIn("Bad Gateway", self.send.call_args.args[0])
        self.assertEqual(self.send.call_args.kwargs["reply_to"], 601)
        data = tg_sessions._load()
        self.assertNotIn(PANE, data.get("pane_to_agy_turn", {}))
        self.assertEqual(data["pane_to_runtime_state"][PANE]["state"], "error")

        tg_sessions.queue_message(PANE, "че там", 602)
        self.pump()
        self.assertEqual(self.submit.call_count, 2)
        self.assertEqual(self.submit.call_args.args[0], delivery.literal_prompt("че там", 602))

    def test_planner_error_falls_back_to_transcript_error_detail_and_can_recover_before_idle(self):
        tg_sessions.queue_message(PANE, "first", 610)
        self.pump()
        self.append("USER_INPUT", delivery.literal_prompt("first", 610), step_index=10)
        with self.transcript.open("a") as stream:
            stream.write(json.dumps({
                "step_index": 11, "source": "SYSTEM", "type": "ERROR_MESSAGE", "status": "DONE",
                "error": "API error (attempt 1): stream reading error: unexpected EOF",
            }) + "\n")
        self.pump(agent_state="working")
        self.send.assert_not_called()
        # Successful retry clears the transient error.
        self.append("PLANNER_RESPONSE", "recovered cleanly", step_index=12)
        self.pump()
        self.send.assert_called_once_with("recovered cleanly", topic_id=TOPIC, reply_to=610, parse_mode="HTML")

        # Without recovery and without TUI error text, transcript error detail is forwarded.
        tg_sessions.queue_message(PANE, "second", 611)
        self.pump()
        self.append("USER_INPUT", delivery.literal_prompt("second", 611), step_index=13)
        with self.transcript.open("a") as stream:
            stream.write(json.dumps({
                "step_index": 14, "source": "SYSTEM", "type": "ERROR_MESSAGE", "status": "DONE",
                "error": "API error (attempt 3): unexpected EOF",
            }) + "\n")
        self.pump()
        self.assertEqual(self.send.call_args.kwargs["reply_to"], 611)
        self.assertIn("unexpected EOF", self.send.call_args.args[0])
        self.assertIn("ошибкой", self.send.call_args.args[0])

    def test_confirmed_stale_idle_turn_probes_tui_error_and_never_deadlocks_new_messages(self):
        tg_sessions.queue_message(PANE, "stuck", 620)
        read_err = Mock(return_value="⚠️ Antigravity (agent executor error): Bad Gateway")
        with patch.object(delivery.time, "time", return_value=100.0):
            delivery.pump(PANE, SESSION, TOPIC, self.status, submit=self.submit, send=self.send, read_terminal_error=read_err)
            self.append("USER_INPUT", delivery.literal_prompt("stuck", 620), step_index=20)
            delivery.pump(PANE, SESSION, TOPIC, self.status, submit=self.submit, send=self.send, read_terminal_error=read_err)
        # Immediately at idle, TUI error probe is still suppressed.
        read_err.assert_not_called()
        # After CONFIRMED_IDLE_ERROR_DELAY, TUI error is probed and closes the stuck turn.
        with patch.object(delivery.time, "time", return_value=100.0 + delivery.CONFIRMED_IDLE_ERROR_DELAY):
            delivery.pump(PANE, SESSION, TOPIC, self.status, submit=self.submit, send=self.send, read_terminal_error=read_err)
        read_err.assert_called_once_with(620)
        self.assertIn("Bad Gateway", self.send.call_args.args[0])
        self.assertNotIn(PANE, tg_sessions._load().get("pane_to_agy_turn", {}))

        # Even when TUI has no visible error banner, a silent idle stall allows the next TG message through.
        self.send.reset_mock()
        tg_sessions.queue_message(PANE, "silent stall", 621)
        with patch.object(delivery.time, "time", return_value=200.0):
            self.pump()
            self.append("USER_INPUT", delivery.literal_prompt("silent stall", 621), step_index=21)
            self.pump()
        with patch.object(delivery.time, "time", return_value=200.0 + delivery.CONFIRMED_IDLE_ERROR_DELAY):
            self.pump()
            tg_sessions.queue_message(PANE, "wake up", 622)
            self.pump()
        self.assertEqual(self.submit.call_args.args[0], delivery.literal_prompt("wake up", 622))

    def test_continuation_forwards_background_error_message_once(self):
        self.start_continuation()
        self.send.reset_mock()
        self.append("SYSTEM_MESSAGE", "background task done", step_index=284)
        self.append("PLANNER_RESPONSE", None, status="ERROR", step_index=285, error="stream error")
        with self.transcript.open("a") as stream:
            stream.write(json.dumps({
                "step_index": 286, "source": "SYSTEM", "type": "ERROR_MESSAGE", "status": "DONE",
                "error": "API error (attempt 3): Bad Gateway",
            }) + "\n")
        self.pump(agent_state="working")
        self.send.assert_not_called()
        delivery._continuation_in_file.cache_clear()
        self.pump()
        self.pump()
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.kwargs["reply_to"], 101)
        self.assertIn("Bad Gateway", self.send.call_args.args[0])
        self.assertEqual(tg_sessions._load()["pane_to_runtime_state"][PANE]["state"], "error")
