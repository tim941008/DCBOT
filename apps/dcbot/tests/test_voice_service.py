"""voice_service 單元測試。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from voice_service import (
    MUSIC_BEFORE_OPTIONS,
    MUSIC_OPTIONS,
    FfmpegNotFoundError,
    VoiceManager,
    VoiceServiceError,
    ensure_ffmpeg,
    should_auto_leave,
)


@dataclass
class FakeTrack:
    query: str
    title: str
    duration_sec: int = 180
    requester_id: int = 1
    webpage_url: str = "https://example.com/watch?v=test"


class FakeAudioSource:
    def __init__(self, source: str, **kwargs) -> None:
        self.source = source
        self.kwargs = kwargs

    def __repr__(self) -> str:
        return f"FakeAudioSource({self.source!r})"


class FakeVoiceClient:
    """模擬 discord.VoiceClient 狀態與播放回呼。"""

    def __init__(self, channel) -> None:
        self.channel = channel
        self.connected = True
        self.playing = False
        self.paused = False
        self.source = None
        self._after = None

        self.play_history: list[FakeAudioSource] = []
        self.pause_calls: int = 0
        self.resume_calls: int = 0
        self.stop_calls: int = 0
        self.move_to_calls: list = []
        self.disconnect_calls: list[bool] = []

    def is_connected(self) -> bool:
        return self.connected

    def is_playing(self) -> bool:
        return self.connected and self.playing and not self.paused

    def is_paused(self) -> bool:
        return self.connected and self.paused

    def play(self, source, *, after=None) -> None:
        if not self.connected:
            raise RuntimeError("Not connected")
        if self.is_playing():
            raise RuntimeError("Already playing")
        self.source = source
        self._after = after
        self.playing = True
        self.paused = False
        self.play_history.append(source)

    def pause(self) -> None:
        self.pause_calls += 1
        if self.playing:
            self.paused = True
            self.playing = False

    def resume(self) -> None:
        self.resume_calls += 1
        self.paused = False
        self.playing = True

    def stop(self) -> None:
        self.stop_calls += 1
        self.playing = False
        self.paused = False
        after = self._after
        self._after = None
        if after is not None:
            after(None)

    def finish_current(self, error=None) -> None:
        """模擬目前音訊自然播放完畢並觸發 after 回呼。"""
        self.playing = False
        self.paused = False
        after = self._after
        self._after = None
        if after is not None:
            after(error)

    async def move_to(self, channel) -> None:
        self.move_to_calls.append(channel)
        self.channel = channel

    async def disconnect(self, *, force: bool = False) -> None:
        self.disconnect_calls.append(force)
        self.connected = False
        self.playing = False
        self.paused = False
        self._after = None


class FakeVoiceChannel:
    def __init__(self, channel_id: int, guild, members=None) -> None:
        self.id = channel_id
        self.guild = guild
        self.members = members if members is not None else []
        self.connect_calls: int = 0
        self.last_vc: FakeVoiceClient | None = None

    async def connect(self) -> FakeVoiceClient:
        self.connect_calls += 1
        vc = FakeVoiceClient(self)
        self.last_vc = vc
        self.guild.voice_client = vc
        return vc


async def _flush_loop(turns: int = 6) -> None:
    for _ in range(turns):
        await asyncio.sleep(0)


class TestVoiceHelpers(unittest.TestCase):
    def test_ensure_ffmpeg_missing_raises_with_install_hints(self) -> None:
        with patch("voice_service.shutil.which", return_value=None):
            with self.assertRaises(FfmpegNotFoundError) as ctx:
                ensure_ffmpeg()

        msg = str(ctx.exception)
        self.assertIn("winget install Gyan.FFmpeg", msg)
        self.assertIn("apt install ffmpeg", msg)

    def test_ensure_ffmpeg_found_returns_path(self) -> None:
        with patch("voice_service.shutil.which", return_value="/usr/bin/ffmpeg"):
            self.assertEqual(ensure_ffmpeg(), "/usr/bin/ffmpeg")

    def test_should_auto_leave(self) -> None:
        self.assertTrue(should_auto_leave(None))

        empty_ch = SimpleNamespace(members=[])
        self.assertTrue(should_auto_leave(empty_ch))

        bots_only = SimpleNamespace(
            members=[SimpleNamespace(bot=True), SimpleNamespace(bot=True)]
        )
        self.assertTrue(should_auto_leave(bots_only))

        mixed = SimpleNamespace(
            members=[SimpleNamespace(bot=True), SimpleNamespace(bot=False)]
        )
        self.assertFalse(should_auto_leave(mixed))

        human_only = SimpleNamespace(members=[SimpleNamespace(bot=False)])
        self.assertFalse(should_auto_leave(human_only))


class TestVoiceManager(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp_dir.name)
        self.created_tts_files: list[Path] = []
        self.tts_counter = 0

        async def fake_tts_synthesizer(text: str) -> Path:
            self.tts_counter += 1
            file_path = self.tmp_path / f"tts_{self.tts_counter}.mp3"
            file_path.write_bytes(text.encode("utf-8"))
            self.created_tts_files.append(file_path)
            return file_path

        async def fake_stream_resolver(track: FakeTrack) -> str:
            return f"https://stream.example.com/{track.query}"

        self.audio_calls: list[tuple[str, dict]] = []

        def fake_audio_factory(source: str, **kwargs) -> FakeAudioSource:
            self.audio_calls.append((source, kwargs))
            return FakeAudioSource(source, **kwargs)

        self.manager = VoiceManager(
            tts_synthesizer=fake_tts_synthesizer,
            stream_resolver=fake_stream_resolver,
            audio_factory=fake_audio_factory,
            ffmpeg_checker=lambda: "ffmpeg",
        )

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    def _make_member(self, guild_id: int, channel: FakeVoiceChannel | None):
        guild = channel.guild if channel is not None else SimpleNamespace(id=guild_id, voice_client=None)
        voice = SimpleNamespace(channel=channel) if channel is not None else None
        return SimpleNamespace(guild=guild, voice=voice)

    async def test_join_new_same_move_and_leave(self) -> None:
        guild = SimpleNamespace(id=1001, voice_client=None)
        ch1 = FakeVoiceChannel(10, guild)
        ch2 = FakeVoiceChannel(20, guild)

        # 未在語音頻道時 join 應拋出 VoiceServiceError
        member_no_voice = self._make_member(1001, None)
        with self.assertRaises(VoiceServiceError):
            await self.manager.join(member_no_voice)

        # 新連線
        vc1 = await self.manager.join(self._make_member(1001, ch1))
        self.assertEqual(ch1.connect_calls, 1)
        self.assertTrue(self.manager.has_active_connection(1001))

        # 同頻道重複 join 不應重新連線或 move_to
        vc_same = await self.manager.join(self._make_member(1001, ch1))
        self.assertIs(vc_same, vc1)
        self.assertEqual(ch1.connect_calls, 1)
        self.assertEqual(len(vc1.move_to_calls), 0)

        # 跨頻道應呼叫 move_to
        vc_moved = await self.manager.join(self._make_member(1001, ch2))
        self.assertIs(vc_moved, vc1)
        self.assertEqual(vc1.move_to_calls, [ch2])
        self.assertIs(vc1.channel, ch2)

        # leave 清空佇列並強制斷線
        await self.manager.enqueue_music(1001, FakeTrack("q1", "Song 1"))
        await self.manager.enqueue_music(1001, FakeTrack("q2", "Song 2"))
        left = await self.manager.leave(1001)
        self.assertTrue(left)
        self.assertFalse(self.manager.has_active_connection(1001))
        self.assertEqual(vc1.disconnect_calls, [True])
        self.assertGreaterEqual(vc1.stop_calls, 1)
        self.assertFalse(await self.manager.leave(1001))

    async def test_multiple_tts_sequential_and_temp_mp3_cleanup(self) -> None:
        guild = SimpleNamespace(id=2002, voice_client=None)
        ch = FakeVoiceChannel(11, guild)
        vc = await self.manager.join(self._make_member(2002, ch))

        ok1 = await self.manager.enqueue_tts(2002, "課程 A 有空位")
        ok2 = await self.manager.enqueue_tts(2002, "課程 B 有空位")
        ok3 = await self.manager.enqueue_tts(2002, "課程 C 有空位")
        self.assertTrue(ok1 and ok2 and ok3)

        # 第一則正在播放，檔案尚未刪除
        self.assertEqual(len(vc.play_history), 1)
        self.assertEqual(len(self.created_tts_files), 1)
        file1 = self.created_tts_files[0]
        self.assertTrue(file1.exists())
        self.assertEqual(vc.play_history[0].source, str(file1))

        # 第一則播畢 -> 刪除 file1 並播第二則
        vc.finish_current()
        await _flush_loop()
        self.assertFalse(file1.exists())
        self.assertEqual(len(vc.play_history), 2)
        file2 = self.created_tts_files[1]
        self.assertTrue(file2.exists())
        self.assertEqual(vc.play_history[1].source, str(file2))

        # 第二則播畢 -> 刪除 file2 並播第三則
        vc.finish_current()
        await _flush_loop()
        self.assertFalse(file2.exists())
        self.assertEqual(len(vc.play_history), 3)
        file3 = self.created_tts_files[2]
        self.assertTrue(file3.exists())
        self.assertEqual(vc.play_history[2].source, str(file3))

        # 第三則播畢 -> 刪除 file3 且結束 TTS 狀態
        vc.finish_current()
        await _flush_loop()
        self.assertFalse(file3.exists())
        snapshot = self.manager.get_queue_snapshot(2002)
        self.assertFalse(snapshot["is_playing_tts"])
        self.assertEqual(snapshot["tts_queue"], [])

    async def test_tts_interrupts_music_and_resumes_after_all_tts_finish(self) -> None:
        guild = SimpleNamespace(id=3003, voice_client=None)
        ch = FakeVoiceChannel(12, guild)
        vc = await self.manager.join(self._make_member(3003, ch))

        track = FakeTrack("rickroll", "Never Gonna Give You Up")
        pos = await self.manager.enqueue_music(3003, track)
        self.assertEqual(pos, 0)
        self.assertTrue(vc.is_playing())
        music_source = vc.source
        self.assertEqual(
            self.audio_calls[0][1],
            {"before_options": MUSIC_BEFORE_OPTIONS, "options": MUSIC_OPTIONS},
        )

        # 音樂播放中排入兩則 TTS
        await self.manager.enqueue_tts(3003, "警報一：計算機組織有空位")
        await self.manager.enqueue_tts(3003, "警報二：作業系統有空位")

        # 應已暫停音樂並開始播第一則 TTS
        self.assertEqual(vc.pause_calls, 1)
        self.assertEqual(vc.resume_calls, 0)
        session = self.manager.get_session(3003)
        assert session is not None
        self.assertTrue(session.paused_for_tts)
        self.assertTrue(session.is_playing_tts)
        self.assertIs(session.saved_music_source, music_source)

        tts_file_1 = self.created_tts_files[0]
        self.assertTrue(tts_file_1.exists())
        self.assertEqual(vc.source.source, str(tts_file_1))

        # 第一則 TTS 播畢 -> 刪檔、續播第二則 TTS，此時尚未 resume 音樂
        vc.finish_current()
        await _flush_loop()
        self.assertFalse(tts_file_1.exists())
        self.assertEqual(vc.resume_calls, 0)
        tts_file_2 = self.created_tts_files[1]
        self.assertTrue(tts_file_2.exists())
        self.assertEqual(vc.source.source, str(tts_file_2))

        # 第二則 TTS 播畢 -> 刪檔並自動呼叫 vc.resume() 恢復原本音樂來源
        vc.finish_current()
        await _flush_loop()
        self.assertFalse(tts_file_2.exists())
        self.assertEqual(vc.resume_calls, 1)
        self.assertTrue(vc.is_playing())
        self.assertIs(vc.source, music_source)
        self.assertFalse(session.paused_for_tts)
        self.assertFalse(session.is_playing_tts)
        self.assertIs(session.current_track, track)

    async def test_tts_then_queued_music_starts_automatically(self) -> None:
        guild = SimpleNamespace(id=4004, voice_client=None)
        ch = FakeVoiceChannel(13, guild)
        vc = await self.manager.join(self._make_member(4004, ch))

        await self.manager.enqueue_tts(4004, "先播語音公告")
        pos = await self.manager.enqueue_music(4004, FakeTrack("lofi", "Lo-Fi Beats"))
        self.assertEqual(pos, 1)

        # TTS 播畢後自動播放佇列中的音樂
        vc.finish_current()
        await _flush_loop()
        self.assertEqual(len(vc.play_history), 2)
        self.assertEqual(vc.play_history[1].source, "https://stream.example.com/lofi")
        self.assertEqual(self.manager.get_queue_snapshot(4004)["current_track"].title, "Lo-Fi Beats")

    async def test_controls_pause_resume_skip_stop_and_ffmpeg_error(self) -> None:
        guild = SimpleNamespace(id=5005, voice_client=None)
        ch = FakeVoiceChannel(14, guild)
        vc = await self.manager.join(self._make_member(5005, ch))

        pos0 = await self.manager.enqueue_music(5005, FakeTrack("t1", "Track 1"))
        pos1 = await self.manager.enqueue_music(5005, FakeTrack("t2", "Track 2"))
        self.assertEqual((pos0, pos1), (0, 1))

        self.assertTrue(self.manager.pause(5005))
        self.assertTrue(vc.is_paused())
        self.assertTrue(self.manager.resume(5005))
        self.assertTrue(vc.is_playing())

        # skip 會觸發 stop -> after -> 播下一首 Track 2
        self.assertTrue(self.manager.skip(5005))
        await _flush_loop()
        self.assertEqual(self.manager.get_queue_snapshot(5005)["current_track"].title, "Track 2")

        # stop 清空狀態但保留連線
        self.assertTrue(self.manager.stop(5005))
        await _flush_loop()
        snap = self.manager.get_queue_snapshot(5005)
        self.assertTrue(snap["connected"])
        self.assertIsNone(snap["current_track"])
        self.assertEqual(snap["music_queue"], [])

        # 缺少 ffmpeg 時 enqueue_tts 應拋出 FfmpegNotFoundError
        bad_manager = VoiceManager(
            tts_synthesizer=self.manager.tts_synthesizer,
            stream_resolver=self.manager.stream_resolver,
            ffmpeg_checker=ensure_ffmpeg,
        )
        with patch("voice_service.shutil.which", return_value=None):
            with self.assertRaises(FfmpegNotFoundError):
                await bad_manager.enqueue_tts(5005, "測試")


if __name__ == "__main__":
    unittest.main()
