import io
import os
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

import tg_reply_watcher as watcher


class ExtractMediaTests(unittest.TestCase):
    def test_photo_takes_largest_size(self):
        msg = {"photo": [
            {"file_id": "small", "file_size": 100},
            {"file_id": "big", "file_size": 900},
        ]}
        file_id, name, size, label = watcher.extract_media(msg, 7)
        self.assertEqual(file_id, "big")
        self.assertEqual(name, "photo_7.jpg")
        self.assertEqual(size, 900)
        self.assertEqual(label, "Фото")

    def test_video_sent_as_video_is_accepted(self):
        msg = {"video": {
            "file_id": "vid", "mime_type": "video/mp4", "file_size": 5_000_000,
        }}
        file_id, name, size, label = watcher.extract_media(msg, 11)
        self.assertEqual(file_id, "vid")
        self.assertEqual(name, "video_11.mp4")
        self.assertEqual(size, 5_000_000)
        self.assertEqual(label, "Видео")

    def test_video_note_and_animation_and_audio(self):
        for kind, expected_label in (
            ("video_note", "Видеокружок"),
            ("animation", "GIF"),
            ("audio", "Аудио"),
        ):
            with self.subTest(kind=kind):
                file_id, name, _, label = watcher.extract_media(
                    {kind: {"file_id": "x"}}, 3
                )
                self.assertEqual(file_id, "x")
                self.assertEqual(label, expected_label)
                self.assertTrue(name.startswith(f"{kind}_3."))

    def test_document_keeps_original_name(self):
        msg = {"document": {"file_id": "doc", "file_name": "отчёт v2.pdf"}}
        file_id, name, _, label = watcher.extract_media(msg, 1)
        self.assertEqual(file_id, "doc")
        self.assertEqual(name, "отчёт_v2.pdf")
        self.assertEqual(label, "отчёт_v2.pdf")

    def test_document_name_cannot_escape_media_dir(self):
        msg = {"document": {"file_id": "doc", "file_name": "../../../etc/passwd"}}
        _, name, _, _ = watcher.extract_media(msg, 1)
        self.assertEqual(name, "passwd")

    def test_document_without_name_uses_mime_extension(self):
        msg = {"document": {"file_id": "doc", "mime_type": "video/mp4"}}
        _, name, _, _ = watcher.extract_media(msg, 42)
        self.assertEqual(name, "document_42.mp4")

    def test_sticker_and_plain_text_are_not_media(self):
        self.assertEqual(
            watcher.extract_media({"text": "привет"}, 1), (None, None, None, None)
        )
        self.assertEqual(
            watcher.extract_media({"sticker": {"file_id": "s"}}, 1),
            (None, None, None, None),
        )


class DownloadLimitTests(unittest.TestCase):
    def test_limit_matches_bot_api(self):
        self.assertEqual(watcher.TG_DOWNLOAD_LIMIT, 20 * 1024 * 1024)

    def test_oversized_video_is_detected_before_download(self):
        _, _, size, _ = watcher.extract_media(
            {"video": {"file_id": "v", "file_size": 48 * 1024 * 1024}}, 1
        )
        self.assertGreater(size, watcher.TG_DOWNLOAD_LIMIT)


