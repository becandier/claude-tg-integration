"""Relay a specific live Antigravity command confirmation to its Telegram topic."""

import re
import secrets
import shlex
import time
from pathlib import Path, PurePath

import tg_agy_permission
import tg_sessions

MAP = "pane_to_agy_permission"
STALE = "Запрос уже изменился. Открой актуальную карточку или терминал."
RETRY_SECONDS = 30
MENU_VERSION = 2
DECISIONS = {
    "y": "Разрешить один раз",
    "n": "Отклонить",
    "c": "Всегда в этом разговоре",
    "p": "Всегда на этом Mac",
}
CURRENT_ROWS = (("y", "n"), ("c",), ("p",))
LEGACY_ROWS = (("y", "n"),)
KNOWN_COMMANDS = {
    "git", "make", "rm", "mv", "cp", "curl", "bash", "sh", "zsh", "go", "python3", "python",
    "npm", "npx", "pnpm", "yarn", "bun", "node", "docker", "touch", "mkdir", "chmod", "ls",
    "cat", "head", "tail", "sed", "awk", "find", "grep", "rg", "fd", "jq", "tar", "zip", "unzip",
    "flutter", "dart", "cargo", "rustc", "uv", "pip", "pip3", "pytest", "brew", "gh",
    "xcodebuild", "xcrun", "pod", "fastlane", "adb", "gradle", "mvn", "kubectl", "helm",
    "terraform", "sqlite3", "psql", "redis-cli", "rsync", "launchctl", "lsof", "ps", "kill",
}


def _keyboard(token):
    return {"inline_keyboard": [
        [{"text": DECISIONS[decision], "callback_data": f"agyperm:{decision}:{token}"} for decision in row]
        for row in CURRENT_ROWS
    ]}


def _owner(data, pane, topic):
    startup = data.get("pane_to_startup", {}).get(pane, {})
    status = data.get("pane_to_agy_status", {}).get(pane, {})
    generation = startup.get("status_session") or startup.get("session")
    if (startup.get("native") is not True or not generation or status.get("session") != generation
            or status.get("tool_confirmation_pending") is not True
            or data.get("pane_to_agent", {}).get(pane) != "antigravity"
            or not topic or data.get("pane_to_topic", {}).get(pane) != topic):
        return None
    return {"topic": topic, "session": startup["session"], "generation": generation,
            "conversation": status.get("conversation_id") or ""}


def _observe(data, pane, topic, screen):
    owner = _owner(data, pane, topic)
    if owner:
        surface = screen(pane, data["pane_to_startup"][pane])
        if surface:
            return owner, tg_agy_permission.parse_permission(surface)
    return None, None


def _replace(pane, previous, new):
    """Compare and swap, also checking the independently updated status report."""
    changed = False

    def save(data):
        nonlocal changed
        cards = data.setdefault(MAP, {})
        if cards.get(pane) != previous:
            return
        if new:
            if _owner(data, pane, new["owner"]["topic"]) != new["owner"]:
                return
            cards[pane] = new
        else:
            cards.pop(pane, None)
        changed = True

    tg_sessions._with_lock(save)
    return changed


