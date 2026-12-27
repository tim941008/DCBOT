"""music_resolver 單元測試。"""

from __future__ import annotations

import builtins
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

import music_resolver
from music_resolver import (
    BEFORE_OPTIONS,
    OPTIONS,
    MusicResolutionError,
    Track,
    normalize_search_query,
    resolve_stream_url,
    search_track,
)


def _make_fake_yt_dlp(extract_return=None, extract_side_effect=None):
    """建立假的 yt_dlp 模組與 YoutubeDL context manager mock。"""
    ydl_instance = MagicMock()
    ydl_instance.__enter__.return_value = ydl_instance
    ydl_instance.__exit__.return_value = False
    if extract_side_effect is not None:
        ydl_instance.extract_info.side_effect = extract_side_effect
    else:
        ydl_instance.extract_info.return_value = extract_return

    ydl_cls = MagicMock(return_value=ydl_instance)
    fake_module = types.SimpleNamespace(YoutubeDL=ydl_cls)
    return fake_module, ydl_cls, ydl_instance


class TestMusicResolverConstantsAndTrack(unittest.TestCase):
    def test_ffmpeg_options_constants(self) -> None:
        self.assertEqual(
            BEFORE_OPTIONS,
            "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
        )
        self.assertEqual(OPTIONS, "-vn")

    def test_track_formatted_duration(self) -> None:
        self.assertEqual(
            Track(query="q", title="t", duration_sec=225, requester_id=1).formatted_duration(),
            "3:45",
        )
        self.assertEqual(
            Track(query="q", title="t", duration_sec=3725, requester_id=1).formatted_duration(),
            "1:02:05",
        )
        self.assertEqual(
            Track(query="q", title="t", duration_sec=0, requester_id=1).formatted_duration(),
            "未知",
        )
        self.assertEqual(
            Track(query="q", title="t", duration_sec=-10, requester_id=1).formatted_duration(),
            "未知",
        )

    def test_normalize_search_query(self) -> None:
        self.assertEqual(
            normalize_search_query("周杰倫 晴天"),
            "ytsearch1:周杰倫 晴天",
        )
        self.assertEqual(
            normalize_search_query("  https://www.youtube.com/watch?v=abc123  "),
            "https://www.youtube.com/watch?v=abc123",
        )
        self.assertEqual(
            normalize_search_query("http://youtu.be/abc123"),
            "http://youtu.be/abc123",
        )
        self.assertEqual(
            normalize_search_query("ytsearch3:lofi hip hop"),
            "ytsearch3:lofi hip hop",
        )
        with self.assertRaises(MusicResolutionError):
            normalize_search_query("   ")


