import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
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
                          "show-options": "", "set-option": "", "respawn-pane": ""}[argv[1]]
                return subprocess.CompletedProcess(argv, 0, output, "")
            with patch.object(watcher.subprocess, "run", side_effect=tmux) as run, \
                    patch.object(watcher.agy_models, "agy_binary", return_value="/guard/bin/agy"):
                watcher._upgrade_unused_agy_panes()
            self.assertIn("respawn-pane", run.call_args.args[0])
            self.assertIn("/guard/bin/agy", run.call_args.args[0])
            self.assertIn("gemini-4-carbon-high", run.call_args.args[0])
            self.assertEqual(tg_sessions.get_topic(pane), 201)
            self.assertTrue(tg_sessions._load()["pane_to_startup"][pane]["native"])

    @unittest.skipUnless(shutil.which("tmux"), "requires an isolated tmux server")
    def test_dead_gateway_holds_pane_and_next_start_reuses_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            prefix = ["tmux", "-S", str(root / "tmux"), "-f", "/dev/null"]
            real_run = subprocess.run
            session = "antigravity-345"
            topic = 202
            worker = root / "tg_antigravity.py"
            worker.write_text(
                "import os, time\n"
                "print(f'[Antigravity] Ожидаю сообщения из Telegram. Проект: {os.getcwd()}', flush=True)\n"
                "time.sleep(30)\n"
            )
            launcher = root / "protected gateway"
            launcher.write_text(
                '#!/bin/sh\n'
                '[ -f gateway-enabled ] || exit 42\n'
                'exec /bin/sleep 30\n'
            )
            launcher.chmod(0o700)

            def tmux(*args):
                return real_run(prefix + list(args), capture_output=True, text=True, check=True).stdout.strip()

            def run(argv, **kwargs):
                return real_run(prefix + argv[1:] if argv[0] == "tmux" else argv, **kwargs)

            def wait_for(read, expected):
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if read() == expected:
                        return
                    time.sleep(0.02)
                self.assertEqual(read(), expected)

            tmux("new-session", "-d", "-s", session, "-c", str(root), "python3", str(worker))
            try:
                pane = tmux("list-panes", "-t", session, "-F", "#{pane_id}")
                wait_for(lambda: watcher._legacy_agy_can_upgrade(
                    tmux("capture-pane", "-p", "-J", "-S", "-", "-t", pane), str(root)), True)
                with patch.object(tg_sessions, "SESSIONS_FILE", str(root / "routes")), \
                        patch.object(watcher, "__file__", str(root / "tg_reply_watcher.py")), \
                        patch.object(watcher.subprocess, "run", side_effect=run), \
                        patch.object(watcher.agy_models, "agy_binary", return_value=str(launcher)):
                    tg_sessions.save_topic(pane, topic)
                    tg_sessions.save_startup(pane, {"session": session})
                    tg_sessions.save_project(pane, str(root))
                    tg_sessions.save_agent(pane, "antigravity")
                    tg_sessions.save_model_settings(pane, "gemini-4-carbon-high", "high")

                    watcher._upgrade_unused_agy_panes()

                    wait_for(lambda: tmux(
                        "display-message", "-p", "-t", pane, "#{pane_dead}:#{pane_dead_status}"
                    ), "1:42")
                    self.assertEqual(tg_sessions.get_pane_by_topic(topic), pane)
                    self.assertEqual(tmux("list-panes", "-t", session, "-F", "#{pane_id}"), pane)
                    startup = tg_sessions._load()["pane_to_startup"][pane]
                    self.assertTrue(startup["native"])
                    with patch.object(watcher, "_native_startup_notice") as notice:
                        watcher._poll_native_agy(pane, startup, topic)
                        self.assertEqual(notice.call_args.args[2], topic)
                        self.assertIn("Топик и терминал сохранены", notice.call_args.args[3])

                    (root / "gateway-enabled").touch()
                    watcher._upgrade_unused_agy_panes()

                    wait_for(lambda: tmux("display-message", "-p", "-t", pane, "#{pane_dead}"), "0")
                    self.assertEqual(tg_sessions.get_pane_by_topic(topic), pane)
                    self.assertEqual(tg_sessions.get_model_settings(pane), ("gemini-4-carbon-high", "high"))
                    self.assertEqual(tmux("show-options", "-pAv", "-t", pane, "remain-on-exit"), "on")
                    startup = tg_sessions._load()["pane_to_startup"][pane]
                    status = {
                        "session": session, "agent_state": "idle", "tool_confirmation_pending": False,
                        "display_name": "Gemini 4 Carbon (High)", "effort": "high",
                    }
                    with patch.object(watcher.tg_agy_status, "native_status", return_value=status), \
                            patch.object(watcher, "_native_startup_notice"):
                        watcher._poll_native_agy(pane, startup, topic)
                    self.assertTrue(tg_sessions._load()["pane_to_startup"][pane]["ready"])
                    self.assertEqual(tmux("show-options", "-pAv", "-t", pane, "remain-on-exit"), "off")
            finally:
                tmux("kill-server")
