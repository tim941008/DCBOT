"""語音頻道狀態機與 TTS 搶課廣播優先插播排程器。

提供以伺服器（guild）為單位隔離的語音連線、音樂佇列與 TTS 插播排程管理，
透過依賴注入接收 TTS 合成器與音樂串流解析器，不直接耦合特定實作模組。
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional, Union

logger = logging.getLogger(__name__)

MUSIC_BEFORE_OPTIONS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
MUSIC_OPTIONS = "-vn"
DEFAULT_VOLUME = 1.0
MIN_VOLUME = 0.1
MAX_VOLUME = 1.5

TtsSynthesizer = Callable[[str], Awaitable[Union[Path, str]]]
StreamResolver = Callable[[Any], Awaitable[str]]
AudioFactory = Callable[..., Any]
FfmpegChecker = Callable[[], str]


class FfmpegNotFoundError(RuntimeError):
    """系統環境中找不到 FFmpeg 執行檔時拋出。"""


class VoiceServiceError(RuntimeError):
    """語音服務操作失敗或狀態不合法時拋出。"""


def ensure_ffmpeg() -> str:
    """檢查系統是否已安裝 FFmpeg，找不到時拋出含安裝指引的 FfmpegNotFoundError。"""
    ffmpeg_path = shutil.which("ffmpeg")
    if not ffmpeg_path:
        raise FfmpegNotFoundError(
            "找不到 FFmpeg，無法播放語音或音樂。\n"
            "請先安裝 FFmpeg 並確認已加入 PATH：\n"
            "- Windows: winget install Gyan.FFmpeg\n"
            "- Linux (Debian/Ubuntu): sudo apt install ffmpeg"
        )
    return ffmpeg_path


def should_auto_leave(channel: Any) -> bool:
    """判斷機器人是否應該自動離開語音頻道。

    當頻道為 None，或頻道內已無任何非機器人成員時回傳 True。
    """
    if channel is None:
        return True
    members = getattr(channel, "members", None) or []
    return not any(not getattr(member, "bot", False) for member in members)


def _default_audio_factory(source: str, **kwargs: Any) -> Any:
    import discord

    return discord.FFmpegPCMAudio(source, **kwargs)


@dataclass
class GuildVoiceSession:
    """單一 Discord 伺服器的語音連線與播放佇列狀態。"""

    guild_id: int
    voice_client: Any = None
    volume: float = DEFAULT_VOLUME
    tts_queue: deque[str] = field(default_factory=deque)
    music_queue: deque[Any] = field(default_factory=deque)
    current_track: Any = None
    is_playing_tts: bool = False
    paused_for_tts: bool = False
    saved_music_source: Any = None
    _saved_music_player: Any = field(default=None, repr=False)
    _playback_token: int = field(default=0, repr=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


class VoiceManager:
    """管理多伺服器語音連線、音樂佇列與 TTS 優先插播（Interrupt & Resume）。"""

    def __init__(
        self,
        *,
        tts_synthesizer: Optional[TtsSynthesizer] = None,
        stream_resolver: Optional[StreamResolver] = None,
        audio_factory: Optional[AudioFactory] = None,
        ffmpeg_checker: Optional[FfmpegChecker] = None,
    ) -> None:
        self.tts_synthesizer = tts_synthesizer
        self.stream_resolver = stream_resolver
        self.audio_factory: AudioFactory = audio_factory or _default_audio_factory
        self.ffmpeg_checker: FfmpegChecker = ffmpeg_checker or ensure_ffmpeg
        self._sessions: dict[int, GuildVoiceSession] = {}

    @staticmethod
    def _extract_guild_id(guild_or_id: Any) -> int:
        if isinstance(guild_or_id, int):
            return guild_or_id
        guild_id = getattr(guild_or_id, "id", None)
        if guild_id is not None:
            return int(guild_id)
        raise VoiceServiceError("無法辨識伺服器 ID。")

    @staticmethod
    def _is_connected(vc: Any) -> bool:
        if vc is None:
            return False
        checker = getattr(vc, "is_connected", None)
        if callable(checker):
            return bool(checker())
        return True

    @staticmethod
    def _stop_saved_player(session: GuildVoiceSession) -> None:
        saved_player = session._saved_music_player
        session._saved_music_player = None
        if saved_player is not None:
            stop_fn = getattr(saved_player, "stop", None)
            if callable(stop_fn):
                try:
                    stop_fn()
                except Exception:
                    logger.debug("停止暫存音樂播放器時發生例外", exc_info=True)

    @staticmethod
    def _wrap_volume(source: Any, volume: float) -> Any:
        try:
            import discord

            if isinstance(source, discord.AudioSource) and not isinstance(source, discord.PCMVolumeTransformer):
                return discord.PCMVolumeTransformer(source, volume=volume)
        except Exception:
            pass
        return source

    @staticmethod
    def _clamp_volume(volume: float) -> float:
        return round(max(MIN_VOLUME, min(MAX_VOLUME, float(volume))), 2)

    def get_volume(self, guild_id: int) -> float:
        session = self._sessions.get(guild_id)
        return session.volume if session is not None else DEFAULT_VOLUME

    def set_volume(self, guild_id: int, volume: float) -> float:
        """設定指定伺服器目前與後續播放的音量（0.1 ~ 1.5），即時套用。"""
        clamped = self._clamp_volume(volume)
        session = self._sessions.get(guild_id)
        if session is None:
            return clamped
        session.volume = clamped
        vc = session.voice_client
        if self._is_connected(vc):
            src = getattr(vc, "source", None)
            if src is not None and hasattr(src, "volume"):
                try:
                    src.volume = clamped
                except Exception:
                    pass
        saved = session.saved_music_source
        if saved is not None and hasattr(saved, "volume"):
            try:
                saved.volume = clamped
            except Exception:
                pass
        return clamped

    def adjust_volume(self, guild_id: int, delta: float) -> float:
        """以相對增減調整音量並即時套用。"""
        current = self.get_volume(guild_id)
        return self.set_volume(guild_id, current + delta)

    @staticmethod
    def _safe_unlink(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("刪除 TTS 暫存音檔失敗: %s", path, exc_info=True)

    def get_session(self, guild_id: int) -> Optional[GuildVoiceSession]:
        """取得指定伺服器的語音狀態（若無則回傳 None）。"""
        return self._sessions.get(guild_id)

    def has_active_connection(self, guild_id: int) -> bool:
        """檢查指定伺服器目前是否有有效的語音連線。"""
        session = self._sessions.get(guild_id)
        return session is not None and self._is_connected(session.voice_client)

    async def join(self, member: Any) -> Any:
        """加入成員所在的語音頻道；若已在同伺服器其他頻道則移動過去。"""
        voice_state = getattr(member, "voice", None)
        channel = getattr(voice_state, "channel", None)
        if channel is None:
            raise VoiceServiceError("請先加入一個語音頻道。")

        guild = getattr(channel, "guild", None) or getattr(member, "guild", None)
        guild_id = getattr(guild, "id", None)
        if guild_id is None:
            raise VoiceServiceError("無法取得語音頻道所屬伺服器。")
        guild_id = int(guild_id)

        session = self._sessions.get(guild_id)
        vc = session.voice_client if session is not None else getattr(guild, "voice_client", None)

        if self._is_connected(vc):
            current_channel = getattr(vc, "channel", None)
            current_channel_id = getattr(current_channel, "id", None)
            target_channel_id = getattr(channel, "id", None)
            same_channel = (
                current_channel is channel
                or (current_channel_id is not None and current_channel_id == target_channel_id)
            )
            if not same_channel:
                await vc.move_to(channel)
        else:
            vc = await channel.connect()

        if session is None:
            session = GuildVoiceSession(guild_id=guild_id, voice_client=vc)
            self._sessions[guild_id] = session
        else:
            session.voice_client = vc

        return vc

    async def leave(self, guild_or_id: Any) -> bool:
        """清空指定伺服器的所有佇列、停止播放並中斷語音連線。"""
        guild_id = self._extract_guild_id(guild_or_id)
        session = self._sessions.pop(guild_id, None)

        if session is None:
            vc = None if isinstance(guild_or_id, int) else getattr(guild_or_id, "voice_client", None)
            if vc is None:
                return False
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            await vc.disconnect(force=True)
            return True

        session._playback_token += 1
        session.tts_queue.clear()
        session.music_queue.clear()
        self._stop_saved_player(session)
        session.current_track = None
        session.is_playing_tts = False
        session.paused_for_tts = False
        session.saved_music_source = None

        vc = session.voice_client
        session.voice_client = None
        if vc is not None:
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            await vc.disconnect(force=True)

        return True

    async def enqueue_tts(self, guild_id: int, text: str) -> bool:
        """將 TTS 廣播文字排入高優先佇列並立即驅動插播排程。"""
        self.ffmpeg_checker()

        cleaned = (text or "").strip()
        if not cleaned:
            return False

        if self.tts_synthesizer is None:
            raise VoiceServiceError("未設定 TTS 合成器 (tts_synthesizer)。")

        session = self._sessions.get(guild_id)
        if session is None or not self._is_connected(session.voice_client):
            return False

        async with session._lock:
            session.tts_queue.append(cleaned)
            await self._drive_playback_locked(session)

        return True

    async def enqueue_music(self, guild_id: int, track: Any) -> int:
        """將音樂曲目加入佇列，回傳排隊位置（0 表示立即播放）。"""
        self.ffmpeg_checker()

        if self.stream_resolver is None:
            raise VoiceServiceError("未設定音樂串流解析器 (stream_resolver)。")

        session = self._sessions.get(guild_id)
        if session is None or not self._is_connected(session.voice_client):
            raise VoiceServiceError("機器人尚未加入此伺服器的語音頻道。")

        async with session._lock:
            vc = session.voice_client
            is_idle = (
                not session.is_playing_tts
                and not session.paused_for_tts
                and session.current_track is None
                and not session.tts_queue
                and not session.music_queue
                and not vc.is_playing()
                and not vc.is_paused()
            )
            session.music_queue.append(track)
            if is_idle:
                await self._drive_playback_locked(session)
                return 0
            return len(session.music_queue)

    async def _drive_playback_locked(self, session: GuildVoiceSession) -> None:
        """在已取得 session._lock 的前提下驅動下一階段播放。"""
        vc = session.voice_client
        if not self._is_connected(vc):
            return

        if session.is_playing_tts:
            return

        if session.tts_queue:
            await self._play_next_tts_locked(session)
            return

        if session.paused_for_tts:
            self._resume_music_after_tts_locked(session)
            return

        if session.music_queue and not vc.is_playing() and not vc.is_paused():
            await self._play_next_music_locked(session)

    async def _play_next_tts_locked(self, session: GuildVoiceSession) -> None:
        vc = session.voice_client
        if not self._is_connected(vc) or not session.tts_queue:
            return

        # 若目前正在播放音樂，先暫停並保存來源以供 TTS 播畢後恢復
        if vc.is_playing() and not session.is_playing_tts and not session.paused_for_tts:
            vc.pause()
            session.saved_music_source = getattr(vc, "source", None)
            saved_player = getattr(vc, "_player", None)
            if saved_player is not None:
                session._saved_music_player = saved_player
                vc._player = None
            session.paused_for_tts = True

        while session.tts_queue:
            text = session.tts_queue.popleft()
            session.is_playing_tts = True
            mp3_path: Optional[Path] = None
            try:
                assert self.tts_synthesizer is not None
                synthesized = await self.tts_synthesizer(text)
                mp3_path = Path(synthesized)
                tts_source = self._wrap_volume(self.audio_factory(str(mp3_path)), session.volume)

                loop = asyncio.get_running_loop()
                guild_id = session.guild_id
                token = session._playback_token
                path_to_clean = mp3_path

                def _after_tts(error: Optional[Exception]) -> None:
                    self._safe_unlink(path_to_clean)
                    if error:
                        logger.error("TTS 播放回呼錯誤 (guild=%s): %s", guild_id, error)

                    def _schedule() -> None:
                        asyncio.create_task(self._on_tts_finished(guild_id, token))

                    try:
                        loop.call_soon_threadsafe(_schedule)
                    except RuntimeError:
                        pass

                vc.play(tts_source, after=_after_tts)
                return
            except Exception:
                logger.exception("TTS 合成或播放失敗 (guild=%s)", session.guild_id)
                session.is_playing_tts = False
                if mp3_path is not None:
                    self._safe_unlink(mp3_path)

        # 所有排隊 TTS 皆失敗時的收尾：恢復音樂或播下一首
        if session.paused_for_tts:
            self._resume_music_after_tts_locked(session)
        elif session.music_queue and not vc.is_playing() and not vc.is_paused():
            await self._play_next_music_locked(session)

    def _resume_music_after_tts_locked(self, session: GuildVoiceSession) -> None:
        vc = session.voice_client
        session.paused_for_tts = False
        saved_player = session._saved_music_player
        saved_source = session.saved_music_source
        session._saved_music_player = None
        session.saved_music_source = None

        if not self._is_connected(vc):
            return

        if saved_player is not None and getattr(saved_player, "is_alive", lambda: False)():
            vc._player = saved_player
            vc.resume()
            return

        if saved_source is not None:
            try:
                vc.source = saved_source
            except (AttributeError, ValueError, TypeError):
                pass
        vc.resume()

    async def _on_tts_finished(self, guild_id: int, token: int) -> None:
        session = self._sessions.get(guild_id)
        if session is None or token != session._playback_token:
            return

        async with session._lock:
            if token != session._playback_token:
                return
            session.is_playing_tts = False
            await self._drive_playback_locked(session)

    async def _play_next_music_locked(self, session: GuildVoiceSession) -> None:
        vc = session.voice_client
        if not self._is_connected(vc):
            return

        while session.music_queue:
            track = session.music_queue.popleft()
            session.current_track = track
            temp_audio_path: Optional[Path] = None
            try:
                assert self.stream_resolver is not None
                stream_source = str(await self.stream_resolver(track))
                is_remote = stream_source.lower().startswith(("http://", "https://"))
                if is_remote:
                    from config import get_proxy_url

                    proxy = get_proxy_url()
                    effective_before = (
                        f"{MUSIC_BEFORE_OPTIONS} -http_proxy {proxy}"
                        if proxy
                        else MUSIC_BEFORE_OPTIONS
                    )
                    music_source = self._wrap_volume(
                        self.audio_factory(
                            stream_source,
                            before_options=effective_before,
                            options=MUSIC_OPTIONS,
                        ),
                        session.volume,
                    )
                else:
                    temp_audio_path = Path(stream_source)
                    music_source = self._wrap_volume(
                        self.audio_factory(
                            stream_source,
                            options=MUSIC_OPTIONS,
                        ),
                        session.volume,
                    )

                loop = asyncio.get_running_loop()
                guild_id = session.guild_id
                token = session._playback_token
                path_to_clean = temp_audio_path

                def _after_music(error: Optional[Exception]) -> None:
                    if path_to_clean is not None:
                        self._safe_unlink(path_to_clean)
                    if error:
                        logger.error("音樂播放回呼錯誤 (guild=%s): %s", guild_id, error)

                    def _schedule() -> None:
                        asyncio.create_task(self._on_music_finished(guild_id, token))

                    try:
                        loop.call_soon_threadsafe(_schedule)
                    except RuntimeError:
                        pass

                vc.play(music_source, after=_after_music)
                return
            except Exception:
                logger.exception("解析或播放音樂失敗 (guild=%s)", session.guild_id)
                if temp_audio_path is not None:
                    self._safe_unlink(temp_audio_path)
                session.current_track = None

    async def _on_music_finished(self, guild_id: int, token: int) -> None:
        session = self._sessions.get(guild_id)
        if session is None or token != session._playback_token:
            return

        async with session._lock:
            if token != session._playback_token:
                return
            if session.is_playing_tts or session.paused_for_tts:
                return
            session.current_track = None
            await self._drive_playback_locked(session)

    def pause(self, guild_id: int) -> bool:
        """暫停目前播放中的音樂。"""
        session = self._sessions.get(guild_id)
        if session is None or not self._is_connected(session.voice_client):
            return False
        if session.is_playing_tts:
            return False
        vc = session.voice_client
        if vc.is_playing():
            vc.pause()
            return True
        return False

    def resume(self, guild_id: int) -> bool:
        """恢復已暫停的音樂播放。"""
        session = self._sessions.get(guild_id)
        if session is None or not self._is_connected(session.voice_client):
            return False
        if session.is_playing_tts:
            return False
        vc = session.voice_client
        if vc.is_paused():
            vc.resume()
            return True
        return False

    def skip(self, guild_id: int) -> bool:
        """跳過目前正在播放的音訊（由 after 回呼自動推進下一首）。"""
        session = self._sessions.get(guild_id)
        if session is None or not self._is_connected(session.voice_client):
            return False
        vc = session.voice_client
        if vc.is_playing() or vc.is_paused():
            vc.stop()
            return True
        return False

    def stop(self, guild_id: int) -> bool:
        """停止播放並清空該伺服器的所有待播佇列（保留語音連線）。"""
        session = self._sessions.get(guild_id)
        if session is None:
            return False

        vc = session.voice_client
        is_vc_active = self._is_connected(vc) and (vc.is_playing() or vc.is_paused())
        had_activity = bool(
            session.current_track is not None
            or session.music_queue
            or session.tts_queue
            or session.is_playing_tts
            or session.paused_for_tts
            or is_vc_active
        )

        session._playback_token += 1
        session.music_queue.clear()
        session.tts_queue.clear()
        self._stop_saved_player(session)
        session.current_track = None
        session.is_playing_tts = False
        session.paused_for_tts = False
        session.saved_music_source = None

        if is_vc_active:
            vc.stop()

        return had_activity

    def get_queue_snapshot(self, guild_id: int) -> dict[str, Any]:
        """取得指定伺服器目前的播放與佇列狀態快照。"""
        session = self._sessions.get(guild_id)
        if session is None:
            return {
                "guild_id": guild_id,
                "connected": False,
                "current_track": None,
                "music_queue": [],
                "tts_queue": [],
                "is_playing": False,
                "is_paused": False,
                "is_playing_tts": False,
                "paused_for_tts": False,
                "volume": DEFAULT_VOLUME,
            }

        vc = session.voice_client
        connected = self._is_connected(vc)
        return {
            "guild_id": guild_id,
            "connected": connected,
            "current_track": session.current_track,
            "music_queue": list(session.music_queue),
            "tts_queue": list(session.tts_queue),
            "is_playing": bool(vc.is_playing()) if connected else False,
            "is_paused": bool(vc.is_paused()) if connected else False,
            "is_playing_tts": session.is_playing_tts,
            "paused_for_tts": session.paused_for_tts,
            "volume": session.volume,
        }


async def _default_tts_synthesizer(text: str) -> Path:
    from tts_engine import synthesize_tts

    return await synthesize_tts(text)


async def _default_stream_resolver(track: Any) -> str:
    from music_resolver import download_audio_file, resolve_stream_url

    try:
        audio_path = await download_audio_file(track)
        return str(audio_path)
    except Exception as exc:
        logger.warning("本機音訊下載失敗，改用串流直鏈播放：%s", exc)
        return await resolve_stream_url(track)


def create_default_voice_manager() -> VoiceManager:
    """建立綁定 tts_engine 與 music_resolver 預設實作的 VoiceManager。"""
    return VoiceManager(
        tts_synthesizer=_default_tts_synthesizer,
        stream_resolver=_default_stream_resolver,
    )


voice_manager = create_default_voice_manager()