class TestMusicResolverAsync(unittest.IsolatedAsyncioTestCase):
    async def test_search_track_keyword_adds_prefix_and_returns_track_without_stream_url(self) -> None:
        fake_info = {
            "entries": [
                {
                    "id": "dQw4w9WgXcQ",
                    "title": "Test Song",
                    "duration": 225,
                    "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                }
            ]
        }
        fake_yt_dlp, ydl_cls, ydl_instance = _make_fake_yt_dlp(extract_return=fake_info)

        with patch.dict(sys.modules, {"yt_dlp": fake_yt_dlp}):
            track = await search_track("Test Song", requester_id=42)

        self.assertIsInstance(track, Track)
        self.assertEqual(track.query, "Test Song")
        self.assertEqual(track.title, "Test Song")
        self.assertEqual(track.duration_sec, 225)
        self.assertEqual(track.requester_id, 42)
        self.assertEqual(track.webpage_url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertFalse(hasattr(track, "stream_url"))

        opts = ydl_cls.call_args.args[0]
        self.assertEqual(opts.get("extract_flat"), "in_playlist")
        self.assertTrue(opts.get("noplaylist"))
        ydl_instance.extract_info.assert_called_once_with("ytsearch1:Test Song", download=False)

    async def test_search_track_url_does_not_add_prefix(self) -> None:
        url = "https://www.youtube.com/watch?v=xyz987"
        fake_info = {
            "title": "Direct URL Song",
            "duration": None,
            "webpage_url": url,
        }
        fake_yt_dlp, _, ydl_instance = _make_fake_yt_dlp(extract_return=fake_info)

        with patch.dict(sys.modules, {"yt_dlp": fake_yt_dlp}):
            track = await search_track(url, requester_id=7)

        self.assertEqual(track.title, "Direct URL Song")
        self.assertEqual(track.duration_sec, 0)
        self.assertEqual(track.formatted_duration(), "未知")
        self.assertEqual(track.webpage_url, url)
        ydl_instance.extract_info.assert_called_once_with(url, download=False)

    async def test_resolve_stream_url_uses_webpage_url_lazily(self) -> None:
        track = Track(
            query="Test Song",
            title="Test Song",
            duration_sec=225,
            requester_id=42,
            webpage_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        )
        fake_info = {
            "title": "Test Song",
            "url": "https://rr1---sn.googlevideo.com/videoplayback?expire=999999",
        }
        fake_yt_dlp, ydl_cls, ydl_instance = _make_fake_yt_dlp(extract_return=fake_info)

        with patch.dict(sys.modules, {"yt_dlp": fake_yt_dlp}):
            stream_url = await resolve_stream_url(track)

        self.assertEqual(
            stream_url,
            "https://rr1---sn.googlevideo.com/videoplayback?expire=999999",
        )
        ydl_cls.assert_called_once_with(
            {
                "format": "bestaudio/best",
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
            }
        )
        ydl_instance.extract_info.assert_called_once_with(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            download=False,
        )

    async def test_resolve_stream_url_from_entries(self) -> None:
        track = Track(
            query="lofi beats",
            title="Lofi Beats",
            duration_sec=180,
            requester_id=1,
            webpage_url="",
        )
        fake_info = {
            "entries": [
                {"url": "https://audio.example.com/stream.webm"},
            ]
        }
        fake_yt_dlp, _, ydl_instance = _make_fake_yt_dlp(extract_return=fake_info)

        with patch.dict(sys.modules, {"yt_dlp": fake_yt_dlp}):
            stream_url = await resolve_stream_url(track)

        self.assertEqual(stream_url, "https://audio.example.com/stream.webm")
        ydl_instance.extract_info.assert_called_once_with("ytsearch1:lofi beats", download=False)

    async def test_search_track_empty_results_raises_error(self) -> None:
        fake_yt_dlp, _, _ = _make_fake_yt_dlp(extract_return={"entries": []})

        with patch.dict(sys.modules, {"yt_dlp": fake_yt_dlp}):
            with self.assertRaises(MusicResolutionError):
                await search_track("不存在的歌曲")

    async def test_search_track_yt_dlp_exception_raises_error(self) -> None:
        fake_yt_dlp, _, _ = _make_fake_yt_dlp(extract_side_effect=RuntimeError("network error"))

        with patch.dict(sys.modules, {"yt_dlp": fake_yt_dlp}):
            with self.assertRaises(MusicResolutionError) as ctx:
                await search_track("some song")
        self.assertIn("network error", str(ctx.exception))

    async def test_resolve_stream_url_missing_url_raises_error(self) -> None:
        track = Track(
            query="broken",
            title="Broken Track",
            duration_sec=100,
            requester_id=1,
            webpage_url="https://www.youtube.com/watch?v=broken",
        )
        fake_yt_dlp, _, _ = _make_fake_yt_dlp(extract_return={"title": "Broken Track"})

        with patch.dict(sys.modules, {"yt_dlp": fake_yt_dlp}):
            with self.assertRaises(MusicResolutionError):
                await resolve_stream_url(track)

    async def test_resolve_stream_url_yt_dlp_exception_raises_error(self) -> None:
        track = Track(
            query="broken",
            title="Broken Track",
            duration_sec=100,
            requester_id=1,
            webpage_url="https://www.youtube.com/watch?v=broken",
        )
        fake_yt_dlp, _, _ = _make_fake_yt_dlp(extract_side_effect=ValueError("extract failed"))

        with patch.dict(sys.modules, {"yt_dlp": fake_yt_dlp}):
            with self.assertRaises(MusicResolutionError) as ctx:
                await resolve_stream_url(track)
        self.assertIn("extract failed", str(ctx.exception))

    async def test_missing_yt_dlp_raises_clear_error(self) -> None:
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "yt_dlp":
                raise ImportError("No module named 'yt_dlp'")
            return real_import(name, *args, **kwargs)

        with patch.dict(sys.modules, {"yt_dlp": None}):
            with patch.object(builtins, "__import__", side_effect=fake_import):
                with self.assertRaises(MusicResolutionError) as ctx:
                    await search_track("test")
        self.assertIn("yt_dlp", str(ctx.exception))


class TestPlaylistImport(unittest.IsolatedAsyncioTestCase):
    def test_is_playlist_url(self) -> None:
        self.assertTrue(music_resolver.is_playlist_url("https://www.youtube.com/playlist?list=PLabc"))
        self.assertTrue(music_resolver.is_playlist_url("https://www.youtube.com/watch?v=x&list=PLabc"))
        self.assertFalse(music_resolver.is_playlist_url("https://www.youtube.com/watch?v=x"))
        self.assertFalse(music_resolver.is_playlist_url("周杰倫"))
        self.assertFalse(music_resolver.is_playlist_url("https://example.com/?list=PLabc"))
        self.assertFalse(music_resolver.is_playlist_url("https://youtube.com.evil.com/playlist?list=PLabc"))
        self.assertFalse(music_resolver.is_playlist_url("https://www.youtube.com/watch?v=x&note=list=PLabc"))
        self.assertTrue(music_resolver.is_playlist_url("https://music.youtube.com/playlist?list=PLabc"))
        self.assertTrue(music_resolver.is_playlist_url("https://youtu.be/abc123?list=PLabc"))

    async def test_fetch_playlist_tracks_filters_and_caps(self) -> None:
        info = {
            "title": "我的清單",
            "playlist_count": 120,
            "entries": [
                {"id": "a1", "title": "歌一", "duration": 200},
                {"id": "a2", "title": "[Private video]"},
                {"id": "a3", "title": "直播", "is_live": True},
                {"id": "a4", "title": "歌二", "duration": 180},
            ],
        }
        with patch.object(music_resolver, "_run_extract_info", return_value=info) as mock_run:
            title, tracks, total = await music_resolver.fetch_playlist_tracks(
                "https://www.youtube.com/playlist?list=PLabc", requester_id=7
            )
        self.assertEqual(title, "我的清單")
        self.assertEqual(total, 120)
        self.assertEqual([t.title for t in tracks], ["歌一", "歌二"])
        self.assertEqual(tracks[0].webpage_url, "https://www.youtube.com/watch?v=a1")
        self.assertEqual(tracks[0].requester_id, 7)
        opts = mock_run.call_args[0][1]
        self.assertFalse(opts["noplaylist"])
        self.assertEqual(opts["playlistend"], music_resolver.PLAYLIST_MAX_TRACKS)

    async def test_fetch_playlist_rejects_non_playlist(self) -> None:
        with self.assertRaises(MusicResolutionError):
            await music_resolver.fetch_playlist_tracks("https://www.youtube.com/watch?v=x")

    async def test_fetch_playlist_error_is_user_friendly(self) -> None:
        raw = Exception("ERROR: [youtube:tab] PLabc: Unable to download API page: SSL CERTIFICATE_VERIFY_FAILED ...")
        with patch.object(music_resolver, "_run_extract_info", side_effect=raw):
            with self.assertRaises(MusicResolutionError) as ctx:
                await music_resolver.fetch_playlist_tracks("https://www.youtube.com/playlist?list=PLabc")
        self.assertNotIn("SSL", str(ctx.exception))
        self.assertIn("匯入播放清單失敗", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
