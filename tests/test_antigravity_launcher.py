from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import agy_models
import tg_reply_watcher as watcher
import tg_sessions


class ProtectedLauncherTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = self.home = Path(temporary.name)
        self.support = home / "Library" / "Application Support" / "GeminiNetSwitch"
        self.launcher = self.support / "bin" / "agy"
        self.config = home / ".claude" / "tg-integration" / "tg_config.sh"
        self.config.parent.mkdir(parents=True)
        for obj, attr, options in (
            (Path, "home", {"return_value": home}),
            (tg_sessions, "SESSIONS_FILE", {"new": str(home / "sessions.json")}),
            (agy_models.shutil, "which", {"return_value": "/global/agy"}),
        ):
            override = patch.object(obj, attr, **options)
            value = override.start()
            self.addCleanup(override.stop)
            if attr == "which":
                self.which = value

    def make_executable(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        path.chmod(0o700)

    def test_explicit_config_launcher_takes_precedence(self):
        alternate = self.home / "other wrapper"
        self.make_executable(alternate)
        self.make_executable(self.launcher)
        self.config.write_text(f'ANTIGRAVITY_LAUNCHER="{alternate}"\n')
        self.assertEqual(agy_models.agy_binary(), str(alternate))
        self.assertTrue(agy_models.agy_pane_is_protected(str(alternate)))
        self.assertFalse(agy_models.agy_pane_is_protected(str(self.launcher)))
        self.which.assert_not_called()

    def test_configured_invalid_launcher_does_not_fall_back(self):
        self.make_executable(self.launcher)
        for launcher in ("", "agy", str(self.home / "missing"), str(self.home)):
            with self.subTest(launcher=launcher):
                self.config.write_text(f'ANTIGRAVITY_LAUNCHER="{launcher}"\n')
                self.assertIsNone(agy_models.agy_binary())
                self.assertFalse(agy_models.agy_pane_is_protected(launcher))
        self.which.assert_not_called()

    def test_missing_panel_launcher_never_calls_unprotected_cli(self):
        (self.home / "Applications" / "Claude Network.app").mkdir(parents=True)
        self.assertIsNone(agy_models.agy_binary())
        with self.assertRaises(FileNotFoundError):
            agy_models.model_catalog()
        self.which.assert_not_called()

    def test_discovery_prefers_panel_launcher_then_fails_closed(self):
        self.assertEqual(agy_models.agy_binary(), "/global/agy")
        self.which.reset_mock()
        self.make_executable(self.launcher)
        self.assertEqual(agy_models.agy_binary(), str(self.launcher))
        self.launcher.chmod(0o600)
        self.assertIsNone(agy_models.agy_binary())
        self.which.assert_not_called()

    def test_legacy_and_raw_native_panes_cannot_accept_new_requests(self):
        self.make_executable(self.launcher)
        tg_sessions.save_topic("%7", 101)
        tg_sessions.save_agent("%7", "antigravity")
        with patch.object(watcher, "tg_send") as send, patch.object(watcher, "tg_react") as react:
            self.assertFalse(watcher.queue_if_blocked("%7", "legacy", 20, 101))
            tg_sessions.save_startup("%7", {"native": True, "launcher": "/global/agy"})
            self.assertFalse(watcher.queue_if_blocked("%7", "raw", 21, 101))
            self.assertEqual(tg_sessions.pending_messages("%7"), [])
            self.assertEqual(send.call_count, 2)
            react.assert_not_called()
            tg_sessions.save_startup("%7", {"native": True, "launcher": str(self.launcher)})
            self.assertFalse(watcher.queue_if_blocked("%7", "protected", 22, 101))
            self.assertEqual(tg_sessions.pending_messages("%7"), [{"text": "protected", "message_id": 22}])
            react.assert_called_once_with(22)
