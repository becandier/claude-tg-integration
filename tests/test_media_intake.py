import io
import json
import os
import subprocess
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


class VoiceTranscriptEchoTests(unittest.TestCase):
    def test_sync_voice_success_echoes_transcript_silently_before_delivery(self):
        update = {
            "message": {
                "chat": {"id": int(watcher.CHAT_ID)},
                "from": {"id": int(watcher.USER_ID)},
                "message_id": 50060,
                "message_thread_id": 48056,
                "voice": {"file_id": "voice-ok"},
            }
        }
        events = []
        transcript = watcher.VoiceTranscript("проверь файл номер 2", provider="elevenlabs", fell_back=False)
        with patch.object(watcher, "transcribe_voice", return_value=transcript), \
                patch.object(watcher, "tg_react"), \
                patch.object(watcher, "tg_send", side_effect=lambda *a, **kw: events.append(("send", a, kw))) as send, \
                patch.object(watcher, "_deliver_incoming_message", side_effect=lambda *a, **kw: events.append(("deliver", a, kw))) as deliver:
            watcher._process_update(update, async_heavy=False)
        self.assertEqual([e[0] for e in events], ["send", "deliver"])
        send.assert_called_once_with(
            "🎙 проверь файл номер 2",
            topic_id=48056,
            reply_to=50060,
            silent=True,
        )
        deliver.assert_called_once()
        self.assertEqual(deliver.call_args.args[1], "проверь файл номер 2")

    def test_async_voice_fallback_marks_whisper_and_continues_if_echo_fails(self):
        update = {
            "message": {
                "chat": {"id": int(watcher.CHAT_ID)},
                "from": {"id": int(watcher.USER_ID)},
                "message_id": 50061,
                "message_thread_id": 48056,
                "voice": {"file_id": "voice-fb"},
            }
        }
        submitted = []
        transcript = watcher.VoiceTranscript("тест фоллбека", provider="whisper", fell_back=True)
        with patch.object(watcher, "transcribe_voice", return_value=transcript), \
                patch.object(watcher, "tg_react"), \
                patch.object(watcher, "tg_send", side_effect=RuntimeError("tg blip")) as send, \
                patch.object(watcher, "_deliver_incoming_message") as deliver, \
                patch.object(watcher._bg_pool, "submit", side_effect=lambda fn: submitted.append(fn)):
            watcher._process_update(update, async_heavy=True)
            submitted[0]()
        send.assert_called_once_with(
            "🎙 (Whisper) тест фоллбека",
            topic_id=48056,
            reply_to=50061,
            silent=True,
        )
        deliver.assert_called_once()
        self.assertEqual(deliver.call_args.args[1], "тест фоллбека")


class VoiceTranscriptionProviderTests(unittest.TestCase):
    def _fake_download(self, _file_id, dest_path):
        with open(dest_path, "wb") as f:
            f.write(b"OggS-fake-audio")
        return True

    def test_uses_elevenlabs_first_without_running_whisper_or_needing_local_model(self):
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["key"] = req.get_header("Xi-api-key")
            captured["content_type"] = req.get_header("Content-type")
            captured["body"] = req.data
            captured["timeout"] = timeout
            return io.BytesIO(json.dumps({"text": "Привет из ElevenLabs"}).encode("utf-8"))

        with patch.object(watcher, "ELEVENLABS_API_KEY", "sk_test_secret_123"), \
                patch.object(watcher, "ELEVENLABS_STT_MODEL", "scribe_v2"), \
                patch.object(watcher, "ELEVENLABS_STT_LANGUAGE", "ru"), \
                patch.object(watcher, "WHISPER_MODEL", "/nonexistent/model.bin"), \
                patch.object(watcher, "tg_download_file", side_effect=self._fake_download), \
                patch.object(watcher.urllib.request, "urlopen", side_effect=fake_urlopen), \
                patch.object(watcher.subprocess, "run") as sub_run:
            result = watcher.transcribe_voice("fid-el")

        self.assertEqual(result, "Привет из ElevenLabs")
        self.assertEqual(result.provider, "elevenlabs")
        self.assertFalse(result.fell_back)
        self.assertEqual(captured["url"], watcher.ELEVENLABS_STT_URL)
        self.assertEqual(captured["key"], "sk_test_secret_123")
        self.assertIn("multipart/form-data; boundary=", captured["content_type"])
        self.assertIn(b'name="model_id"\r\n\r\nscribe_v2', captured["body"])
        self.assertIn(b'name="language_code"\r\n\r\nru', captured["body"])
        self.assertIn(b'name="tag_audio_events"\r\n\r\nfalse', captured["body"])
        self.assertIn(b"OggS-fake-audio", captured["body"])
        sub_run.assert_not_called()

    def test_falls_back_to_whisper_when_elevenlabs_errors(self):
        with tempfile.NamedTemporaryFile() as model_file:
            err = urllib.error.HTTPError(
                watcher.ELEVENLABS_STT_URL, 503, "Service Unavailable", {}, io.BytesIO(b"upstream down")
            )
            self.addCleanup(err.close)
            sub_results = [
                subprocess.CompletedProcess(["ffmpeg"], 0, stdout="", stderr=""),
                subprocess.CompletedProcess(["whisper-cli"], 0, stdout="  текст из виспера \n", stderr=""),
            ]
            with patch.object(watcher, "ELEVENLABS_API_KEY", "sk_test_secret_123"), \
                    patch.object(watcher, "WHISPER_MODEL", model_file.name), \
                    patch.object(watcher, "tg_download_file", side_effect=self._fake_download), \
                    patch.object(watcher.urllib.request, "urlopen", side_effect=err), \
                    patch.object(watcher.subprocess, "run", side_effect=sub_results) as sub_run:
                result = watcher.transcribe_voice("fid-fb")

        self.assertEqual(result, "текст из виспера")
        self.assertEqual(result.provider, "whisper")
        self.assertTrue(result.fell_back)
        self.assertEqual(sub_run.call_count, 2)

    def test_uses_whisper_directly_when_elevenlabs_key_not_set(self):
        with tempfile.NamedTemporaryFile() as model_file:
            sub_results = [
                subprocess.CompletedProcess(["ffmpeg"], 0, stdout="", stderr=""),
                subprocess.CompletedProcess(["whisper-cli"], 0, stdout="локальный whisper", stderr=""),
            ]
            with patch.object(watcher, "ELEVENLABS_API_KEY", ""), \
                    patch.object(watcher, "WHISPER_MODEL", model_file.name), \
                    patch.object(watcher, "tg_download_file", side_effect=self._fake_download), \
                    patch.object(watcher.urllib.request, "urlopen") as urlopen, \
                    patch.object(watcher.subprocess, "run", side_effect=sub_results):
                result = watcher.transcribe_voice("fid-local")

        self.assertEqual(result, "локальный whisper")
        self.assertEqual(result.provider, "whisper")
        self.assertFalse(result.fell_back)
        urlopen.assert_not_called()

    def test_safe_error_redacts_elevenlabs_key(self):
        with patch.object(watcher, "ELEVENLABS_API_KEY", "sk_super_secret_el"):
            msg = watcher._safe_download_error(Exception("key=sk_super_secret_el rejected"))
        self.assertNotIn("sk_super_secret_el", msg)
        self.assertIn("***", msg)


if __name__ == "__main__":
    unittest.main()