class TgDownloadRetryTests(unittest.TestCase):
    def test_retries_transient_network_errors_and_writes_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "voice.oga")
            calls = [
                urllib.error.URLError(ConnectionResetError(54, "Connection reset by peer")),
                TimeoutError("The handshake operation timed out"),
                io.BytesIO(b"ogg-audio-bytes"),
            ]
            with patch.object(watcher, "tg_api", return_value={"ok": True, "result": {"file_path": "voice/a.oga"}}), \
                    patch.object(watcher.urllib.request, "urlopen", side_effect=calls) as urlopen, \
                    patch.object(watcher.time, "sleep") as sleep:
                ok = watcher.tg_download_file("fid-1", dest)
            self.assertTrue(ok)
            self.assertEqual(urlopen.call_count, 3)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2])
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), b"ogg-audio-bytes")
            self.assertFalse(os.path.exists(f"{dest}.part"))

    def test_does_not_retry_4xx_http_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "voice.oga")
            err = urllib.error.HTTPError("https://api.telegram.org", 404, "Not Found", {}, io.BytesIO(b""))
            self.addCleanup(err.close)
            with patch.object(watcher, "tg_api", return_value={"ok": True, "result": {"file_path": "voice/missing.oga"}}), \
                    patch.object(watcher.urllib.request, "urlopen", side_effect=err) as urlopen, \
                    patch.object(watcher.time, "sleep") as sleep:
                ok = watcher.tg_download_file("fid-404", dest)
            self.assertFalse(ok)
            self.assertEqual(urlopen.call_count, 1)
            sleep.assert_not_called()
            self.assertFalse(os.path.exists(dest))
            self.assertFalse(os.path.exists(f"{dest}.part"))

    def test_gives_up_after_max_attempts_and_cleans_part_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "voice.oga")
            with patch.object(watcher, "tg_api", return_value={"ok": True, "result": {"file_path": "voice/fail.oga"}}), \
                    patch.object(watcher.urllib.request, "urlopen", side_effect=TimeoutError("timeout")) as urlopen, \
                    patch.object(watcher.time, "sleep") as sleep:
                ok = watcher.tg_download_file("fid-fail", dest, max_attempts=4)
            self.assertFalse(ok)
            self.assertEqual(urlopen.call_count, 4)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2, 4])
            self.assertFalse(os.path.exists(dest))
            self.assertFalse(os.path.exists(f"{dest}.part"))

    def test_safe_download_error_redacts_bot_token(self):
        with patch.object(watcher, "BOT_TOKEN", "123456:SECRET_TOKEN"):
            msg = watcher._safe_download_error(Exception("failed https://api.telegram.org/file/bot123456:SECRET_TOKEN/a"))
        self.assertNotIn("SECRET_TOKEN", msg)
        self.assertIn("***", msg)


class VoiceFailureNotificationTests(unittest.TestCase):
    def test_sync_voice_failure_reacts_and_notifies_topic(self):
        update = {
            "message": {
                "chat": {"id": int(watcher.CHAT_ID)},
                "from": {"id": int(watcher.USER_ID)},
                "message_id": 50050,
                "message_thread_id": 48056,
                "voice": {"file_id": "voice-1"},
            }
        }
        with patch.object(watcher, "transcribe_voice", return_value=None), \
                patch.object(watcher, "tg_react") as react, \
                patch.object(watcher, "tg_send") as send, \
                patch.object(watcher, "_deliver_incoming_message") as deliver:
            watcher._process_update(update, async_heavy=False)
        deliver.assert_not_called()
        self.assertEqual(react.call_args_list[0].args, (50050, watcher.REACTION_VOICE))
        self.assertEqual(react.call_args_list[1].args, (50050, watcher.REACTION_REJECTED))
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["topic_id"], 48056)
        self.assertEqual(send.call_args.kwargs["reply_to"], 50050)

    def test_async_voice_failure_reacts_and_notifies_topic(self):
        update = {
            "message": {
                "chat": {"id": int(watcher.CHAT_ID)},
                "from": {"id": int(watcher.USER_ID)},
                "message_id": 50051,
                "message_thread_id": 48056,
                "voice": {"file_id": "voice-2"},
            }
        }
        submitted = []
        with patch.object(watcher, "transcribe_voice", return_value=None), \
                patch.object(watcher, "tg_react") as react, \
                patch.object(watcher, "tg_send") as send, \
                patch.object(watcher, "_deliver_incoming_message") as deliver, \
                patch.object(watcher._bg_pool, "submit", side_effect=lambda fn: submitted.append(fn)):
            watcher._process_update(update, async_heavy=True)
            self.assertEqual(len(submitted), 1)
            submitted[0]()
        deliver.assert_not_called()
        self.assertEqual(react.call_args_list[0].args, (50051, watcher.REACTION_VOICE))
        self.assertEqual(react.call_args_list[1].args, (50051, watcher.REACTION_REJECTED))
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["topic_id"], 48056)
        self.assertEqual(send.call_args.kwargs["reply_to"], 50051)


if __name__ == "__main__":
    unittest.main()
