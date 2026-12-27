"""YouTube 音樂搜尋與延遲串流解析模組。

搜尋階段僅取得曲目中繼資料（標題、長度、頁面網址），
真正輪到該首準備播放前才透過 resolve_stream_url() 解析最新音訊直鏈，
避免排隊過久導致 YouTube 串流簽章過期。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
import uuid

BEFORE_OPTIONS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
OPTIONS = "-vn"


class MusicResolutionError(RuntimeError):
    """搜尋曲目或解析串流音訊直鏈失敗時拋出的例外。"""


@dataclass(frozen=True)
class Track:
    """排隊與播放使用的曲目中繼資料（不快取會過期的音訊直鏈）。"""

    query: str
    title: str
    duration_sec: int
    requester_id: int
    webpage_url: str = ""

    def formatted_duration(self) -> str:
        """將秒數格式化為 M:SS、H:MM:SS，未知或無效時回傳 '未知'。"""
        if self.duration_sec <= 0:
            return "未知"
        total_seconds = int(self.duration_sec)
        hours, remainder = divmod(total_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours > 0:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"


def normalize_search_query(query: str) -> str:
    """正規化查詢字串：網址與 ytsearch 前綴保留，其餘自動加上 ytsearch1:。"""
    cleaned = (query or "").strip()
    if not cleaned:
        raise MusicResolutionError("請輸入歌曲名稱或 YouTube 網址。")

    lowered = cleaned.lower()
    if lowered.startswith(("http://", "https://")) or lowered.startswith("ytsearch"):
        return cleaned
    return f"ytsearch1:{cleaned}"


def _import_yt_dlp() -> Any:
    """延遲載入 yt_dlp，未安裝時拋出明確錯誤。"""
    try:
        import yt_dlp  # type: ignore[import-not-found]
    except ImportError as exc:
        raise MusicResolutionError(
            "找不到 yt_dlp 模組，請先安裝 yt-dlp（例如：pip install yt-dlp）。"
        ) from exc
    return yt_dlp


def _extract_first_entry(info: Any) -> dict[str, Any]:
    """從 yt_dlp 回傳的 dict 中取出單一有效條目。"""
    if not isinstance(info, dict):
        raise MusicResolutionError("找不到符合的音樂結果。")

    if "entries" in info:
        entries = info.get("entries")
        if not entries:
            raise MusicResolutionError("找不到符合的音樂結果。")
        for item in entries:
            if isinstance(item, dict):
                return item
        raise MusicResolutionError("找不到符合的音樂結果。")

    return info


def _parse_duration_sec(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        seconds = int(float(value))
    except (TypeError, ValueError):
        return 0
    return seconds if seconds > 0 else 0


def _extract_webpage_url(entry: dict[str, Any], original_query: str) -> str:
    webpage_url = entry.get("webpage_url")
    if isinstance(webpage_url, str) and webpage_url.strip():
        return webpage_url.strip()

    # extract_flat 模式下，搜尋結果常將影片連結放在 url 或僅提供 id
    entry_url = entry.get("url")
    if isinstance(entry_url, str):
        candidate = entry_url.strip()
        if candidate.lower().startswith(("http://", "https://")):
            return candidate

    video_id = entry.get("id")
    if isinstance(video_id, str) and video_id.strip():
        return f"https://www.youtube.com/watch?v={video_id.strip()}"

    cleaned_query = original_query.strip()
    if cleaned_query.lower().startswith(("http://", "https://")):
        return cleaned_query

    return ""


def _run_extract_info(target: str, opts: dict[str, Any]) -> Any:
    yt_dlp = _import_yt_dlp()
    from config import get_proxy_url

    effective_opts = dict(opts)
    proxy = get_proxy_url()
    if proxy and "proxy" not in effective_opts:
        effective_opts["proxy"] = proxy
    with yt_dlp.YoutubeDL(effective_opts) as ydl:
        return ydl.extract_info(target, download=False)


async def search_track(query: str, *, requester_id: int = 0) -> Track:
    """搜尋曲目並回傳 Track 中繼資料，不提前鎖死音訊直鏈。"""
    cleaned_query = (query or "").strip()
    normalized_query = normalize_search_query(cleaned_query)

    search_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "noplaylist": True,
    }

    try:
        info = await asyncio.to_thread(_run_extract_info, normalized_query, search_opts)
    except MusicResolutionError:
        raise
    except Exception as exc:
        raise MusicResolutionError(f"搜尋音樂失敗：{exc}") from exc

    entry = _extract_first_entry(info)
    raw_title = entry.get("title")
    title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else cleaned_query
    duration_sec = _parse_duration_sec(entry.get("duration"))
    webpage_url = _extract_webpage_url(entry, cleaned_query)

    return Track(
        query=cleaned_query,
        title=title,
        duration_sec=duration_sec,
        requester_id=requester_id,
        webpage_url=webpage_url,
    )


async def search_tracks(query: str, *, limit: int = 5, requester_id: int = 0) -> list[Track]:
    """搜尋最多 limit 筆曲目中繼資料供下拉選單挑選；若為直接網址則回傳單筆。"""
    cleaned_query = (query or "").strip()
    if not cleaned_query:
        raise MusicResolutionError("請輸入歌曲名稱或 YouTube 網址。")

    lowered = cleaned_query.lower()
    if lowered.startswith(("http://", "https://")):
        return [await search_track(cleaned_query, requester_id=requester_id)]

    max_items = max(1, min(int(limit), 10))
    search_query = cleaned_query if lowered.startswith("ytsearch") else f"ytsearch{max_items}:{cleaned_query}"
    search_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "noplaylist": True,
    }

    try:
        info = await asyncio.to_thread(_run_extract_info, search_query, search_opts)
    except MusicResolutionError:
        raise
    except Exception as exc:
        raise MusicResolutionError(f"搜尋音樂失敗：{exc}") from exc

    raw_entries: list[dict[str, Any]] = []
    if isinstance(info, dict):
        if isinstance(info.get("entries"), list):
            raw_entries = [item for item in info["entries"] if isinstance(item, dict)]
        else:
            raw_entries = [info]

    tracks: list[Track] = []
    for entry in raw_entries[:max_items]:
        raw_title = entry.get("title")
        title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else cleaned_query
        duration_sec = _parse_duration_sec(entry.get("duration"))
        webpage_url = _extract_webpage_url(entry, cleaned_query)
        tracks.append(
            Track(
                query=cleaned_query,
                title=title,
                duration_sec=duration_sec,
                requester_id=requester_id,
                webpage_url=webpage_url,
            )
        )

    if not tracks:
        raise MusicResolutionError("找不到符合的音樂結果。")
    return tracks


PLAYLIST_MAX_TRACKS = 50


_YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
}


def is_playlist_url(query: str) -> bool:
    """判斷是否為 YouTube 播放清單網址（含 list= 參數或 /playlist 路徑）。"""
    parsed = urlparse((query or "").strip())
    if parsed.scheme not in ("http", "https"):
        return False
    if (parsed.hostname or "").lower() not in _YOUTUBE_HOSTS:
        return False
    if parsed.path.rstrip("/") == "/playlist":
        return True
    return bool(parse_qs(parsed.query).get("list", [""])[0].strip())


async def fetch_playlist_tracks(
    url: str, *, limit: int = PLAYLIST_MAX_TRACKS, requester_id: int = 0
) -> tuple[str, list[Track], int]:
    """匯入 YouTube 播放清單：回傳 (清單標題, 曲目列表, 清單總數)。

    只取中繼資料（extract_flat），播放前才逐首下載，避免一次抓全部音訊。
    超過 limit 的部分截斷，總數讓呼叫端告知使用者。
    """
    cleaned = (url or "").strip()
    if not is_playlist_url(cleaned):
        raise MusicResolutionError("這不是 YouTube 播放清單網址，請貼上含 list= 的清單連結。")
    max_items = max(1, min(int(limit), PLAYLIST_MAX_TRACKS))
    playlist_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "noplaylist": False,
        "playlistend": max_items,
    }
    try:
        info = await asyncio.to_thread(_run_extract_info, cleaned, playlist_opts)
    except MusicResolutionError:
        raise
    except Exception as exc:
        # yt-dlp 的原始錯誤又長又技術化，不要整段丟給 Discord 使用者看。
        detail = str(exc).lower()
        if any(word in detail for word in ("private", "unavailable", "does not exist", "not found")):
            message = "讀不到這個播放清單，可能是私人清單或連結已失效，請確認清單是公開的。"
        else:
            message = "匯入播放清單失敗，請確認連結正確、清單是公開的，再試一次。"
        raise MusicResolutionError(message) from exc

    if not isinstance(info, dict) or not isinstance(info.get("entries"), list):
        raise MusicResolutionError("讀不到播放清單內容，可能是私人清單或連結已失效。")
    raw_entries = [item for item in info["entries"] if isinstance(item, dict)]
    total = info.get("playlist_count")
    total_count = int(total) if isinstance(total, int) and total > 0 else len(raw_entries)

    tracks: list[Track] = []
    for entry in raw_entries[:max_items]:
        if entry.get("is_live"):
            continue
        raw_title = entry.get("title")
        title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else ""
        if not title or title in ("[Private video]", "[Deleted video]"):
            continue
        webpage_url = _extract_webpage_url(entry, cleaned)
        if not webpage_url:
            continue
        tracks.append(
            Track(
                query=webpage_url,
                title=title,
                duration_sec=_parse_duration_sec(entry.get("duration")),
                requester_id=requester_id,
                webpage_url=webpage_url,
            )
        )
    if not tracks:
        raise MusicResolutionError("播放清單裡沒有可播放的歌曲（可能全是私人／已刪除影片）。")
    raw_list_title = info.get("title")
    list_title = (
        raw_list_title.strip()
        if isinstance(raw_list_title, str) and raw_list_title.strip()
        else "YouTube 播放清單"
    )
    return list_title, tracks, total_count


async def resolve_stream_url(track: Track) -> str:
    """延遲解析最新音訊串流直鏈（於準備播放前呼叫）。"""
    target = (track.webpage_url or "").strip() or normalize_search_query(track.query)

    stream_opts: dict[str, Any] = {
        "format": "bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }

    try:
        info = await asyncio.to_thread(_run_extract_info, target, stream_opts)
    except MusicResolutionError:
        raise
    except Exception as exc:
        raise MusicResolutionError(f"解析音訊串流失敗：{exc}") from exc

    entry = _extract_first_entry(info)
    stream_url = entry.get("url")
    if isinstance(stream_url, str) and stream_url.strip():
        return stream_url.strip()

    raise MusicResolutionError(f"無法取得曲目「{track.title}」的音訊串流網址。")


def _run_download_audio(target: str, cache_dir: Path) -> Path:
    yt_dlp = _import_yt_dlp()
    from config import get_proxy_url

    cache_dir.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    outtmpl = str(cache_dir / f"track_{token}.%(ext)s")
    dl_opts: dict[str, Any] = {
        "format": "bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "outtmpl": outtmpl,
        "overwrites": True,
    }
    proxy = get_proxy_url()
    if proxy:
        dl_opts["proxy"] = proxy

    with yt_dlp.YoutubeDL(dl_opts) as ydl:
        info = ydl.extract_info(target, download=True)
        entry = _extract_first_entry(info)
        if entry.get("is_live"):
            raise MusicResolutionError("直播串流改用即時串流模式。")
        filename = ydl.prepare_filename(entry)
        path = Path(filename)
        if path.exists() and path.stat().st_size > 0:
            return path
        # 若副檔名被 yt-dlp 調整，掃描同前綴檔案
        matches = sorted(cache_dir.glob(f"track_{token}.*"))
        for m in matches:
            if m.is_file() and m.stat().st_size > 0:
                return m
    raise MusicResolutionError("音訊下載完成但找不到暫存檔案。")


async def download_audio_file(track: Track) -> Path:
    """使用 yt-dlp 下載音訊到本機暫存檔，避免 ffmpeg 直連 YouTube 遭遇 403。"""
    from config import ROOT_DIR

    target = (track.webpage_url or "").strip() or normalize_search_query(track.query)
    cache_dir = ROOT_DIR / ".cache" / "music"
    try:
        return await asyncio.to_thread(_run_download_audio, target, cache_dir)
    except MusicResolutionError:
        raise
    except Exception as exc:
        raise MusicResolutionError(f"下載音訊失敗：{exc}") from exc
