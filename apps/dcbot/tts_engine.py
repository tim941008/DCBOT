"""中文 TTS 語音合成與課表口語播報稿轉換模組。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import uuid

from config import ROOT_DIR
from timetable_service import (
    SCHOOL_PERIOD_MINUTES,
    detect_school,
    format_minutes,
    node_to_intervals,
    normalize_course,
)

DEFAULT_VOICE = "zh-TW-HsiaoChenNeural"
MAX_TTS_CHARS = 150
DEFAULT_TTS_CACHE_DIR = ROOT_DIR / ".cache" / "tts"

_TAIPEI_TZ = timezone(timedelta(hours=8))

_WEEKDAY_CODE_BY_INDEX: tuple[str, ...] = ("M", "T", "W", "R", "F", "S", "U")

_WEEKDAY_LABELS: dict[str, str] = {
    "M": "星期一",
    "T": "星期二",
    "W": "星期三",
    "R": "星期四",
    "F": "星期五",
    "S": "星期六",
    "U": "星期日",
}

_WEEKDAY_ALIASES: dict[str, str] = {
    "M": "M",
    "MON": "M",
    "MONDAY": "M",
    "一": "M",
    "週一": "M",
    "周一": "M",
    "星期一": "M",
    "禮拜一": "M",
    "T": "T",
    "TUE": "T",
    "TUESDAY": "T",
    "二": "T",
    "週二": "T",
    "周二": "T",
    "星期二": "T",
    "禮拜二": "T",
    "W": "W",
    "WED": "W",
    "WEDNESDAY": "W",
    "三": "W",
    "週三": "W",
    "周三": "W",
    "星期三": "W",
    "禮拜三": "W",
    "R": "R",
    "THU": "R",
    "THURSDAY": "R",
    "四": "R",
    "週四": "R",
    "周四": "R",
    "星期四": "R",
    "禮拜四": "R",
    "F": "F",
    "FRI": "F",
    "FRIDAY": "F",
    "五": "F",
    "週五": "F",
    "周五": "F",
    "星期五": "F",
    "禮拜五": "F",
    "S": "S",
    "SAT": "S",
    "SATURDAY": "S",
    "六": "S",
    "週六": "S",
    "周六": "S",
    "星期六": "S",
    "禮拜六": "S",
    "U": "U",
    "SUN": "U",
    "SUNDAY": "U",
    "日": "U",
    "天": "U",
    "週日": "U",
    "週天": "U",
    "周日": "U",
    "周天": "U",
    "星期日": "U",
    "星期天": "U",
    "禮拜日": "U",
    "禮拜天": "U",
}

_SCHOOL_SPEECH_LABELS: dict[str, str] = {
    "NTUST": "",
    "NTU": "台大",
    "NTNU": "師大",
}

_CN_ORDINALS: tuple[str, ...] = (
    "",
    "一",
    "二",
    "三",
    "四",
    "五",
    "六",
    "七",
    "八",
    "九",
    "十",
)

# 臺科大 / 台大 / 師大相鄰節次之間最大下課間隔為 20 分鐘（例如第 2-3 節、第 7-8 節、師大第 10-A 節）
_MAX_CONSECUTIVE_GAP_MINUTES = 20

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:https?://|www\.)[^)]+\)", re.IGNORECASE)
_URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>()\[\]\"'，。！？；：、】）]+", re.IGNORECASE)
_DISCORD_TOKEN_RE = re.compile(
    r"<a?:[a-zA-Z0-9_]+:\d+>|<@!?\d+>|<@&\d+>|<#\d+>|<t:\d+(?::[A-Za-z])?>"
)
_CODE_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*")
_MD_LINE_PREFIX_RE = re.compile(r"(?m)^[\t ]*(?:#{1,6}|>+)\s*")
_MD_BULLET_PREFIX_RE = re.compile(r"(?m)^[\t ]*[-+*]\s+")
_MD_INLINE_RE = re.compile(r"\*\*|__|~~|\|\||[`#>*]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200d\ufeff]")
_WHITESPACE_RE = re.compile(r"\s+")


def clean_tts_text(text: str, *, max_chars: int = MAX_TTS_CHARS) -> str:
    """清理不適合語音朗讀的網址、Discord 標記與 Markdown 符號，並優雅截斷。"""
    if text is None:
        return ""
    cleaned = str(text)
    if not cleaned.strip():
        return ""

    # 1. 移除控制字元與零寬字元
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned)

    # 2. Markdown 超連結保留顯示文字，其餘裸網址直接移除
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _URL_RE.sub(" ", cleaned)

    # 3. 移除 Discord mention、頻道、時間戳與自訂 emoji 標記
    cleaned = _DISCORD_TOKEN_RE.sub(" ", cleaned)

    # 4. 移除 Markdown 語法符號
    cleaned = _CODE_FENCE_RE.sub(" ", cleaned)
    cleaned = _MD_LINE_PREFIX_RE.sub("", cleaned)
    cleaned = _MD_BULLET_PREFIX_RE.sub("", cleaned)
    cleaned = _MD_INLINE_RE.sub("", cleaned)
    # 僅移除成對或邊界的單底線（避免誤刪課號或英文識別字中的底線）
    cleaned = re.sub(r"(?<!\w)_|_(?!\w)", "", cleaned)

    # 5. 收斂換行與多餘空白
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return ""

    limit = int(max_chars)
    if limit <= 0:
        return ""
    if len(cleaned) <= limit:
        return cleaned

    return _truncate_gracefully(cleaned, limit)


def _truncate_gracefully(text: str, max_chars: int) -> str:
    """於字元邊界優雅截斷長文字，優先停在句末或子句標點，避免切出亂碼。"""
    if len(text) <= max_chars:
        return text
    if max_chars == 1:
        return text[:1]

    window = text[:max_chars]
    min_cut = max_chars // 2

    # 優先在後半段找句末標點直接截斷（不加刪節號）
    for idx in range(len(window) - 1, min_cut - 1, -1):
        if window[idx] in "。！？.!?":
            return window[: idx + 1].strip()

    # 其次在後半段找子句標點或空白並補上刪節號
    for idx in range(min(len(window) - 1, max_chars - 1), min_cut - 1, -1):
        if window[idx] in "，；、,; ":
            prefix = window[:idx].rstrip("，；、,; ")
            if prefix:
                return f"{prefix}…"

    # 最後直接切在字元邊界並補上刪節號
    prefix = text[: max_chars - 1].rstrip()
    return f"{prefix}…" if prefix else text[:max_chars]


async def synthesize_tts(
    text: str,
    *,
    voice: str = DEFAULT_VOICE,
    output_dir: Path | None = None,
) -> Path:
    """使用 edge-tts 將文字合成為 MP3 檔案並回傳其路徑。"""
    cleaned = clean_tts_text(text)
    if not cleaned:
        raise ValueError("TTS 合成失敗：清理後的文字為空。")

    target_dir = Path(output_dir) if output_dir is not None else DEFAULT_TTS_CACHE_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = target_dir / f"tts_{uuid.uuid4().hex}.mp3"

    import edge_tts
    from config import get_proxy_url

    proxy = get_proxy_url()
    if proxy:
        communicator = edge_tts.Communicate(cleaned, voice, proxy=proxy)
    else:
        communicator = edge_tts.Communicate(cleaned, voice)
    await communicator.save(str(out_path))
    return out_path


def _normalize_weekday(weekday: str = "") -> tuple[str, str, bool]:
    """解析星期輸入，回傳 (day_code, 中文星期名稱, 是否為預設今天)。"""
    raw = str(weekday or "").strip()
    if not raw:
        now_taipei = datetime.now(_TAIPEI_TZ)
        code = _WEEKDAY_CODE_BY_INDEX[now_taipei.weekday()]
        return code, _WEEKDAY_LABELS[code], True

    key = raw.upper()
    code = _WEEKDAY_ALIASES.get(key)
    if code is None:
        raise ValueError(f"不支援的星期格式：{weekday!r}")
    return code, _WEEKDAY_LABELS[code], False


def _ordinal_zh(index: int) -> str:
    if 1 <= index < len(_CN_ORDINALS):
        return _CN_ORDINALS[index]
    return str(index)


def _merge_consecutive_intervals(intervals: list) -> list[tuple[int, int]]:
    """將同一門課在同日的連續節次合併為 (start_min, end_min) 清單。"""
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda iv: (iv.start_min, iv.end_min))
    merged: list[tuple[int, int]] = []
    cur_start = ordered[0].start_min
    cur_end = ordered[0].end_min

    for iv in ordered[1:]:
        if iv.start_min <= cur_end + _MAX_CONSECUTIVE_GAP_MINUTES:
            cur_end = max(cur_end, iv.end_min)
        else:
            merged.append((cur_start, cur_end))
            cur_start = iv.start_min
            cur_end = iv.end_min
    merged.append((cur_start, cur_end))
    return merged


def format_timetable_speech(courses: list[dict], weekday: str = "") -> str:
    """將個人課表轉換為指定星期的自然繁體中文口語播報稿。"""
    day_code, day_label, is_today = _normalize_weekday(weekday)
    prefix = f"你今天{day_label}" if is_today else f"你{day_label}"

    sessions: list[dict] = []
    for raw_course in courses or []:
        if not isinstance(raw_course, dict):
            continue
        norm = normalize_course(raw_course)
        school = norm["school"] if norm["school"] in SCHOOL_PERIOD_MINUTES else detect_school(norm["course_no"])
        day_intervals = [
            iv
            for iv in node_to_intervals(norm["node"], school=school, course_no=norm["course_no"])
            if iv.day == day_code
        ]
        if not day_intervals:
            continue

        course_name = norm["course_name"] or norm["course_no"] or "未命名課程"
        room = norm["room"]
        course_key = norm["course_no"] or course_name

        for start_min, end_min in _merge_consecutive_intervals(day_intervals):
            sessions.append(
                {
                    "start_min": start_min,
                    "end_min": end_min,
                    "course_key": course_key,
                    "course_name": course_name,
                    "room": room,
                    "school": school,
                }
            )

    if not sessions:
        return f"{prefix}沒有排課，好好休息吧！"

    sessions.sort(key=lambda item: (item["start_min"], item["end_min"], item["course_name"]))
    course_count = len({item["course_key"] for item in sessions})

    parts = [f"{prefix}共有 {course_count} 門課。"]
    for idx, session in enumerate(sessions, start=1):
        start_str = format_minutes(session["start_min"])
        end_str = format_minutes(session["end_min"])
        school_label = _SCHOOL_SPEECH_LABELS.get(session["school"], "")
        course_desc = f"{school_label}{session['course_name']}" if school_label else session["course_name"]
        segment = f"第{_ordinal_zh(idx)}堂 {start_str} 到 {end_str}，{course_desc}"
        if session["room"]:
            segment += f"，教室 {session['room']}"
        segment += "。"
        parts.append(segment)

    return "".join(parts)
