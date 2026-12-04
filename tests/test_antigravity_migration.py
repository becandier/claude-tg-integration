import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import tg_reply_watcher as watcher
import tg_sessions


class NativeUpgradeTests(unittest.TestCase):
    def test_upgrades_unused_or_region_denied_topics_only(self):
        project = "/some/project"
        banner = f"[Antigravity] Ожидаю сообщения из Telegram. Проект: {project}"
        failure = "❌ Antigravity: Eligibility check failed: Your current account is not eligible for Antigravity, because it is not currently available in your location."
        self.assertTrue(watcher._legacy_agy_can_upgrade(banner, project))
        self.assertTrue(watcher._legacy_agy_can_upgrade(f"{banner}\n[Antigravity] Telegram #25\ntest\n{failure}", project))
        self.assertFalse(watcher._legacy_agy_can_upgrade(banner + "\n[Antigravity] Telegram #25\nnew request", project))
        self.assertFalse(watcher._legacy_agy_can_upgrade(banner + "\n" + failure + "\nworking", project))
        self.assertFalse(watcher._legacy_agy_can_upgrade(banner, "/another/project"))

    def test_preserves_pinned_model_in_verified_idle_topic(self):
        with tempfile.TemporaryDirectory() as project, \
                patch.object(tg_sessions, "SESSIONS_FILE", os.path.join(project, "routes")):
            pane, session = "%7", "antigravity-123"
            tg_sessions.save_topic(pane, 201)
            tg_sessions.save_startup(pane, {"session": session})
            tg_sessions.save_project(pane, project)
            tg_sessions.save_agent(pane, "antigravity")
            tg_sessions.save_model_settings(pane, "gemini-4-carbon-high", "high")
            worker = os.path.join(os.path.dirname(watcher.__file__), "tg_antigravity.py")
            banner = f"[Antigravity] Ожидаю сообщения из Telegram. Проект: {project}"
            def tmux(argv, **kwargs):
                if argv[0] == "/usr/bin/pgrep":
                    return subprocess.CompletedProcess(argv, 1, "", "")
                output = {"display-message": f"{session}\t1234\tpython3 '{worker}'", "capture-pane": banner,
                          "respawn-pane": ""}[argv[1]]
                return subprocess.CompletedProcess(argv, 0, output, "")
            with patch.object(watcher.subprocess, "run", side_effect=tmux) as run, \
                    patch.object(watcher.agy_models, "agy_binary", return_value="/guard/bin/agy"):
                watcher._upgrade_unused_agy_panes()
            self.assertIn("respawn-pane", run.call_args.args[0])
            self.assertIn("/guard/bin/agy", run.call_args.args[0])
            self.assertIn("gemini-4-carbon-high", run.call_args.args[0])
            self.assertEqual(tg_sessions.get_topic(pane), 201)
            self.assertTrue(tg_sessions._load()["pane_to_startup"][pane]["native"])
