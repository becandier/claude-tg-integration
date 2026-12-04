"""Recognize the active Antigravity command approval menu in a tmux pane."""

from dataclasses import dataclass, field
import hashlib
import json
import re
import unicodedata


_SGR = re.compile(r"\x1b\[[0-9;:]*m")
_REQUEST = "Requesting permission for:"
_QUESTION = "Run this command?"
_FOOTER = "↑/↓ Navigate · tab Amend · ctrl+g edit/expand command"
_OPTION = re.compile(r"^\s*(>?)\s*(\d+)\.\s+(.+)$")
_SESSION_ALLOW = "Yes, and always allow in this conversation for commands that start with "
_PERSIST_ALLOW = "Yes, and always allow for commands that start with "


@dataclass(frozen=True)
class PermissionPrompt:
    fingerprint: str
    command: str = field(repr=False)
    reason: str = field(repr=False)
    selected: int

    def target(self, allow: bool) -> int:
        if type(allow) is not bool:
            raise ValueError("A permission decision must be a boolean")
        return 1 if allow else 4

    def keys(self, allow: bool) -> tuple[str, ...]:
        """Navigate from the observed selection; the caller rechecks before Enter."""
        delta = self.target(allow) - self.selected
        return ("Down" if delta > 0 else "Up",) * abs(delta) + ("Enter",)


def _options(rows):
    labels = []
    selected = []
    for row in rows:
        option = _OPTION.fullmatch(row)
        if option:
            marker, number, label = option.groups()
            if number != str(len(labels) + 1):
                return None
            if marker:
                selected.append(len(labels) + 1)
            labels.append(label)
        elif row.strip() and labels:
            # agy can wrap a long rule prefix or its persistence label.
            labels[-1] += " " + row.strip()
        else:
            return None

    if len(labels) != 4 or len(selected) != 1:
        return None
    if labels[0] != "Yes, run command" or labels[3] != "No, cancel":
        return None
    session_rule = re.fullmatch(re.escape(_SESSION_ALLOW) + r"'(.+)'", labels[1])
    persistent_rule = re.fullmatch(re.escape(_PERSIST_ALLOW) + r"'(.+)' \(Persist to settings\.json\)", labels[2])
    if not session_rule or not persistent_rule:
        return None
    return selected[0], labels


def _footer(rows):
    matches = []
    for start, row in enumerate(rows):
        if not row.strip().startswith("↑/↓"):
            continue
        text = ""
        for end in range(start, min(start + 5, len(rows))):
            if not rows[end].strip():
                break
            text = (text + " " + rows[end].strip()).strip()
            if text == _FOOTER:
                matches.append((start, end))
                break
            if not _FOOTER.startswith(text):
                break
    return matches[0] if len(matches) == 1 else None


def parse_permission(screen: str) -> PermissionPrompt | None:
    """Parse a complete native command prompt; callers also verify the CLI's pending status."""
    if not isinstance(screen, str):
        return None
    # tmux capture -e emits SGR for styling. Other terminal/control sequences in
    # a request cannot be shown unambiguously to a remote approver.
    rows = [row.rstrip(" ") for row in _SGR.sub("", screen).split("\n")]
    while rows and not rows[-1]:
        rows.pop()
    span = _footer(rows)
    if span is None:
        return None
    footer, footer_end = span
    # The only row below the keyboard hint in agy 1.5.24 is its status line.
    tail = rows[footer_end + 1:]
    if tail and (len(tail) != 1 or " · " not in tail[0] or tail[0].lstrip().startswith((">", "❯", "›"))):
        return None

    reasons = [i for i, row in enumerate(rows[:footer]) if row.startswith("Reason: ")]
    requests = [i for i, row in enumerate(rows[:footer]) if row == _REQUEST]
    questions = [i for i, row in enumerate(rows[:footer]) if row == _QUESTION]
    if len(requests) != 1 or len(questions) != 1:
        return None
    request, question = requests[0], questions[0]
    if not request < question < footer:
        return None

    # An explicit permissions.ask rule opens the same picker with no Reason.
    # Require the preceding native Command header in this variant so a clipped
    # or partial reasoned prompt cannot acquire a different identity.
    bare_request = (request >= 3 and rows[request - 3] == "Command"
                    and re.fullmatch(r"─{3,}", rows[request - 2]) and not rows[request - 1])
    reason = ""
    if bare_request:
        start = request - 3
    else:
        if len(reasons) != 1 or reasons[0] >= request:
            return None
        start = reasons[0]
        reason_lines = rows[start:request]
        reason_lines[0] = reason_lines[0][len("Reason: "):]
        reason = " ".join(line.strip() for line in reason_lines).strip()
        if not reason:
            return None
    if any(unicodedata.category(char) in {"Cc", "Cf"} for row in rows[start:footer + 1] for char in row):
        return None

    command_lines = rows[request + 1:question]
    while command_lines and not command_lines[-1]:
        command_lines.pop()
    if not command_lines or not command_lines[0].startswith("  "):
        return None
    # Retain significant internal whitespace and line boundaries. A resize that
    # reflows a command invalidates the old decision instead of guessing its meaning.
    command = "\n".join(command_lines).lstrip(" ")
    option_rows = rows[question + 1:footer]
    while option_rows and not option_rows[-1]:
        option_rows.pop()
    options = _options(option_rows)
    if not command or not options:
        return None
    selected, labels = options
    encoded = json.dumps([reason, command, labels], ensure_ascii=False).encode()
    return PermissionPrompt(hashlib.sha256(encoded).hexdigest(), command, reason, selected)
