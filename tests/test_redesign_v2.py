import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import tg_agy_delivery
import tg_agy_hook
import tg_agy_status
import tg_claude_hook
import tg_http
import tg_ipc
import tg_launchpad
import tg_prefs
import tg_reply_watcher as watcher
import tg_resume
import tg_sessions
import tg_stop_hook
import tg_topic_title


class StatusCircleAndTitleTests(unittest.TestCase):
    def test_working_status_waits_8s_before_turning_yellow_and_completed_decays_to_grey(self):
        # 0..7.9s of working -> stays ⚪ (typing indicator covers short turns without service pills!)
        self.assertEqual(tg_topic_title.effective_status_circle({"state": "working", "since": 100.0}, now=104.0), "⚪")
        # >= 8s of working -> turns 🟡
        self.assertEqual(tg_topic_title.effective_status_circle({"state": "working", "since": 100.0}, now=109.0), "🟡")
        # waiting & error -> immediate 🟠 / 🔴
        self.assertEqual(tg_topic_title.effective_status_circle({"state": "waiting", "since": 100.0}, now=100.1), "🟠")
        self.assertEqual(tg_topic_title.effective_status_circle({"state": "error", "since": 100.0}, now=100.1), "🔴")
        # completed -> 🟢 initially, decays to ⚪ after 45m
        self.assertEqual(tg_topic_title.effective_status_circle({"state": "completed", "since": 100.0}, now=500.0), "🟢")
        self.assertEqual(tg_topic_title.effective_status_circle({"state": "completed", "since": 100.0}, now=3000.0), "⚪")

    def test_project_colors_are_deterministic_and_project_names_are_full(self):
        palette = watcher.TOPIC_COLORS
        c1 = tg_topic_title.project_icon_color("rocket", palette)
        c2 = tg_topic_title.project_icon_color("rocket", palette)
        self.assertEqual(c1, c2)
        title = tg_topic_title.format_topic_name(
            "antigravity", "halal-vpn", "Вынос Rust-ядра", "gemini-4-carbon-high", status="completed",
        )
        self.assertEqual(title, "🟢 G4C · halal-vpn · Вынос Rust-ядра")

    def test_draft_title_extracts_meaningful_words_ignoring_markers(self):
        raw = "[TG | ~/.claude/tg-integration] [tg-message-id:42] [Файл (Фото): /tmp/a.jpg] Слушай, пожалуйста почини авторизацию по API в мобилке!"
        draft = tg_topic_title.draft_title_from_prompt(raw)
        self.assertEqual(draft, "Почини авторизацию по API в")


class EventBusIpcTests(unittest.TestCase):
    def test_unix_datagram_wakes_bus_immediately(self):
        # Use /tmp for short AF_UNIX path (<100 bytes on macOS)
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            sock_path = os.path.join(tmp, "ev.sock")
            bus = tg_ipc.EventBus(path=sock_path)
            bus.start()
            self.addCleanup(bus.close)
            with patch.object(tg_ipc, "SOCK_PATH", sock_path):
                sent = tg_ipc.notify_watcher("turn_completed", pane_id="%9", ok=True)
            self.assertTrue(sent)
            events = bus.wait(timeout=0.5)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["event"], "turn_completed")
            self.assertEqual(events[0]["pane_id"], "%9")


class OutboxAndStyleFallbackTests(unittest.TestCase):
    def test_strip_button_styles_removes_only_style_fields(self):
        kb = {"inline_keyboard": [[{"text": "Claude", "callback_data": "x", "style": "primary"}]]}
        stripped, changed = tg_http.strip_button_styles(kb)
        self.assertTrue(changed)
        parsed = json.loads(stripped)
        self.assertEqual(parsed, {"inline_keyboard": [[{"text": "Claude", "callback_data": "x"}]]})

    def test_outbox_persists_failed_chunks_and_resumes_from_exact_chunk(self):
        with tempfile.TemporaryDirectory() as tmp:
            outbox = os.path.join(tmp, "outbox.json")
            with patch.object(tg_http, "OUTBOX_FILE", outbox):
                tg_http.enqueue_outbox({
                    "dedupe_key": "turn-1",
                    "pane_id": "%5",
                    "topic_id": 77,
                    "reply_to": 10,
                    "chunks": [
                        {"text": "chunk1", "parse_mode": "HTML", "fallback": "chunk1"},
                        {"text": "chunk2", "parse_mode": "HTML", "fallback": "chunk2"},
                    ],
                })
                # Attempt 1: chunk1 succeeds, chunk2 fails due to network blip
                calls = []
                responses = iter([
                    {"ok": True, "result": {"message_id": 501}},
                    {"ok": False},
                ])
                def send_attempt_1(text, **kw):
                    calls.append((text, kw["reply_to"]))
                    return next(responses)

                self.assertEqual(tg_http.drain_outbox(send_attempt_1), 0)
                self.assertEqual(calls, [("chunk1", 10), ("chunk2", 501)])

                # Attempt 2: resumes straight from chunk2 (chunk1 is NOT duplicated!)
                calls.clear()
                routes = []
                def send_attempt_2(text, **kw):
                    calls.append((text, kw["reply_to"]))
                    return {"ok": True, "result": {"message_id": 502}}

                self.assertEqual(tg_http.drain_outbox(send_attempt_2, lambda mid, p: routes.append((mid, p))), 1)
                self.assertEqual(calls, [("chunk2", 501)])
                self.assertEqual(routes, [(501, "%5")])


class LaunchpadProjectHubAndFoldingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.projects = root / "projects"
        (self.projects / "rocket").mkdir(parents=True)
        (self.projects / "halal-vpn").mkdir(parents=True)
        for target, attr, val in (
            (tg_sessions, "SESSIONS_FILE", str(root / "state" / "sessions.json")),
            (tg_resume, "RESUME_FILE", str(root / "state" / "resume.json")),
            (watcher, "PROJECTS_ROOT", str(self.projects)),
            (watcher, "CHAT_ID", -100999888777),
        ):
            p = patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def test_prefs_seeds_mru_from_resume_and_supports_pin_toggle(self):
        tg_resume.upsert_record(301, agent="claude", project=str(self.projects / "rocket"),
                                session_id="11111111-1111-1111-1111-111111111111",
                                model="opus", effort="xhigh", title="Авторизация", updated_at=200.0)
        tg_resume.upsert_record(302, agent="antigravity", project=str(self.projects / "halal-vpn"),
                                session_id="22222222-2222-2222-2222-222222222222",
                                model="gemini-4-carbon-high", effort="high", title="Rust ядро", updated_at=100.0)

        recents = tg_prefs.get_recent_projects(projects_root=str(self.projects), home_dir=self.tmp.name)
        self.assertEqual(recents[:2], ["rocket", "halal-vpn"])

        preset = tg_prefs.update_preset("antigravity", "gemini-4-carbon-high", "high")
        self.assertFalse(preset["pinned"])
        pinned = tg_prefs.toggle_pin_preset()
        self.assertTrue(pinned["pinned"])
        self.assertEqual(tg_prefs.get_active_preset()["agent"], "antigravity")

    def test_launchpad_renders_full_project_names_and_project_hub_links(self):
        tg_prefs.record_recent_project("rocket")
        tg_prefs.record_recent_project("halal-vpn")
        tg_sessions.register_spawned_pane(
            "%10", topic_id=555, agent="claude", project_dir=str(self.projects / "rocket"),
            model="Opus 5.5", effort="xhigh",
        )
        tg_sessions._with_lock(lambda d: d.setdefault("pane_to_title", {}).update({"%10": "Подсказки"}))

        text, markup = tg_launchpad.render_launchpad(
            chat_id=-100999888777, sessions_data=tg_sessions._load(),
            projects_root=str(self.projects), home_dir=self.tmp.name,
        )
        btn_texts = [b["text"] for row in markup["inline_keyboard"] for b in row]
        # Full project names (never shortened to 1 letter!), with open chat count on rocket
        self.assertIn("📂 rocket (1)", btn_texts)
        self.assertIn("📂 halal-vpn", btn_texts)

        # Project Hub for rocket includes deep link to topic 555 + "+ Новый чат в rocket"
        hub_text, hub_markup = tg_launchpad.render_launchpad(
            chat_id=-100999888777, sessions_data=tg_sessions._load(),
            projects_root=str(self.projects), home_dir=self.tmp.name,
            view="hub", hub_rel="rocket",
        )
        urls = [b.get("url") for row in hub_markup["inline_keyboard"] for b in row if b.get("url")]
        self.assertEqual(urls, ["https://t.me/c/999888777/555"])

    def test_soft_fold_preserves_resume_snapshot_and_locks_topic(self):
        sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        tg_sessions.register_spawned_pane(
            "%11", topic_id=777, agent="codex", project_dir=str(self.projects / "rocket"),
            model="gpt-6.2-sol", effort="high", session_id=sid,
        )
        tg_resume.upsert_record(777, agent="codex", project=str(self.projects / "rocket"),
                                session_id=sid, model="gpt-6.2-sol", effort="high", title="Миграция БД")
        with patch.object(watcher, "tg_api", return_value={"ok": True}) as api, \
                patch.object(watcher, "tg_send"), \
                patch.object(watcher.subprocess, "run", return_value=Mock(returncode=0, stdout="codex-1\n")):
            watcher.fold_topic_session(777, notify=True)

        rec = tg_resume.get(777)
        self.assertTrue(rec["archived"])
        self.assertEqual(rec["session_id"], sid)
        methods = [c.args[0] for c in api.call_args_list]
        self.assertIn("closeForumTopic", methods)


class NativeCliHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        p = patch.object(tg_sessions, "SESSIONS_FILE", str(root / "sessions.json"))
        p.start()
        self.addCleanup(p.stop)
        tg_sessions.register_spawned_pane("%21", topic_id=888, agent="claude", project_dir="/tmp/demo")
        tg_sessions.register_spawned_pane("%22", topic_id=889, agent="antigravity", project_dir="/tmp/demo")

    def test_claude_stop_failure_marks_error_and_sends_rate_limit_alert(self):
        tg_sessions.save_claude_status("%21", {
            "session_id": "s1",
            "rate_limits": {"five_hour": {"used_percentage": 100.0, "resets_at": 1900000000}},
        })
        payload = {
            "hook_event_name": "StopFailure",
            "error": "rate_limit",
            "error_details": "429 Too Many Requests",
        }
        sent = []
        with patch.dict(os.environ, {"TMUX": "1", "TMUX_PANE": "%21"}), \
                patch.object(tg_claude_hook, "_tg_send", side_effect=lambda txt, **kw: sent.append(txt) or {"ok": True}):
            tg_claude_hook._handle_hook(payload)

        self.assertEqual(tg_sessions.get_runtime_state("%21")["state"], "error")
        self.assertEqual(len(sent), 1)
        self.assertIn("Исчерпан лимит запросов Claude", sent[0])
        self.assertIn("Ожидаемый сброс лимита", sent[0])

    def test_claude_permission_request_redacts_secrets_and_renders_question_buttons(self):
        secret = "sk-supersecretkey123456789"
        _, kb = tg_claude_hook._permission_card_from_hook("%21", {
            "tool_name": "AskUserQuestion",
            "tool_input": {"questions": [{"question": "Какую БД выбрать?", "options": [{"label": "Postgres"}, {"label": "SQLite"}]}]},
        })
        self.assertEqual(len(kb["inline_keyboard"]), 3)  # 2 options + Cancel

        cmd_text, _ = tg_claude_hook._permission_card_from_hook("%21", {
            "tool_name": "Bash",
            "tool_input": {"command": f"API_TOKEN={secret} pytest tests/", "description": "Run tests"},
        })
        self.assertNotIn(secret, cmd_text)
        self.assertIn("pytest tests/", cmd_text)

    def test_antigravity_stop_hook_catches_quota_exhaustion(self):
        payload = {
            "hookEventName": "Stop",
            "terminationReason": "ERROR",
            "error": "API error: 429 RESOURCE_EXHAUSTED: quota exceeded",
            "fullyIdle": True,
        }
        sent = []
        with patch.dict(os.environ, {"TMUX_PANE": "%22"}), \
                patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                patch("sys.stdout", io.StringIO()), \
                patch.object(tg_agy_hook, "_send", side_effect=lambda tid, txt, **kw: sent.append((tid, txt))):
            tg_agy_hook.main()

        self.assertEqual(tg_sessions.get_runtime_state("%22")["state"], "error")
        self.assertEqual(len(sent), 1)
        self.assertIn("Исчерпан лимит квоты Antigravity", sent[0][1])

    def test_antigravity_stop_hook_defers_transient_network_error_to_bridge_auto_retry(self):
        # Mark pane %22 as having an active bridge-managed turn.
        def _seed_turn(d):
            d.setdefault("pane_to_agy_turn", {})["%22"] = {"message_id": 500, "session": "s1"}
        tg_sessions._with_lock(_seed_turn)
        payload = {
            "hookEventName": "Stop",
            "terminationReason": "ERROR",
            "error": 'generating and executing: request failed: Post "https://example": Bad Gateway',
            "conversationId": "464cdc52-68d7-480b-b569-8df294336644",
            "fullyIdle": True,
        }
        sent = []
        with patch.dict(os.environ, {"TMUX_PANE": "%22"}), \
                patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                patch("sys.stdout", io.StringIO()), \
                patch.object(tg_agy_hook, "_send", side_effect=lambda tid, txt, **kw: sent.append((tid, txt))):
            tg_agy_hook.main()

        self.assertEqual(sent, [])
        self.assertEqual(tg_sessions.get_runtime_state("%22")["state"], "working")
        hook_err = tg_sessions._load().get("pane_to_agy_hook_error", {}).get("%22")
        self.assertIsNotNone(hook_err)
        self.assertTrue(hook_err["transient"])
        self.assertTrue(hook_err["suppressed"])

    def test_antigravity_stop_hook_still_alerts_immediately_on_verification_required(self):
        def _seed_turn(d):
            d.setdefault("pane_to_agy_turn", {})["%22"] = {"message_id": 501, "session": "s1"}
        tg_sessions._with_lock(_seed_turn)
        payload = {
            "hookEventName": "Stop",
            "terminationReason": "ERROR",
            "error": "transport error (PermissionDenied, HTTP 403): Verify your account to continue.",
            "conversationId": "464cdc52-68d7-480b-b569-8df294336644",
            "fullyIdle": True,
        }
        sent = []
        with patch.dict(os.environ, {"TMUX_PANE": "%22"}), \
                patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                patch("sys.stdout", io.StringIO()), \
                patch.object(tg_agy_hook, "_send", side_effect=lambda tid, txt, **kw: sent.append((tid, txt))):
            tg_agy_hook.main()

        self.assertEqual(len(sent), 1)
        self.assertIn("Verify your account", sent[0][1])
        self.assertEqual(tg_sessions.get_runtime_state("%22")["state"], "error")

    def test_codex_event_inspector_detects_rate_limit_and_errors(self):
        alerted = set()
        state, msg = watcher._inspect_codex_event("%30", 900, {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "rate_limits": {
                    "rate_limit_reached_type": "rate_limit_reached",
                    "secondary": {"used_percent": 100.0, "resets_at": 1900000000},
                },
            },
        }, alerted)
        self.assertEqual(state, "error")
        self.assertIn("Исчерпан лимит Codex", msg)

    def test_stop_hook_omits_redundant_project_prefix_inside_topic(self):
        payload = {"last_assistant_message": "Готово, баг исправлен.", "turn_id": "t-unique-99", "session_id": "s-99"}
        sent_texts = []
        with tempfile.TemporaryDirectory() as dedupe_dir, \
                patch.dict(os.environ, {"TMUX": "1", "TMUX_PANE": "%21"}), \
                patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                patch.object(tg_stop_hook.tg_hook_dedupe, "MARKER_DIR", dedupe_dir), \
                patch.object(tg_stop_hook, "load_config", return_value={"TG_BOT_TOKEN": "tok", "TG_CHAT_ID": "-1001"}), \
                patch.object(tg_stop_hook, "_send_direct", side_effect=lambda _b, _c, text, **kw: sent_texts.append(text) or {"ok": True, "result": {"message_id": 1}}):
            tg_stop_hook.main()

        self.assertEqual(sent_texts, ["Готово, баг исправлен."])
        self.assertEqual(tg_sessions.get_runtime_state("%21")["state"], "completed")

    def test_stop_hook_keeps_working_when_background_tasks_active(self):
        payload = {
            "last_assistant_message": "Запустил 3 фоновых субагента.",
            "turn_id": "t-bg-1",
            "session_id": "s-bg-1",
            "background_tasks": [{"id": "agent-1", "status": "running"}],
        }
        with tempfile.TemporaryDirectory() as dedupe_dir, \
                patch.dict(os.environ, {"TMUX": "1", "TMUX_PANE": "%21"}), \
                patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                patch.object(tg_stop_hook.tg_hook_dedupe, "MARKER_DIR", dedupe_dir), \
                patch.object(tg_stop_hook, "load_config", return_value={"TG_BOT_TOKEN": "tok", "TG_CHAT_ID": "-1001"}), \
                patch.object(tg_stop_hook, "_send_direct", return_value={"ok": True, "result": {"message_id": 2}}):
            tg_stop_hook.main()

        self.assertEqual(tg_sessions.get_runtime_state("%21")["state"], "working")

    def test_prev_visible_prevents_white_dip_when_completed_chat_receives_quick_followup(self):
        tg_sessions.save_runtime_state("%21", "completed", now=100.0)
        tg_sessions.save_runtime_state("%21", "working", now=120.0)
        rt = tg_sessions.get_runtime_state("%21")
        # At 123s (3s into turn), stays 🟢 instead of dipping to ⚪!
        self.assertEqual(tg_topic_title.effective_status_circle(rt, now=123.0), "🟢")
        # At 129s (>=8s into turn), turns 🟡!
        self.assertEqual(tg_topic_title.effective_status_circle(rt, now=129.0), "🟡")


