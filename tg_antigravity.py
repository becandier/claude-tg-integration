#!/usr/bin/env python3
"""Run queued Telegram prompts in the Antigravity tmux pane."""

import json
import os
import signal
import subprocess
import sys
import time

import tg_resume
import tg_sessions
from agy_models import agy_binary
from tg_output import telegram_parts


POLL_INTERVAL = 0.5
AGENT = "antigravity"
LABEL = "Antigravity"


class WorkerStopped(Exception):
    """The tmux pane is closing or its session mapping has changed."""


def pane_topic(data, pane_id, session_name):
    registration = data.get("pane_to_startup", {}).get(pane_id, {})
    if (
        registration.get("session") == session_name
        and data.get("pane_to_agent", {}).get(pane_id) == AGENT
    ):
        return data.get("pane_to_topic", {}).get(pane_id)


def owns_turn(data, pane_id, session_name, topic_id, conversation_id):
    return (
        pane_topic(data, pane_id, session_name) == topic_id
        and data.get("pane_to_session_id", {}).get(pane_id, "") == conversation_id
    )


def remember_conversation(pane_id, session_name, topic_id, previous_id, conversation_id):
    def save(data):
        if owns_turn(data, pane_id, session_name, topic_id, previous_id):
            data.setdefault("pane_to_session_id", {})[pane_id] = conversation_id
    tg_sessions._with_lock(save)


def log(message):
    # CLI output and prompts may contain terminal control sequences.
    safe = "".join(
        char for char in message
        if char in "\n\t" or (ord(char) >= 32 and not 127 <= ord(char) <= 159)
    )
    print(safe, flush=True)


def stop_process(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.communicate(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def run_cli(prompt, model, effort, conversation_id, still_current):
    binary = agy_binary()
    if not binary:
        raise FileNotFoundError("agy")
    argv = [binary, "-p", prompt, "--output-format", "json"]
    if conversation_id:
        argv.extend(("--conversation", conversation_id))
    if model:
        argv.extend(("--model", model))
    if effort:
        argv.extend(("--effort", effort))

    with subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True,
        encoding="utf-8", errors="replace",
    ) as process:
        try:
            while still_current():
                try:
                    stdout, stderr = process.communicate(timeout=POLL_INTERVAL)
                    return process.returncode, stdout, stderr
                except subprocess.TimeoutExpired:
                    continue
            raise WorkerStopped
        except BaseException:
            stop_process(process)
            raise


def parse_result(returncode, stdout, stderr):
    if stderr.strip():
        log(stderr.strip())
    try:
        result = json.loads(stdout)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        if any(phrase in stderr.lower() for phrase in ("authentication required", "not authenticated", "login required")):
            return "", "❌ Antigravity: запусти agy в терминале Mac, войди в Google и повтори сообщение."
        detail = f"CLI завершился с кодом {returncode}" if returncode else "CLI вернул некорректный JSON"
        return "", f"❌ {LABEL}: {detail}. Подробности в терминале."

    conversation_id = result.get("conversation_id")
    if not isinstance(conversation_id, str):
        conversation_id = ""
    if not returncode and result.get("status") == "SUCCESS":
        response = result.get("response")
        if isinstance(response, str) and response.strip():
            return conversation_id, response.strip()
        return conversation_id, f"⚠️ {LABEL}: CLI завершился без текста ответа."

    error = result.get("error")
    if not isinstance(error, str) or not error.strip():
        status = result.get("status")
        detail = status if isinstance(status, str) and status else str(returncode)
        error = f"Не удалось выполнить запрос ({detail}). Подробности в терминале."
    return conversation_id, f"❌ {LABEL}: {error.strip()}"


def handle_turn(pane_id, session_name, topic_id, item, send):
    conversation_id = tg_sessions.get_session_id(pane_id)
    model, effort = tg_sessions.get_model_settings(pane_id)
    message_id = item["message_id"]

    def still_current():
        return owns_turn(tg_sessions._load(), pane_id, session_name, topic_id, conversation_id)

    if not still_current():
        raise WorkerStopped

    # A CLI turn can edit the project. Remove the queue item before launch so an
    # interrupted worker cannot replay an already-started prompt.
    tg_sessions.ack_message(pane_id, message_id)
    if not still_current():
        raise WorkerStopped

    log(f"\n[{LABEL}] Telegram #{message_id}\n{item['text']}")
    next_id = ""
    try:
        next_id, response = parse_result(*run_cli(
            item["text"], model, effort, conversation_id, still_current,
        ))
    except (OSError, ValueError) as error:
        log(str(error))
        response = f"❌ {LABEL}: не удалось запустить agy. Подробности в терминале."

    if not still_current():
        raise WorkerStopped
    if next_id and conversation_id and next_id != conversation_id:
        response = f"❌ {LABEL}: CLI вернул другой идентификатор сессии."
    elif next_id and not conversation_id:
        remember_conversation(pane_id, session_name, topic_id, conversation_id, next_id)
        conversation_id = next_id
        data = tg_sessions._load()
        if not owns_turn(data, pane_id, session_name, topic_id, conversation_id):
            raise WorkerStopped
        try:
            tg_resume.refresh_pane(data, pane_id, session_name)
        except OSError as error:
            log(f"[{LABEL}] Не удалось сохранить снимок сессии: {error}")

    log(response)
    for chunk, parse_mode, fallback in telegram_parts(response):
        if not still_current():
            raise WorkerStopped
        result = send(chunk, topic_id=topic_id, reply_to=message_id, parse_mode=parse_mode)
        if (
            parse_mode and result.get("error_code") == 400
            and "can't parse entities" in result.get("description", "").lower()
        ):
            if not still_current():
                raise WorkerStopped
            result = send(fallback, topic_id=topic_id, reply_to=message_id, parse_mode=None)
        if not result.get("ok"):
            log(f"[{LABEL}] Не удалось отправить ответ в Telegram.")
            break
        if not still_current():
            raise WorkerStopped
        if reply_id := result.get("result", {}).get("message_id"):
            tg_sessions.save_route(reply_id, pane_id)


def worker_loop(pane_id, session_name, send):
    topic_id = None
    while True:
        current_topic = pane_topic(tg_sessions._load(), pane_id, session_name)
        if topic_id and topic_id != current_topic:
            return
        if current_topic:
            topic_id = current_topic
            pending = tg_sessions.pending_messages(pane_id)
            if pending:
                handle_turn(pane_id, session_name, topic_id, pending[0], send)
                continue
        time.sleep(POLL_INTERVAL)


def stop_worker(_signum, _frame):
    raise WorkerStopped


def main():
    pane_id = os.environ.get("TMUX_PANE")
    if not pane_id:
        sys.exit(f"{LABEL} Telegram worker requires a tmux pane.")

    for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, stop_worker)
    try:
        from tg_reply_watcher import tg_send
        session_name = subprocess.check_output(
            ["tmux", "display-message", "-t", pane_id, "-p", "#{session_name}"],
            text=True,
        ).strip()
        if not session_name:
            return
        log(f"[{LABEL}] Ожидаю сообщения из Telegram. Проект: {os.getcwd()}")
        worker_loop(pane_id, session_name, tg_send)
    except WorkerStopped:
        pass


if __name__ == "__main__":
    main()
