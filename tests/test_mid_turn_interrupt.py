import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import agent_runtime as runtime
import tg_agy_delivery
import tg_reply_watcher as watcher
import tg_sessions


class TerminalWorkingDetectionTests(unittest.TestCase):
    def test_claude_working_vs_idle_and_permission_dialog(self):
        self.assertTrue(runtime.terminal_working(
            "✻ Thinking…\n  esc to interrupt",
            runtime.AgentKind.CLAUDE,
        ))
        self.assertFalse(runtime.terminal_working(
            "❯ \n  Opus 5 · /tmp",
            runtime.AgentKind.CLAUDE,
        ))
        self.assertFalse(runtime.terminal_working(
            "Do you want to run this bash command?\n❯ 1. Yes\n  2. No\nEnter to confirm · Esc to cancel",
            runtime.AgentKind.CLAUDE,
        ))

    def test_codex_working_vs_idle_and_pickers(self):
        self.assertTrue(runtime.terminal_working(
            "• Working (2m 10s • esc to interrupt)\n› Ask Codex to do anything\n  GPT-6-Sol medium · /tmp",
            runtime.AgentKind.CODEX,
        ))
        self.assertFalse(runtime.terminal_working(
            "› Ask Codex to do anything\n  GPT-6-Sol medium · /tmp",
            runtime.AgentKind.CODEX,
        ))
        self.assertFalse(runtime.terminal_working(
            "Update available!\n› 1. Update now\n  2. Skip",
            runtime.AgentKind.CODEX,
        ))
        self.assertFalse(runtime.terminal_working(
            "Approaching rate limits\nSwitch to gpt-5-mini for lower credit usage?\n"
            "› 1. gpt-5-mini\n  2. Keep current model\n  3. Keep current model (never show again)\n"
            "enter select · esc back",
            runtime.AgentKind.CODEX,
        ))


class MidTurnInterruptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sessions_patch = patch.object(
            watcher.tg_sessions, "SESSIONS_FILE",
            os.path.join(self.tmp.name, "sessions.json"),
        )
        self.sessions_patch.start()
        self.addCleanup(self.sessions_patch.stop)
        watcher._pending_interrupts.clear()
        self.addCleanup(watcher._pending_interrupts.clear)

    def _msg(self, topic_id: int, msg_id: int, text: str) -> dict:
        return {
            "chat": {"id": watcher.CHAT_ID},
            "from": {"id": watcher.USER_ID},
            "message_thread_id": topic_id,
            "message_id": msg_id,
            "text": text,
        }

    def test_claude_single_escape_debounce_coalesce_and_followup(self):
        pane = "%11"
        topic = 101
        tg_sessions.save_topic(pane, topic)
        tg_sessions.save_agent(pane, "claude")

        screen = {"value": "✻ Working on backend…\n  esc to interrupt"}
        clock = {"now": 100.0}

        with patch.object(watcher, "pane_exists", return_value=True), \
             patch.object(watcher, "_topic_pane_is_live", return_value=True), \
             patch.object(watcher, "is_permission_prompt", return_value=False), \
             patch.object(watcher, "_capture_pane", side_effect=lambda _p: screen["value"]), \
             patch.object(watcher.time, "monotonic", side_effect=lambda: clock["now"]), \
             patch.object(watcher, "tmux_send_keys", return_value=True) as send_keys, \
             patch.object(watcher, "tmux_send", return_value=True) as send_claude, \
             patch.object(watcher, "tg_react") as react, \
             patch.object(watcher, "tg_send", return_value={"ok": True}) as send_tg, \
             patch.object(watcher, "mark_pane_waiting"):
            watcher._deliver_incoming_message(self._msg(topic, 10, "только не делай фронт"), "только не делай фронт", None, None, None, None)
            send_keys.assert_called_once_with(pane, "Escape")
            send_claude.assert_not_called()
            react.assert_called_once_with(10)

            # Через 1с приходит второе сообщение — Escape повторно не шлётся, debounce продлевается.
            clock["now"] = 101.0
            watcher._deliver_incoming_message(self._msg(topic, 11, "и поправь тесты"), "и поправь тесты", None, None, None, None)
            send_keys.assert_called_once_with(pane, "Escape")
            send_claude.assert_not_called()

            # Claude вернулся в idle в 101.8с, но с последнего сообщения прошло < 2.0с — ждём.
            screen["value"] = "❯ \n  Opus 5 · /tmp"
            clock["now"] = 101.8
            self.assertTrue(watcher.pump_pending_interrupts())
            send_claude.assert_not_called()

            # В 103.1с debounce прошёл — отправляется единое склеенное Дополнение.
            clock["now"] = 103.1
            self.assertFalse(watcher.pump_pending_interrupts())
            send_claude.assert_called_once_with(
                pane,
                f"{watcher.PROMPT_MARKER} Дополнение: только не делай фронт\nи поправь тесты",
            )
            send_tg.assert_called_once()
            self.assertIn("Прервал и передал дополнение", send_tg.call_args.args[0])
            self.assertTrue(send_tg.call_args.kwargs.get("silent"))

    def test_stop_word_stops_without_sending_prompt(self):
        pane = "%12"
        topic = 102
        tg_sessions.save_topic(pane, topic)
        tg_sessions.save_agent(pane, "claude")
        tg_sessions.queue_message(pane, "old queued", 5)

        screen = {"value": "✻ Running…\n  esc to interrupt"}
        clock = {"now": 50.0}

        with patch.object(watcher, "pane_exists", return_value=True), \
             patch.object(watcher, "_topic_pane_is_live", return_value=True), \
             patch.object(watcher, "is_permission_prompt", return_value=False), \
             patch.object(watcher, "_capture_pane", side_effect=lambda _p: screen["value"]), \
             patch.object(watcher.time, "monotonic", side_effect=lambda: clock["now"]), \
             patch.object(watcher, "tmux_send_keys", return_value=True) as send_keys, \
             patch.object(watcher, "tmux_send", return_value=True) as send_claude, \
             patch.object(watcher, "tg_react"), \
             patch.object(watcher, "tg_send", return_value={"ok": True}) as send_tg:
            watcher._deliver_incoming_message(self._msg(topic, 20, "Стоп!"), "Стоп!", None, None, None, None)
            send_keys.assert_called_once_with(pane, "Escape")
            self.assertEqual(tg_sessions.pending_messages(pane), [])

            screen["value"] = "❯ \n  Opus 5 · /tmp"
            clock["now"] = 51.3
            self.assertFalse(watcher.pump_pending_interrupts())
            send_claude.assert_not_called()
            send_tg.assert_called_once_with("⏹ Остановил агента.", topic_id=topic, reply_to=20)
            self.assertEqual(tg_sessions.get_runtime_state(pane).get("state"), "idle")

    def test_stop_then_clarification_sends_only_clarification(self):
        pane = "%13"
        topic = 103
        tg_sessions.save_topic(pane, topic)
        tg_sessions.save_agent(pane, "claude")

        screen = {"value": "✻ Running…\n  esc to interrupt"}
        clock = {"now": 10.0}

        with patch.object(watcher, "pane_exists", return_value=True), \
             patch.object(watcher, "_topic_pane_is_live", return_value=True), \
             patch.object(watcher, "is_permission_prompt", return_value=False), \
             patch.object(watcher, "_capture_pane", side_effect=lambda _p: screen["value"]), \
             patch.object(watcher.time, "monotonic", side_effect=lambda: clock["now"]), \
             patch.object(watcher, "tmux_send_keys", return_value=True) as send_keys, \
             patch.object(watcher, "tmux_send", return_value=True) as send_claude, \
             patch.object(watcher, "tg_react"), \
             patch.object(watcher, "tg_send", return_value={"ok": True}), \
             patch.object(watcher, "mark_pane_waiting"):
            watcher._deliver_incoming_message(self._msg(topic, 30, "стоп"), "стоп", None, None, None, None)
            clock["now"] = 10.5
            watcher._deliver_incoming_message(self._msg(topic, 31, "делай только API"), "делай только API", None, None, None, None)
            send_keys.assert_called_once_with(pane, "Escape")

            screen["value"] = "❯ \n  Opus 5 · /tmp"
            clock["now"] = 12.6
            watcher.pump_pending_interrupts()
            send_claude.assert_called_once_with(
                pane,
                f"{watcher.PROMPT_MARKER} Дополнение: делай только API",
            )

    def test_clarification_then_stop_cancels_followup(self):
        pane = "%14"
        topic = 104
        tg_sessions.save_topic(pane, topic)
        tg_sessions.save_agent(pane, "claude")

        screen = {"value": "✻ Running…\n  esc to interrupt"}
        clock = {"now": 10.0}

        with patch.object(watcher, "pane_exists", return_value=True), \
             patch.object(watcher, "_topic_pane_is_live", return_value=True), \
             patch.object(watcher, "is_permission_prompt", return_value=False), \
             patch.object(watcher, "_capture_pane", side_effect=lambda _p: screen["value"]), \
             patch.object(watcher.time, "monotonic", side_effect=lambda: clock["now"]), \
             patch.object(watcher, "tmux_send_keys", return_value=True), \
             patch.object(watcher, "tmux_send", return_value=True) as send_claude, \
             patch.object(watcher, "tg_react"), \
             patch.object(watcher, "tg_send", return_value={"ok": True}) as send_tg:
            watcher._deliver_incoming_message(self._msg(topic, 40, "добавь кнопку"), "добавь кнопку", None, None, None, None)
            clock["now"] = 10.6
            watcher._deliver_incoming_message(self._msg(topic, 41, "отмена"), "отмена", None, None, None, None)

            screen["value"] = "❯ \n  Opus 5 · /tmp"
            clock["now"] = 12.0
            watcher.pump_pending_interrupts()
            send_claude.assert_not_called()
            send_tg.assert_called_once_with("⏹ Остановил агента.", topic_id=topic, reply_to=41)

    def test_idle_session_does_not_interrupt_even_for_otmena(self):
        pane = "%15"
        topic = 105
        tg_sessions.save_topic(pane, topic)
        tg_sessions.save_agent(pane, "claude")

        with patch.object(watcher, "pane_exists", return_value=True), \
             patch.object(watcher, "_topic_pane_is_live", return_value=True), \
             patch.object(watcher, "is_permission_prompt", return_value=False), \
             patch.object(watcher, "_capture_pane", return_value="❯ \n  Opus 5 · /tmp"), \
             patch.object(watcher, "tmux_send_keys", return_value=True) as send_keys, \
             patch.object(watcher, "tmux_send", return_value=True) as send_claude, \
             patch.object(watcher, "tg_react"), \
             patch.object(watcher, "mark_pane_waiting"):
            watcher._deliver_incoming_message(self._msg(topic, 50, "отмена"), "отмена", None, None, None, None)
            send_keys.assert_not_called()
            send_claude.assert_called_once_with(pane, f"{watcher.PROMPT_MARKER} отмена")

    def test_codex_working_interrupts_and_delivers_prefixed_followup(self):
        pane = "%16"
        topic = 106
        tg_sessions.save_topic(pane, topic)
        tg_sessions.save_agent(pane, "codex")

        screen = {"value": "• Working (42s • esc to interrupt)\n› Ask Codex to do anything\n  GPT-6-Sol medium · /tmp"}
        clock = {"now": 200.0}

        with patch.object(watcher, "pane_exists", return_value=True), \
             patch.object(watcher, "_topic_pane_is_live", return_value=True), \
             patch.object(watcher, "_capture_pane", side_effect=lambda _p: screen["value"]), \
             patch.object(watcher.time, "monotonic", side_effect=lambda: clock["now"]), \
             patch.object(watcher, "tmux_send_keys", return_value=True) as send_keys, \
             patch.object(watcher, "tmux_send_codex", return_value=True) as send_codex, \
             patch.object(watcher, "_codex_delivery_context", return_value=None), \
             patch.object(watcher, "tg_react"), \
             patch.object(watcher, "tg_send", return_value={"ok": True}), \
             patch.object(watcher, "mark_pane_waiting"):
            watcher._deliver_incoming_message(self._msg(topic, 60, "не трогай миграции"), "не трогай миграции", None, None, None, None)
            send_keys.assert_called_once_with(pane, "Escape")
            send_codex.assert_not_called()

            screen["value"] = "› Ask Codex to do anything\n  GPT-6-Sol medium · /tmp"
            clock["now"] = 202.2
            watcher.pump_pending_interrupts()
            send_codex.assert_called_once_with(
                pane,
                f"{watcher.PROMPT_MARKER} [tg-message-id:60] Дополнение: не трогай миграции",
            )

    def test_antigravity_interrupt_retires_canceled_turn_silently_and_delivers_followup(self):
        pane = "%17"
        topic = 107
        conv = "11111111-2222-3333-4444-555555555555"
        session = "antigravity-17"
        tg_sessions.save_topic(pane, topic)
        tg_sessions.save_agent(pane, "antigravity")
        tg_sessions.save_startup(pane, {
            "native": True, "ready": True, "session": session,
            "status_session": session, "launcher": "/mock/agy", "project": "/tmp",
        })
        tg_sessions._with_lock(lambda d: d.setdefault("pane_to_agy_turn", {}).__setitem__(pane, {
            "message_id": 70, "input_hash": "abc", "session": session,
            "conversation": conv, "started_at": 1.0, "positions": {}, "chunks_sent": 0,
        }))

        brain_dir = Path(self.tmp.name) / "brain"
        log_path = brain_dir / conv / ".system_generated" / "logs" / "transcript_full.jsonl"
        log_path.parent.mkdir(parents=True)

        probe_state = {"kind": "working"}
        agy_status = {
            "session": session, "conversation_id": conv,
            "agent_state": "working", "tool_confirmation_pending": False,
            "pending_input_count": 0,
        }
        clock = {"now": 300.0}

        with patch.object(tg_agy_delivery, "BRAIN_DIR", brain_dir), \
             patch.object(watcher.agy_models, "agy_pane_is_protected", return_value=True), \
             patch.object(watcher, "pane_exists", return_value=True), \
             patch.object(watcher, "_topic_pane_is_live", return_value=True), \
             patch.object(watcher.tg_agy_status, "native_status", side_effect=lambda _p: dict(agy_status)), \
             patch.object(watcher.tg_agy_status, "sync_from_tui_probe", return_value=False), \
             patch.object(watcher, "_probe_agy_tui", side_effect=lambda _p, _s: dict(probe_state)), \
             patch.object(watcher.time, "monotonic", side_effect=lambda: clock["now"]), \
             patch.object(watcher, "tmux_send_keys", return_value=True) as send_keys, \
             patch.object(watcher, "_poll_native_agy") as poll_agy, \
             patch.object(watcher, "tg_react"), \
             patch.object(watcher, "tg_send", return_value={"ok": True}) as send_tg:
            watcher._deliver_incoming_message(self._msg(topic, 71, "без фронта"), "без фронта", None, None, None, None)
            send_keys.assert_called_once_with(pane, "Escape")
            self.assertTrue(tg_sessions._load()["pane_to_agy_turn"][pane]["interrupted_by_user"])
            poll_agy.assert_not_called()

            # Antigravity записывает CANCELED на старый ход — pump должен закрыть его тихо без ошибки.
            with log_path.open("w", encoding="utf-8") as stream:
                stream.write(json.dumps({
                    "step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT",
                    "status": "DONE", "content": tg_agy_delivery.literal_prompt("initial", 70),
                }) + "\n")
                stream.write(json.dumps({
                    "step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL",
                    "status": "CANCELED", "content": "",
                }) + "\n")
            agy_status["agent_state"] = "idle"
            probe_state["kind"] = "foreground_idle"

            tg_agy_delivery.pump(pane, session, topic, agy_status, submit=Mock(), send=send_tg)
            send_tg.assert_not_called()
            self.assertNotIn(pane, tg_sessions._load().get("pane_to_agy_turn", {}))

            # Через 2.1с debounce дополнение попадает в очередь и сразу сабмитится через _poll_native_agy.
            clock["now"] = 302.1
            watcher.pump_pending_interrupts()
            pending = tg_sessions.pending_messages(pane)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["message_id"], 71)
            self.assertEqual(
                pending[0]["text"],
                f"{watcher.PROMPT_MARKER} [tg-message-id:71] Дополнение: без фронта",
            )
            poll_agy.assert_called_once()

    def test_antigravity_does_not_interrupt_permission_or_foreground_idle(self):
        pane = "%18"
        topic = 108
        session = "antigravity-18"
        tg_sessions.save_topic(pane, topic)
        tg_sessions.save_agent(pane, "antigravity")
        tg_sessions.save_startup(pane, {
            "native": True, "ready": True, "session": session,
            "status_session": session, "launcher": "/mock/agy", "project": "/tmp",
        })
        snap = tg_sessions._load()

        with patch.object(watcher.agy_models, "agy_pane_is_protected", return_value=True), \
             patch.object(watcher.tg_agy_status, "native_status", return_value={
                 "agent_state": "working", "tool_confirmation_pending": True,
             }), \
             patch.object(watcher, "_probe_agy_tui", return_value={"kind": "waiting"}):
            self.assertFalse(watcher._is_agent_busy_for_interrupt(pane, runtime.AgentKind.ANTIGRAVITY, snap))

        with patch.object(watcher.agy_models, "agy_pane_is_protected", return_value=True), \
             patch.object(watcher.tg_agy_status, "native_status", return_value={
                 "agent_state": "working", "tool_confirmation_pending": False,
             }), \
             patch.object(watcher, "_probe_agy_tui", return_value={"kind": "foreground_idle", "subagents": 1}):
            self.assertFalse(watcher._is_agent_busy_for_interrupt(pane, runtime.AgentKind.ANTIGRAVITY, snap))

    def test_timeout_queues_followup_without_dropping(self):
        pane = "%19"
        topic = 109
        tg_sessions.save_topic(pane, topic)
        tg_sessions.save_agent(pane, "claude")

        clock = {"now": 500.0}
        with patch.object(watcher, "pane_exists", return_value=True), \
             patch.object(watcher, "_topic_pane_is_live", return_value=True), \
             patch.object(watcher, "is_permission_prompt", return_value=False), \
             patch.object(watcher, "_capture_pane", return_value="✻ Busy…\n  esc to interrupt"), \
             patch.object(watcher.time, "monotonic", side_effect=lambda: clock["now"]), \
             patch.object(watcher, "tmux_send_keys", return_value=True), \
             patch.object(watcher, "tg_react"), \
             patch.object(watcher, "tg_send", return_value={"ok": True}) as send_tg:
            watcher._deliver_incoming_message(self._msg(topic, 80, "учти правку"), "учти правку", None, None, None, None)
            clock["now"] = 513.0
            self.assertFalse(watcher.pump_pending_interrupts())
            pending = tg_sessions.pending_messages(pane)
            self.assertEqual(len(pending), 1)
            self.assertIn("Дополнение: учти правку", pending[0]["text"])
            self.assertIn("сохранено в очередь", send_tg.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