def _executable(prompt):
    # Raw shell arguments, environment values and the free-form explanation can contain secrets.
    try:
        words = shlex.split(prompt.command)
    except ValueError:
        words = []
    return next((word for word in words if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", word)), "")


def _command_label(executable):
    name = PurePath(executable).name
    if name in KNOWN_COMMANDS:
        return name
    if re.fullmatch(r"[a-zA-Z][a-zA-Z0-9._-]{0,62}\.(sh|py|command)", name):
        return name
    return ""


def _rule_preview(prefix, executable):
    # A permission prefix can itself contain an API token or a password argument.
    # Display executable-only rules; never copy arbitrary shell arguments to Telegram.
    short = prefix.removesuffix("...").removesuffix("…")
    truncated = short != prefix
    label = _command_label(executable)
    if short in KNOWN_COMMANDS and not truncated:
        return prefix
    matches_executable = short and (prefix == executable or truncated and executable.startswith(short))
    if label and matches_executable:
        components = PurePath(executable).parts
        project_dir = Path.home() / "projects"
        if (PurePath(executable).is_relative_to(project_dir) and ".." not in components
                and all(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}", name)
                        for name in PurePath(executable).relative_to(project_dir).parts)):
            return prefix + (" (CLI сократил префикс)" if truncated else "")
        if prefix == label:
            return label
        return f"имя файла {label}, полный префикс виден в терминале"
    return "скрыт, полный префикс виден в терминале"


def _upgrade_keyboard(pane, previous, prompt, edit, now):
    if (previous.get("claimed") or previous.get("menu_version") == MENU_VERSION
            or previous.get("edit_retry_at", 0) > now):
        return
    pending = {**previous, "edit_retry_at": now + RETRY_SECONDS}
    if not _replace(pane, previous, pending):
        return
    text, keyboard = _notice(prompt, previous["token"])
    result = edit(previous["message"], text, reply_markup=keyboard)
    description = str(result.get("description", "")).lower()
    if result.get("ok") or (result.get("error_code") == 400 and "message is not modified" in description):
        delivered = {**previous, "menu_version": MENU_VERSION}
        delivered.pop("edit_retry_at", None)
        _replace(pane, pending, delivered)
    elif result.get("error_code") == 400 and "message to edit not found" in description:
        _replace(pane, pending, None)  # The next poll sends a new card with a fresh token.


def poll(pane, topic, *, screen, send, edit):
    data = tg_sessions._load()
    previous = data.get(MAP, {}).get(pane)
    owner, prompt = _observe(data, pane, topic, screen)
    if not owner:
        if _owner(data, pane, topic):
            return  # The registered CLI is pending, but its live surface is temporarily unavailable.
        if previous and _replace(pane, previous, None):
            _retire(previous, edit)
        return
    fingerprint = prompt.fingerprint if prompt else None
    same = (previous and not previous.get("closed") and previous["owner"] == owner
            and previous["fingerprint"] == fingerprint)
    now = time.time()
    if same:
        if previous.get("message"):
            if prompt:
                _upgrade_keyboard(pane, previous, prompt, edit, now)
            return
        if previous["retry_at"] > now:
            return
        attempts = previous.get("attempts", 1) + 1
        delay = RETRY_SECONDS * 2 ** min(attempts - 1, 4)
        card = {**previous, "attempts": attempts, "retry_at": now + delay}
    else:
        card = {"owner": owner, "fingerprint": fingerprint, "token": secrets.token_hex(12),
                "attempts": 1 if prompt else 0, "retry_at": now + (RETRY_SECONDS if prompt else 3)}
    if not _replace(pane, previous, card):
        return
    if previous and not same:
        _retire(previous, edit)

    if not prompt and not same:
        return  # Give the native UI time to render before reporting an unsupported dialog.
    if prompt:
        text, keyboard = _notice(prompt, card["token"])
    else:
        text, keyboard = "Gemini ждёт разрешения. Этот тип запроса можно подтвердить в терминале.", None
    result = send(text, topic_id=topic, reply_markup=keyboard, max_attempts=1)
    message = result.get("result", {}).get("message_id")
    if result.get("ok") and type(message) is int:
        if not _replace(pane, card, {**card, "message": message, "menu_version": MENU_VERSION}):
            _retire({"message": message}, edit)


def _notice(prompt, token):
    executable = _executable(prompt)
    label = _command_label(executable)
    text = "Gemini запрашивает разрешение на запуск команды."
    if label:
        text += f"\nИсполняемый файл: {label}"
    reason = prompt.reason.lower()
    if re.search(r"\b(runs?|writes?|operates?) outside (the |the current |this )?workspace\b", reason):
        text += "\nКоманда работает за пределами проекта."
    if re.search(r"\b(replaces?( or deletes?)?|deletes?|overwrites?|removes?) (pre-existing|existing) files\b", reason):
        text += "\nВозможна замена или удаление существующих файлов."
    if prompt.session_prefix == prompt.persistent_prefix:
        text += "\nПрефикс команды для обоих правил — " + _rule_preview(prompt.session_prefix, executable)
    else:
        text += "\nПрефикс для этого разговора — " + _rule_preview(prompt.session_prefix, executable)
        text += "\nПрефикс для сохранения на Mac — " + _rule_preview(prompt.persistent_prefix, executable)
    text += "\nПравило «Всегда на этом Mac» сохранится в настройках agy и будет действовать в будущих сессиях."
    return text, _keyboard(token)


def _retire(card, edit):
    if card.get("message") and not card.get("claimed"):
        edit(card["message"], "Запрос Gemini закрыт.", reply_markup={"inline_keyboard": []})


def owns_keyboard(msg, token, bot_id, decision):
    """For a lost sendMessage response, verify Telegram's copy of our own keyboard."""
    sender = msg.get("from", {})
    if (not bot_id or sender.get("is_bot") is not True or str(sender.get("id")) != bot_id
            or msg.get("forward_origin") or msg.get("is_automatic_forward")):
        return False
    rows = msg.get("reply_markup", {}).get("inline_keyboard", [])
    if not isinstance(rows, list) or not all(isinstance(row, list) for row in rows):
        return False
    if not all(isinstance(button, dict) for row in rows for button in row):
        return False
    callbacks = tuple(tuple(button.get("callback_data") for button in row) for row in rows)
    layouts = (CURRENT_ROWS, LEGACY_ROWS) if decision in ("y", "n") else (CURRENT_ROWS,)
    return decision in DECISIONS and any(
        callbacks == tuple(tuple(f"agyperm:{key}:{token}" for key in row) for row in layout)
        for layout in layouts
    )


def choose(pane, topic, message, token, decision, *, screen, send_keys, receipt=False):
    if decision not in DECISIONS or decision in ("c", "p") and not receipt:
        return False, STALE
    data = tg_sessions._load()
    card = data.get(MAP, {}).get(pane, {})
    if (not card or card.get("closed") or card.get("claimed")
            or card["token"] != token or card["owner"]["topic"] != topic):
        return False, STALE
    if card.get("message") != message:
        # A retry may have produced another genuine copy under the same token.
        if not receipt or (card.get("message") and card.get("attempts", 1) == 1):
            return False, STALE

    def current(snapshot):
        owner, prompt = _observe(snapshot, pane, topic, screen)
        if owner == card["owner"] and prompt and prompt.fingerprint == card["fingerprint"]:
            return prompt
        return None

    prompt = current(data)
    if not prompt:
        return False, STALE
    # Reserve the one decision before touching tmux. A watcher restart or duplicate tap
    # must never replay Enter. The terminal remains available if navigation is interrupted.
    claimed = {**card, "message": message, "claimed": True}
    if not _replace(pane, card, claimed):
        return False, STALE
    def retry_navigation():
        if current(tg_sessions._load()) and _replace(pane, claimed, {**card, "message": message}):
            return False, "Не удалось выбрать пункт. Нажми кнопку ещё раз или проверь терминал."
        return None, STALE

    navigation = prompt.keys(decision)[:-1]
    if navigation and not send_keys(pane, *navigation):
        return retry_navigation()
    target = prompt.target(decision)
    for _ in range(12):
        data = tg_sessions._load()
        if data.get(MAP, {}).get(pane) != claimed:
            return None, STALE
        prompt = current(data)
        if not prompt:
            return None, STALE
        if prompt.selected == target:
            if send_keys(pane, "Enter"):
                return True, f"Отправлен выбор «{DECISIONS[decision]}»."
            return None, "Отправка выбора не подтверждена. Проверь терминал."
        if not navigation:
            break
        time.sleep(0.04)
    return retry_navigation()
