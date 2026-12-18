import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import tg_prefs
import tg_reply_watcher as watcher
import tg_resume
import tg_sessions


class DeletedTopicCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.projects = root / "projects"
        (self.projects / "daghome").mkdir(parents=True)
        (self.projects / "halal").mkdir(parents=True)

        patches = [
            patch.object(tg_sessions, "SESSIONS_FILE", str(root / "sessions.json")),
            patch.object(tg_resume, "RESUME_FILE", str(root / "resume.json")),
            patch.object(tg_prefs, "PREFS_FILE", str(root / "prefs.json")),
            patch.object(watcher, "PROJECTS_ROOT", str(self.projects)),
            patch.object(watcher, "CHAT_ID", -100999888777),
            patch.object(watcher, "USER_ID", 12345),
            patch.object(watcher, "_last_topic_probe", 0.0),
            patch.object(watcher, "_last_pane_check", 0.0),
            patch.object(watcher, "_topic_edit_backoff_until", 0.0),
            patch.dict(watcher._last_topic_probed_at, {}, clear=True),
            patch.dict(watcher._last_header_digest, {}, clear=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_error_classifier_matches_only_deleted_topic_errors(self):
        self.assertTrue(watcher._is_deleted_topic_error(
            {"ok": False, "error_code": 400, "description": "Bad Request: TOPIC_ID_INVALID"}
        ))
        self.assertTrue(watcher._is_deleted_topic_error(
            {"ok": False, "error_code": 400, "description": "Bad Request: TOPIC_DELETED"}
        ))
        self.assertTrue(watcher._is_deleted_topic_error(
            {"ok": False, "error_code": 400, "description": "Bad Request: message thread not found"}
        ))
        self.assertFalse(watcher._is_deleted_topic_error(
            {"ok": False, "error_code": 400, "description": "Bad Request: TOPIC_NOT_MODIFIED"}
        ))
        self.assertFalse(watcher._is_deleted_topic_error(
            {"ok": False, "error_code": 400, "description": "Bad Request: MESSAGE_ID_INVALID"}
        ))
        self.assertFalse(watcher._is_deleted_topic_error({"ok": False}))
        self.assertFalse(watcher._is_deleted_topic_error({"ok": True}))
        self.assertFalse(watcher._is_deleted_topic_error(Mock()))

    def test_prune_deleted_topics_forgets_deleted_resume_entries_and_keeps_live_and_archived(self):
        old_ts = time.time() - 600
        tg_resume.upsert_record(
            42010, agent="codex", project=str(self.projects / "halal"),
            session_id="s-halal", topic_name="⚪ 6.2 · halal · Old", updated_at=old_ts,
        )
        tg_resume.upsert_record(
            42, agent="antigravity", project="/tmp/temp-ws",
            session_id="s-tmp", topic_name="", updated_at=old_ts,
        )
        tg_resume.upsert_record(
            45262, agent="antigravity", project=str(self.projects / "daghome"),
            session_id="s-live", topic_name="🟡 G4N · daghome · Active", updated_at=old_ts,
        )
        tg_resume.upsert_record(
            99999, agent="claude", project=str(self.projects / "daghome"),
            session_id="s-arch", topic_name="⚪ Op · daghome · Archived", updated_at=old_ts,
        )
        tg_resume.set_archived(99999, True)
        tg_prefs.save_launchpad_msg_id(45261)

        def fake_api(method, params=None, **kwargs):
            tid = int((params or {}).get("message_thread_id", 0))
            if tid in (42, 42010):
                return {"ok": False, "error_code": 400, "description": "Bad Request: TOPIC_ID_INVALID"}
            if tid == 45262:
                return {"ok": False, "error_code": 400, "description": "Bad Request: TOPIC_NOT_MODIFIED"}
            return {"ok": True}

        with patch.object(watcher, "tg_api", side_effect=fake_api) as api, \
                patch.object(watcher, "live_tmux_panes", return_value={}), \
                patch.object(watcher, "tg_edit", return_value={"ok": True}) as edit:
            cleaned = watcher.prune_deleted_topics(force=True)

        self.assertEqual(sorted(cleaned), [42, 42010])
        self.assertIsNone(tg_resume.get(42))
        self.assertIsNone(tg_resume.get(42010))
        self.assertIsNotNone(tg_resume.get(45262))
        self.assertIsNotNone(tg_resume.get(99999))
        probed_methods = {
            int(c.args[1]["message_thread_id"]): c.args[0]
            for c in api.call_args_list
        }
        self.assertEqual(probed_methods[42010], "editForumTopic")
        self.assertEqual(probed_methods[42], "reopenForumTopic")
        self.assertNotIn(99999, probed_methods)
        self.assertTrue(edit.called)
        self.assertEqual(edit.call_args[0][0], 45261)

    def test_prune_deleted_topics_kills_only_managed_tmux_session_and_cleans_pane(self):
        old_ts = time.time() - 600
        tg_sessions.register_spawned_pane(
            "%5", topic_id=501, agent="codex", project_dir=str(self.projects / "daghome"),
            model="gpt-6.2", effort="high", session_id="sid-501",
        )
        tg_sessions.save_topic_name("%5", "🟡 6.2 · daghome · Work")
        tg_resume.upsert_record(
            501, agent="codex", project=str(self.projects / "daghome"),
            session_id="sid-501", topic_name="🟡 6.2 · daghome · Work", updated_at=old_ts,
        )
        tg_sessions.register_spawned_pane(
            "%6", topic_id=502, agent="claude", project_dir=str(self.projects / "halal"),
            model="opus", effort="high", session_id="sid-502",
        )
        tg_sessions.save_topic_name("%6", "🟡 Op · halal · Personal")
        tg_resume.upsert_record(
            502, agent="claude", project=str(self.projects / "halal"),
            session_id="sid-502", topic_name="🟡 Op · halal · Personal", updated_at=old_ts,
        )

        with patch.object(
            watcher, "tg_api",
            return_value={"ok": False, "error_code": 400, "description": "Bad Request: TOPIC_ID_INVALID"},
        ), patch.object(
            watcher, "live_tmux_panes", return_value={"%5": "codex-123", "%6": "my-personal-tmux"},
        ), patch.object(watcher, "_terminate_tmux_session_only") as term, \
                patch.object(watcher, "cleanup_media") as clean_media:
            cleaned = watcher.prune_deleted_topics(force=True)

        self.assertEqual(sorted(cleaned), [501, 502])
        term.assert_called_once_with("codex-123", "%5")
        self.assertEqual(clean_media.call_count, 2)
        self.assertEqual(tg_sessions.get_topic("%5"), "")
        self.assertEqual(tg_sessions.get_topic("%6"), "")
        self.assertIsNone(tg_resume.get(501))
        self.assertIsNone(tg_resume.get(502))

    def test_prune_deleted_topics_keeps_state_on_transient_error_and_stops_on_429(self):
        old_ts = time.time() - 600
        for tid in (101, 102):
            tg_resume.upsert_record(
                tid, agent="codex", project=str(self.projects / "daghome"),
                session_id=f"s-{tid}", topic_name=f"⚪ 6.2 · daghome · T{tid}", updated_at=old_ts,
            )

        responses = [
            {"ok": False, "error_code": 429, "description": "Too Many Requests"},
            {"ok": False, "error_code": 400, "description": "Bad Request: TOPIC_ID_INVALID"},
        ]
        with patch.object(watcher, "tg_api", side_effect=responses) as api:
            cleaned = watcher.prune_deleted_topics(force=True)

        self.assertEqual(cleaned, [])
        self.assertEqual(api.call_count, 1)
        self.assertIsNotNone(tg_resume.get(101))
        self.assertIsNotNone(tg_resume.get(102))

    def test_sync_topic_titles_cleans_up_on_topic_id_invalid(self):
        tg_sessions.register_spawned_pane(
            "%9", topic_id=900, agent="claude", project_dir=str(self.projects / "halal"),
            model="opus", effort="high", session_id="sid-900",
        )
        tg_sessions.save_draft_title("%9", "New title")
        tg_resume.upsert_record(
            900, agent="claude", project=str(self.projects / "halal"),
            session_id="sid-900", title="New title",
        )

        with patch.object(watcher, "pane_exists", return_value=True), \
                patch.object(
                    watcher, "tg_api",
                    return_value={"ok": False, "error_code": 400, "description": "Bad Request: TOPIC_ID_INVALID"},
                ), \
                patch.object(watcher.subprocess, "run", return_value=Mock(returncode=0, stdout="claude-9\n")), \
                patch.object(watcher, "_terminate_tmux_session_only") as term, \
                patch.object(watcher, "cleanup_media"):
            watcher.sync_topic_titles()

        term.assert_called_once_with("claude-9", "%9")
        self.assertEqual(tg_sessions.get_topic("%9"), "")
        self.assertIsNone(tg_resume.get(900))

    def test_check_dead_panes_forgets_resume_when_notification_fails_with_deleted_topic(self):
        tg_sessions.register_spawned_pane(
            "%12", topic_id=912, agent="codex", project_dir=str(self.projects / "daghome"),
            model="gpt-6.2", effort="high", session_id="sid-912",
        )
        tg_resume.upsert_record(
            912, agent="codex", project=str(self.projects / "daghome"),
            session_id="sid-912",
        )

        with patch.object(watcher, "live_tmux_panes", return_value={}), \
                patch.object(
                    watcher, "tg_send",
                    return_value={"ok": False, "error_code": 400, "description": "Bad Request: message thread not found"},
                ), \
                patch.object(watcher, "cleanup_media"):
            watcher.check_dead_panes()

        self.assertEqual(tg_sessions.get_topic("%12"), "")
        self.assertIsNone(tg_resume.get(912))

    def test_process_update_handles_manual_close_reopen_and_edit_service_messages(self):
        tg_sessions.register_spawned_pane(
            "%15", topic_id=915, agent="codex", project_dir=str(self.projects / "daghome"),
            model="gpt-6.2", effort="high", session_id="sid-915",
        )
        tg_resume.upsert_record(
            915, agent="codex", project=str(self.projects / "daghome"),
            session_id="sid-915", topic_name="🟡 6.2 · daghome · Work",
        )

        # 1. Manual rename updates stored topic_name
        watcher._process_update({
            "message": {
                "chat": {"id": -100999888777},
                "from": {"id": 12345},
                "message_thread_id": 915,
                "forum_topic_edited": {"name": "Custom Name"},
            }
        }, async_heavy=False)
        self.assertEqual(tg_resume.get(915)["topic_name"], "Custom Name")
        self.assertEqual(tg_sessions._load()["pane_to_topic_name"]["%15"], "Custom Name")

        # 2. Manual close archives topic and terminates tmux without re-calling closeForumTopic
        with patch.object(watcher, "tg_api", return_value={"ok": True}) as api, \
                patch.object(watcher.subprocess, "run", return_value=Mock(returncode=0, stdout="codex-15\n")):
            watcher._process_update({
                "message": {
                    "chat": {"id": -100999888777},
                    "from": {"id": 12345},
                    "message_thread_id": 915,
                    "forum_topic_closed": {},
                }
            }, async_heavy=False)
        self.assertTrue(tg_resume.get(915)["archived"])
        self.assertNotIn("closeForumTopic", [c.args[0] for c in api.call_args_list])

        # 3. Manual reopen unarchives topic
        watcher._process_update({
            "message": {
                "chat": {"id": -100999888777},
                "from": {"id": 12345},
                "message_thread_id": 915,
                "forum_topic_reopened": {},
            }
        }, async_heavy=False)
        self.assertFalse(tg_resume.get(915).get("archived"))

    def test_prune_orphan_panes_cleans_dead_orphans_including_last_stop_at(self):
        tg_sessions.save_topic("%0", 45262)
        tg_sessions.save_effort("%1", "medium")
        tg_sessions.save_model("%1", "gpt-6-sol")
        tg_sessions._with_lock(
            lambda data: data.setdefault("pane_to_last_stop_at", {}).update({"%0": 100.0, "%226": 90.0})
        )

        removed = tg_sessions.prune_orphan_panes({"%0"})
        self.assertEqual(removed, ["%1", "%226"])
        data = tg_sessions._load()
        self.assertEqual(data["pane_to_topic"], {"%0": 45262})
        self.assertEqual(data["pane_to_last_stop_at"], {"%0": 100.0})
        self.assertNotIn("%1", data.get("pane_to_effort", {}))
        self.assertNotIn("%1", data.get("pane_to_model", {}))


if __name__ == "__main__":
    unittest.main()
