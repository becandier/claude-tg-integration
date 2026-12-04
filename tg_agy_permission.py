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
_TARGETS = {"y": 1, "c": 2, "p": 3, "n": 4}


@dataclass(frozen=True)
class PermissionPrompt:
    fingerprint: str
    command: str = field(repr=False)
    reason: str = field(repr=False)
    selected: int
    session_prefix: str = field(repr=False)
    persistent_prefix: str = field(repr=False)

    def target(self, decision: str) -> int:
        if not isinstance(decision, str) or decision not in _TARGETS:
            raise ValueError("Unknown permission decision")
        return _TARGETS[decision]

    def keys(self, decision: str) -> tuple[str, ...]:
        """Navigate from the observed selection; the caller rechecks before Enter."""
        delta = self.target(decision) - self.selected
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
            labels[-1] += "\n" + row.strip()
        else:
            return None

    if len(labels) != 4 or len(selected) != 1:
        return None
    # Keep the existing normalized labels for matching and fingerprinting. For
    # display retain any line breaks and truncation inside each quoted prefix.
    normalized = [label.replace("\n", " ") for label in labels]
    if normalized[0] != "Yes, run command" or normalized[3] != "No, cancel":
        return None
    session_rule = re.fullmatch(re.escape(_SESSION_ALLOW) + r"'(.+)'", normalized[1])
    persistent_rule = re.fullmatch(re.escape(_PERSIST_ALLOW) + r"'(.+)' \(Persist to settings\.json\)", normalized[2])
    if not session_rule or not persistent_rule:
        return None
    session_prefix = labels[1][session_rule.start(1):session_rule.end(1)]
    persistent_prefix = labels[2][persistent_rule.start(1):persistent_rule.end(1)]
    return selected[0], normalized, session_prefix, persistent_prefix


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
    selected, labels, session_prefix, persistent_prefix = options
    encoded = json.dumps([reason, command, labels], ensure_ascii=False).encode()
    return PermissionPrompt(hashlib.sha256(encoded).hexdigest(), command, reason, selected,
                            session_prefix, persistent_prefix)