class AntigravitySubagentStatusRegressionTests(unittest.TestCase):
    """Regression suite for Topic 39928 (`tpark`): parent idle while subagents run in background."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.brain = self.root / "brain"
        self.brain.mkdir(parents=True)
        self.db_path = self.root / "conversation_summaries.db"
        self._init_db()
        for obj, attr, val in (
            (tg_sessions, "SESSIONS_FILE", str(self.root / "sessions.json")),
            (tg_resume, "RESUME_FILE", str(self.root / "resume.json")),
            (tg_agy_status, "CONVERSATION_DB", self.db_path),
            (tg_agy_delivery, "BRAIN_DIR", self.brain),
        ):
            p = patch.object(obj, attr, val)
            p.start()
            self.addCleanup(p.stop)

        self.parent_cid = "de66fffc-7f37-47cd-abe8-4143da72cd4d"
        self.sub_cid = "35e01023-18c3-45e1-95bc-7296167caaf9"
        tg_sessions.register_spawned_pane(
            "%224", topic_id=39928, agent="antigravity", project_dir="/tmp/tpark",
            startup={"native": True, "session": "antigravity-999", "ready": True},
        )

    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                parent_conversation_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '',
                not_fully_idle NUMERIC NOT NULL DEFAULT 0,
                killed NUMERIC NOT NULL DEFAULT 0
            )
            """
        )
        conn.commit()
        conn.close()

    def _upsert_conv(self, cid: str, parent: str, status: str, not_fully_idle: int):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT OR REPLACE INTO conversation_summaries (conversation_id, parent_conversation_id, status, not_fully_idle, killed) VALUES (?, ?, ?, ?, 0)",
            (cid, parent, status, not_fully_idle),
        )
        conn.commit()
        conn.close()

    def test_parent_idle_with_running_subagents_stays_yellow_then_turns_green_when_all_finish(self):
        # Parent yielded foreground turn (IDLE), while child subagent is RUNNING in DB:
        self._upsert_conv(self.parent_cid, "", "CASCADE_RUN_STATUS_IDLE", 0)
        self._upsert_conv(self.sub_cid, self.parent_cid, "CASCADE_RUN_STATUS_RUNNING", 1)

        # Even if statusLine emits agent_state="idle" and task_count=0:
        tg_agy_status.record_status("%224", "antigravity-999", {
            "product": "antigravity",
            "model": {"id": "gemini-4-carbon-high", "display_name": "Gemini 4 Carbon (High)", "effort": "high"},
            "conversation_id": self.parent_cid,
            "agent_state": "idle",
            "tool_confirmation_pending": False,
            "pending_input_count": 0,
            "task_count": 0,
        })
        rt = tg_sessions.get_runtime_state("%224")
        self.assertEqual(rt["state"], "working")

        # Delivery of interim answer ("Как прогресс?") while subagent is still running keeps state="working" (🟡)!
        transcript, _ = tg_agy_delivery.transcript_paths(self.parent_cid)
        transcript.parent.mkdir(parents=True, exist_ok=True)
        tg_sessions.queue_message("%224", "Как прогресс?", 40025)
        status = tg_agy_status.native_status("%224")
        tg_agy_delivery.pump("%224", "antigravity-999", 39928, status, submit=lambda _t: True, send=lambda *a, **kw: {"ok": True, "result": {"message_id": 500}})
        with transcript.open("a") as f:
            f.write(json.dumps({
                "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "step_index": 1,
                "content": "<USER_REQUEST>\n" + tg_agy_delivery.literal_prompt("Как прогресс?", 40025) + "\n</USER_REQUEST>",
            }) + "\n")
            f.write(json.dumps({
                "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "step_index": 2,
                "content": "Идём бодро, все 3 субагента в работе!",
            }) + "\n")
        tg_agy_delivery.pump("%224", "antigravity-999", 39928, status, submit=lambda _t: True, send=lambda *a, **kw: {"ok": True, "result": {"message_id": 501}})
        self.assertEqual(tg_sessions.get_runtime_state("%224")["state"], "working")

        # Now subagent finishes in DB -> refresh_live_runtime_state transitions "working" -> "completed" (🟢), NOT "idle" (⚪)!
        self._upsert_conv(self.sub_cid, self.parent_cid, "CASCADE_RUN_STATUS_IDLE", 0)
        self.assertTrue(tg_agy_status.refresh_live_runtime_state("%224"))
        final_rt = tg_sessions.get_runtime_state("%224")
        self.assertEqual(final_rt["state"], "completed")
        self.assertEqual(tg_topic_title.effective_status_circle(final_rt, now=final_rt["since"] + 5.0), "🟢")

    def test_stale_working_statusline_self_heals_and_flushes_undelivered_continuation(self):
        """Exact regression for Topic 39928: reactive subagent wakeup ended without idle statusLine."""
        self._upsert_conv(self.parent_cid, "", "CASCADE_RUN_STATUS_IDLE", 0)
        self._upsert_conv(self.sub_cid, self.parent_cid, "CASCADE_RUN_STATUS_IDLE", 0)

        # Simulate initial turn answered at step 2, leaving continuation watch open,
        # and then a reactive subagent wakeup leaving statusLine stuck at "working" while step 4 is DONE on disk:
        transcript, _ = tg_agy_delivery.transcript_paths(self.parent_cid)
        transcript.parent.mkdir(parents=True, exist_ok=True)
        tg_agy_status.record_status("%224", "antigravity-999", {
            "product": "antigravity",
            "model": {"id": "gemini-4-carbon-high", "display_name": "Gemini 4 Carbon (High)", "effort": "high"},
            "conversation_id": self.parent_cid,
            "agent_state": "idle",
            "tool_confirmation_pending": False,
            "pending_input_count": 0,
            "task_count": 0,
        })
        tg_sessions.queue_message("%224", "Сделай карточки водителя", 40290)
        sent = []
        send_fn = lambda txt, **kw: sent.append(txt) or {"ok": True, "result": {"message_id": 600 + len(sent)}}
        st_idle = tg_agy_status.native_status("%224")
        tg_agy_delivery.pump("%224", "antigravity-999", 39928, st_idle, submit=lambda _t: True, send=send_fn)
        with transcript.open("a") as f:
            f.write(json.dumps({
                "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "step_index": 1,
                "content": "<USER_REQUEST>\n" + tg_agy_delivery.literal_prompt("Сделай карточки водителя", 40290) + "\n</USER_REQUEST>",
            }) + "\n")
            f.write(json.dumps({
                "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "step_index": 2,
                "content": "Принял, запустил субагента!",
            }) + "\n")
        tg_agy_delivery.pump("%224", "antigravity-999", 39928, st_idle, submit=lambda _t: True, send=send_fn)
        self.assertEqual(sent, ["Принял, запустил субагента!"])

        # Now reactive wakeup runs -> statusLine reports "working", final answer step 4 is written to transcript,
        # and no final "idle" statusLine arrives!
        tg_agy_status.record_status("%224", "antigravity-999", {
            "product": "antigravity",
            "model": {"id": "gemini-4-carbon-high", "display_name": "Gemini 4 Carbon (High)", "effort": "high"},
            "conversation_id": self.parent_cid,
            "agent_state": "working",
            "tool_confirmation_pending": False,
            "pending_input_count": 0,
            "task_count": 0,
        })
        with transcript.open("a") as f:
            f.write(json.dumps({
                "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "step_index": 4,
                "content": "Цикл по карточкам завершён, APK отправлен!",
            }) + "\n")
        old_mtime = transcript.stat().st_mtime - 10.0
        os.utime(transcript, (old_mtime, old_mtime))

        # Before reconciliation, pump refuses to deliver step 4 because status["agent_state"] == "working":
        tg_agy_delivery.pump("%224", "antigravity-999", 39928, tg_agy_status.native_status("%224"), submit=lambda _t: True, send=send_fn)
        self.assertEqual(len(sent), 1)

        # Transcript + TUI confirm foreground idle -> reconcile heals status to "idle" & completed (🟢), and pump delivers step 4!
        self.assertTrue(tg_agy_status.transcript_turn_settled(self.parent_cid, brain_dir=self.brain))
        self.assertTrue(tg_agy_status.reconcile_foreground_idle("%224", "antigravity-999", tui_subagents=0, tui_tasks=0))
        self.assertEqual(tg_agy_status.native_status("%224")["agent_state"], "idle")
        tg_agy_delivery.pump("%224", "antigravity-999", 39928, tg_agy_status.native_status("%224"), submit=lambda _t: True, send=send_fn)
        self.assertEqual(sent[-1], "Цикл по карточкам завершён, APK отправлен!")
        self.assertEqual(tg_sessions.get_runtime_state("%224")["state"], "completed")

    def test_bidirectional_tui_sync_and_sandboxed_research_subagent_keep_yellow_over_green(self):
        """Regression for Topic 39928: research subagent freezes DB at IDLE + silent statusLine must show 🟡, not 🟢."""
        self._upsert_conv(self.parent_cid, "", "CASCADE_RUN_STATUS_IDLE", 0)
        # Sandboxed `research` subagent froze in DB at IDLE, while its transcript on disk is actively streaming:
        self._upsert_conv(self.sub_cid, self.parent_cid, "CASCADE_RUN_STATUS_IDLE", 0)
        sub_transcript, _ = tg_agy_delivery.transcript_paths(self.sub_cid)
        sub_transcript.parent.mkdir(parents=True, exist_ok=True)
        with sub_transcript.open("w") as f:
            f.write(json.dumps({"type": "GENERIC", "source": "MODEL", "status": "DONE", "step_index": 50, "content": "Reading file"}) + "\n")

        # 1) Child transcript activity alone detects running research subagent even when DB says IDLE:
        self.assertTrue(tg_agy_status.has_active_subagents_in_db(self.parent_cid, db_path=self.db_path, brain_dir=self.brain))

        # 2) Even if pane started as `completed` (🟢) and statusLine stopped firing, TUI probe (`1 subagent(s)`) flips it to `working` (🟡):
        tg_agy_status.record_status("%224", "antigravity-999", {
            "product": "antigravity",
            "model": {"id": "gemini-4-carbon-high", "display_name": "Gemini 4 Carbon (High)", "effort": "high"},
            "conversation_id": self.parent_cid,
            "agent_state": "idle",
            "tool_confirmation_pending": False,
            "pending_input_count": 0,
            "task_count": 0,
        })
        tg_sessions.save_runtime_state("%224", "completed", now=100.0)
        self.assertTrue(tg_agy_status.sync_from_tui_probe(
            "%224", "antigravity-999", {"kind": "foreground_idle", "subagents": 1, "tasks": 0},
            brain_dir=self.brain, db_path=self.db_path,
        ))
        self.assertEqual(tg_sessions.get_runtime_state("%224")["state"], "working")
        self.assertEqual(tg_agy_status.native_status("%224")["running_subagents"], 1)
        self.assertEqual(tg_agy_status.native_status("%224")["agent_state"], "idle")

        # 3) Once subagent settles AND parent transcript settles AND TUI shows 0 subagents -> transitions cleanly to `completed` (🟢)!
        with sub_transcript.open("a") as f:
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "step_index": 51, "content": "Audit done"}) + "\n")
        parent_transcript, _ = tg_agy_delivery.transcript_paths(self.parent_cid)
        parent_transcript.parent.mkdir(parents=True, exist_ok=True)
        with parent_transcript.open("w") as f:
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "step_index": 10, "content": "Here are 3 options"}) + "\n")
        old_ts = parent_transcript.stat().st_mtime - 10.0
        os.utime(sub_transcript, (old_ts, old_ts))
        os.utime(parent_transcript, (old_ts, old_ts))
        tg_sessions._with_lock(lambda d: d.setdefault("pane_to_agy_status_ts", {}).__setitem__("%224", old_ts))

        self.assertTrue(tg_agy_status.sync_from_tui_probe(
            "%224", "antigravity-999", {"kind": "foreground_idle", "subagents": 0, "tasks": 0},
            brain_dir=self.brain, db_path=self.db_path,
        ))
        self.assertEqual(tg_sessions.get_runtime_state("%224")["state"], "completed")
        self.assertNotIn("running_subagents", tg_agy_status.native_status("%224"))


if __name__ == "__main__":
    unittest.main()
