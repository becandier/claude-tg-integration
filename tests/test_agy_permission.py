import unittest

from tg_agy_permission import parse_permission


MENU = """History
──────────────────────────────

Reason: The script is outside the workspace
and changes files there.
Requesting permission for:
   env JOBS=4 /path/to/check.sh

Run this command?
> 1. Yes, run command
  2. Yes, and always allow in this conversation for commands that start with '/path/to/check.sh'
  3. Yes, and always allow for commands that start with '/path/to/check.sh' (Persist to settings.json)
  4. No, cancel

  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command
project     branch · Gemini 4 Carbon · high

"""


class CommandPermissionTests(unittest.TestCase):
    def test_native_command_menu(self):
        prompt = parse_permission(MENU)
        self.assertIsNotNone(prompt)
        self.assertEqual(prompt.reason, "The script is outside the workspace and changes files there.")
        self.assertEqual(prompt.command, "env JOBS=4 /path/to/check.sh")
        self.assertEqual(prompt.keys("y"), ("Enter",))
        self.assertEqual(prompt.keys("c"), ("Down", "Enter"))
        self.assertEqual(prompt.keys("p"), ("Down", "Down", "Enter"))
        self.assertEqual(prompt.keys("n"), ("Down", "Down", "Down", "Enter"))
        self.assertNotIn(prompt.command, repr(prompt))
        for invalid in ("allow", "", 0, True, None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                prompt.keys(invalid)

    def test_scopes_use_each_native_option_and_preserve_visible_truncation(self):
        screen = MENU.replace("'/path/to/check.sh'", "'/very/long/session/pr...'", 1)
        screen = screen.replace("'/path/to/check.sh'", "'/another/long/\n    persistent/pr…'")
        prompt = parse_permission(screen)
        self.assertEqual(prompt.session_prefix, "/very/long/session/pr...")
        self.assertEqual(prompt.persistent_prefix, "/another/long/\npersistent/pr…")
        self.assertNotIn(prompt.session_prefix, repr(prompt))
        self.assertNotIn(prompt.persistent_prefix, repr(prompt))
        for scope in ("session", "persistent"):
            self.assertNotEqual(prompt.fingerprint, parse_permission(screen.replace(scope, "other")).fingerprint)

    def test_explicit_ask_without_reason_binds_only_the_visible_native_command(self):
        bare = ("● Ran (touch elsewhere) (ctrl+o to expand)\n\nCommand\n" + "─" * 60 + "\n\n"
                + MENU[MENU.index("Requesting permission for:"):]).replace(
                    "env JOBS=4 /path/to/check.sh", "touch /tmp/test-sentinel")
        prompt = parse_permission(bare)
        self.assertIsNotNone(prompt)
        self.assertEqual(prompt.reason, "")
        self.assertEqual(prompt.command, "touch /tmp/test-sentinel")
        self.assertEqual(prompt.keys("n"), ("Down", "Down", "Down", "Enter"))
        self.assertEqual(parse_permission(bare.replace("touch elsewhere", "touch other")).fingerprint,
                         prompt.fingerprint)
        self.assertNotEqual(parse_permission(bare.replace("touch /tmp/test-sentinel", "touch elsewhere")).fingerprint,
                            prompt.fingerprint)
        self.assertNotEqual(parse_permission(bare.replace("Requesting permission for:",
                                                         "Reason: Cross-project edit\nRequesting permission for:")).fingerprint,
                            prompt.fingerprint)
        for incomplete in (bare.replace("Command\n", ""), bare.replace("─" * 60, ""),
                           bare.replace("   touch /tmp/test-sentinel", ""), bare.replace("Requesting permission for:", "")):
            with self.subTest(screen=incomplete):
                self.assertIsNone(parse_permission(incomplete))

    def test_highlight_and_native_styling_do_not_change_identity(self):
        moved = MENU.replace("> 1.", "  1.").replace("  3.", "> 3.")
        styled = moved.replace("> 3.", "\x1b[94m> 3.").replace("(Persist to settings.json)", "(Persist to settings.json)\x1b[39m")
        prompt = parse_permission(styled)
        self.assertEqual(prompt.fingerprint, parse_permission(MENU).fingerprint)
        self.assertEqual(prompt.keys("y"), ("Up", "Up", "Enter"))
        self.assertEqual(prompt.keys("c"), ("Up", "Enter"))
        self.assertEqual(prompt.keys("p"), ("Enter",))
        self.assertEqual(prompt.keys("n"), ("Down", "Enter"))

    def test_command_reason_and_rule_changes_invalidate_buttons(self):
        old = parse_permission(MENU)
        for changed in (
            MENU.replace("JOBS=4", "JOBS=6"),
            MENU.replace("env JOBS", "env  JOBS"),
            MENU.replace("changes files", "removes files"),
            MENU.replace("'/path/to/check.sh'", "'/path/to/another.sh'"),
        ):
            with self.subTest(screen=changed):
                self.assertNotEqual(parse_permission(changed).fingerprint, old.fingerprint)

    def test_wraps_in_confirmation_options_and_command(self):
        wrapped = MENU.replace("in this conversation", "in this\n    conversation")
        wrapped = wrapped.replace("Yes, run command", "Yes, run\n    command").replace("No, cancel", "No,\n    cancel")
        wrapped = wrapped.replace("(Persist to settings.json)", "(Persist to\n    settings.json)")
        wrapped = wrapped.replace("· ctrl+g edit/expand command", "· ctrl+g\n    edit/expand command")
        self.assertEqual(parse_permission(wrapped).fingerprint, parse_permission(MENU).fingerprint)
        multiline = MENU.replace("/path/to/check.sh\n", "/path/to/check.sh &&\n   /path/to/next.sh\n", 1)
        self.assertEqual(parse_permission(multiline).command, "env JOBS=4 /path/to/check.sh &&\n   /path/to/next.sh")

    def test_history_incomplete_or_ambiguous_render_cannot_accept(self):
        for changed in (
            MENU + "> an editable prompt",
            MENU + "\nType / to see available commands",
            MENU + MENU,
            MENU.replace("Requesting permission for:", "Requesting permission for:\nRequesting permission for:"),
            MENU.replace("Run this command?", "Run this command?\nRun this command?"),
            MENU.replace("> 1.", "  1."),
            MENU.replace("  4.", "> 4."),
            MENU.replace("  2.", "  1."),
            MENU.replace("  3.", "  6."),
            MENU.replace("  4. No, cancel", ""),
            MENU.replace("Yes, run command", "Always allow commands"),
            MENU.replace("No, cancel", "Yes, cancel"),
            MENU.replace("JOBS=4", "JOBS=\u202e4"),
            MENU.replace("JOBS=4", "JOBS=\x1b]0;title\x074"),
            MENU[:MENU.index("  ↑/↓ Navigate")],
        ):
            with self.subTest(screen=changed):
                self.assertIsNone(parse_permission(changed))
