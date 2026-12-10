import asyncio
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from config import get_proxy_url, is_voice_enabled


class TestProxyAndVoiceConfig(unittest.TestCase):
    def test_get_proxy_url_reads_standard_env_vars(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(get_proxy_url())

        with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:8080"}, clear=True):
            self.assertEqual(get_proxy_url(), "http://127.0.0.1:8080")

        with patch.dict(
            os.environ,
            {
                "HTTP_PROXY": "http://127.0.0.1:8080",
                "https_proxy": "http://proxy.internal:3128",
            },
            clear=True,
        ):
            self.assertEqual(get_proxy_url(), "http://proxy.internal:3128")

    def test_is_voice_enabled_toggle(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(is_voice_enabled())
        with patch.dict(os.environ, {"ENABLE_VOICE": "false"}, clear=True):
            self.assertFalse(is_voice_enabled())
        with patch.dict(os.environ, {"ENABLE_VOICE": "0"}, clear=True):
            self.assertFalse(is_voice_enabled())
        with patch.dict(os.environ, {"ENABLE_VOICE": "true"}, clear=True):
            self.assertTrue(is_voice_enabled())

    def test_create_bot_passes_proxy_to_discord_bot(self):
        import bot

        with (
            patch.dict(os.environ, {"HTTPS_PROXY": "http://sandbox-proxy:8080"}, clear=False),
            patch("bot.commands.Bot") as mock_bot_cls,
            patch("bot.configure_timetable_supabase"),
            patch("bot.configure_user_settings_supabase"),
        ):
            mock_instance = MagicMock()
            mock_bot_cls.return_value = mock_instance
            bot.create_bot(None)
            _, kwargs = mock_bot_cls.call_args
            self.assertEqual(kwargs.get("proxy"), "http://sandbox-proxy:8080")

    def test_tts_passes_proxy_when_env_set(self):
        import tts_engine

        fake_comm = MagicMock()
        fake_comm.save = AsyncMock()
        fake_edge_tts = types.SimpleNamespace(Communicate=MagicMock(return_value=fake_comm))

        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.dict(os.environ, {"HTTPS_PROXY": "http://sandbox-proxy:8080"}, clear=True),
                patch.dict(sys.modules, {"edge_tts": fake_edge_tts}),
            ):
                asyncio.run(tts_engine.synthesize_tts("測試廣播", output_dir=Path(tmp)))
                fake_edge_tts.Communicate.assert_called_once_with(
                    "測試廣播",
                    tts_engine.DEFAULT_VOICE,
                    proxy="http://sandbox-proxy:8080",
                )

    def test_music_resolver_passes_proxy_to_yt_dlp(self):
        import music_resolver

        captured_opts = {}

        class FakeYDL:
            def __init__(self, opts):
                captured_opts.update(opts)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, target, download=False):
                return {"title": "Song", "duration": 100, "webpage_url": "https://youtu.be/1"}

        fake_yt_dlp = types.SimpleNamespace(YoutubeDL=FakeYDL)
        with (
            patch.dict(os.environ, {"HTTPS_PROXY": "http://sandbox-proxy:8080"}, clear=True),
            patch("music_resolver._import_yt_dlp", return_value=fake_yt_dlp),
        ):
            track = asyncio.run(music_resolver.search_track("測試歌名"))
            self.assertEqual(track.title, "Song")
            self.assertEqual(captured_opts.get("proxy"), "http://sandbox-proxy:8080")


if __name__ == "__main__":
    unittest.main()
