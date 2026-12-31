import asyncio
import io
import logging
import re
import time
from math import ceil
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands

from chat_agent import run_chat_turn
from chat_context import (
    clear_channel_file_context,
    get_channel_file_context,
    save_channel_file_context,
)
from chat_memory import default_chat_memory
from chat_tools import ChatToolRuntime
from config import (
    ADMIN_NOTIFY_USER_ID,
    COURSE_SELECTION_URL,
    COURSE_SEMESTER,
    get_proxy_url,
    is_voice_enabled,
)
from course_api import (
    build_course_payload,
    build_edu_tree,
    close_course_api_session,
    fetch_course_classes,
    fetch_course_data,
    fetch_merge_courses,
    load_edu_tree,
    normalize_course_no,
    resolve_edu_input,
    suggest_edu_code_choices,
)
from course_search import (
    COURSE_NO_RE,
    autocomplete_course_choices,
    autocomplete_query_choices,
    catalog,
    query_from_parsed,
    run_search,
    seat_info,
)
from database import (
    check_supabase_connection,
    delete_tracking_record,
    delete_user_chat_history,
    get_course_tracker_counts,
    get_recent_course_snapshots,
    get_tracking_record,
    get_tracking_stats,
    get_user_tracking_records,
    insert_tracking_record,
    update_tracking_fields,
)
from file_reader import (
    UnsupportedFileError,
    get_attachment_size_limit,
    parse_uploaded_file,
)
from filter_utils import (
    extract_slot_codes,
    find_time_conflicts,
    get_target_periods,
    has_slot_conflict,
    is_course_match,
)
from formatters import (
    create_course_embed,
    create_syllabus_embed,
    format_course_status,
    format_search_results,
)
from gemini_client import get_active_gemini_model, parse_course_query
from music_resolver import (
    MusicResolutionError,
    fetch_playlist_tracks,
    is_playlist_url,
    search_track,
    search_tracks,
)
from scheduler import (
    MAX_GROUPS,
    MAX_SECTIONS_PER_GROUP,
    SORT_MODES,
    ScheduleGroup,
    ScheduleResult,
    describe_option,
    generate_schedules,
    parse_schedule_request,
    section_from_course,
)
from syllabus_service import analyze_syllabus
from tat_import import match_catalog_courses, recognize_timetable_screenshot
from telemetry import configure_telemetry_supabase, record_event
from timetable import PIL_AVAILABLE, render_timetable_png, render_timetable_text
from timetable_renderer import (
    PIL_AVAILABLE as RENDERER_PIL_AVAILABLE,
    get_font_status,
    load_background_image,
    render_weekly_timetable,
    save_background_image,
)
from timetable_service import (
    configure_supabase as configure_timetable_supabase,
    default_store as timetable_store,
    filter_non_conflicting_courses,
    find_course_conflicts,
    import_edu_required,
)
from tts_engine import clean_tts_text, format_timetable_speech
from ui_views import (
    ChatActionView,
    CourseSearchView,
    HelpView,
    ImportCoursesToTimetableView,
    MusicDashboardView,
    MusicSearchPickerView,
    OnboardingView,
    PersistentCourseActionButton,
    SettingsDashboardView,
    TimetableDashboardView,
    TrackingDashboardView,
    VoiceStatusView,
    build_help_embed,
    build_music_dashboard_embed,
    build_music_search_embed,
    build_onboarding_embed,
    build_user_settings_embed,
    configure_persistent_runtime,
    show_class_timetable,
)
from user_settings import (
    configure_supabase as configure_user_settings_supabase,
    delete_user_settings,
    get_effective_semester,
    get_effective_timetable_theme,
    get_user_settings,
    validate_semester,
    upsert_user_settings,
)
from voice_service import (
    FfmpegNotFoundError,
    VoiceServiceError,
    should_auto_leave,
    voice_manager,
)
import monitor

logger = logging.getLogger(__name__)

PAGE_SIZE = 3
CHAT_MESSAGE_LIMIT = 1900
MAX_IMAGE_BYTES = 8 * 1024 * 1024
ALLOWED_IMAGE_MIME_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
MAX_SCHEDULE_OPTIONS = 25
_COURSE_NO_RE = re.compile(r"^[A-Z]{2,4}\d{3,}[A-Z0-9]*$")


def _safe_positive_int(value, default: int = 1) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _truthy(value) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on", "開", "啟用", "是"}


def _is_notify_enabled(record: dict) -> bool:
    return str(record.get("notify_enabled", "true")).strip().lower() not in {"false", "0", "no", "off"}


def _course_remaining(course: dict) -> tuple[int, int, int]:
    seats = seat_info(course)
    return seats.enrolled, seats.capacity, seats.remaining


def _course_time(course: dict) -> str:
    return str(course.get("Node") or course.get("Time") or "未定")


def _record_note(record: dict) -> str:
    note = str(record.get("note") or "").strip()
    return f" | 備註：{note}" if note else ""


def _guess_image_mime(attachment: discord.Attachment) -> str | None:
    content_type = (attachment.content_type or "").split(";")[0].strip().lower()
    if content_type in ALLOWED_IMAGE_MIME_TYPES:
        return content_type
    filename = (attachment.filename or "").lower()
    if filename.endswith(".png"):
        return "image/png"
    if filename.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if filename.endswith(".webp"):
        return "image/webp"
    if filename.endswith(".gif"):
        return "image/gif"
    return None


async def _fetch_first_course(course_no: str) -> dict | None:
    courses = await fetch_course_data(build_course_payload(course_no=course_no))
    return courses[0] if courses else None


async def _resolve_course(course_no: str, *, prefer_live: bool = False) -> dict | None:
    normalized = normalize_course_no(course_no)
    if not normalized:
        return None
    if not prefer_live:
        cached = catalog.get_course(normalized)
        if cached:
            return cached
    live = await _fetch_first_course(normalized)
    if live:
        return live
    return catalog.get_course(normalized)


async def _hydrate_personal_courses(courses: list[dict]) -> list[dict]:
    """補齊從 Supabase user_timetables 讀回、尚未具備完整節次／課名資料的課程欄位，並保留 source 標記。"""
    if not courses:
        return []
    needs_lookup = [c for c in courses if not (c.get("node") and c.get("course_name"))]
    if not needs_lookup:
        return courses

    resolved_list = await asyncio.gather(
        *[_resolve_course(c.get("course_no", "")) for c in needs_lookup],
        return_exceptions=True,
    )
    resolved_map: dict[str, dict] = {}
    for orig, res in zip(needs_lookup, resolved_list):
        if isinstance(res, dict):
            resolved_map[normalize_course_no(orig.get("course_no", ""))] = res

    hydrated: list[dict] = []
    for item in courses:
        cno = normalize_course_no(item.get("course_no", ""))
        live = resolved_map.get(cno)
        if live:
            merged = dict(item)
            merged["course_name"] = item.get("course_name") or live.get("CourseName") or cno
            merged["node"] = item.get("node") or live.get("Node") or live.get("Time") or ""
            merged["room"] = item.get("room") or live.get("ClassRoomNo") or live.get("Room") or ""
            merged["teacher"] = item.get("teacher") or live.get("CourseTeacher") or ""
            merged["credit"] = item.get("credit") or live.get("CreditPoint") or ""
            if item.get("source"):
                merged["source"] = item["source"]
            hydrated.append(merged)
        else:
            hydrated.append(dict(item))
    return hydrated


async def _build_full_syllabus_embed(course: dict, *, force_refresh: bool = False) -> discord.Embed:
    """優先以 coursedetials 解析完整課綱，並並行取得 MergeCourse 與 courseclasses 資訊。"""
    course_no = normalize_course_no(course.get("CourseNo", ""))
    analysis_task = analyze_syllabus(course, force_refresh=force_refresh, fetch_details=True)
    merge_task = fetch_merge_courses(COURSE_SEMESTER, course_no) if course_no else asyncio.sleep(0, result=[])
    classes_task = fetch_course_classes(COURSE_SEMESTER, course_no) if course_no else asyncio.sleep(0, result=[])
    analysis, merge_res, classes_res = await asyncio.gather(
        analysis_task,
        merge_task,
        classes_task,
        return_exceptions=True,
    )
    if isinstance(analysis, Exception):
        raise analysis
    merge_courses = merge_res if isinstance(merge_res, list) else []
    course_classes = classes_res if isinstance(classes_res, list) else []
    return create_syllabus_embed(
        course,
        analysis,
        merge_courses=merge_courses,
        course_classes=course_classes,
    )


def _build_user_settings_embed(settings: dict, title: str = "⚙️ 個人設定") -> discord.Embed:
    embed = discord.Embed(title=title, color=discord.Color.blurple())
    edu_code = settings.get("edu_code") or "（未設定）"
    dept_label = settings.get("dept_label") or edu_code
    open_class = settings.get("open_class") or "不分班"
    suffix = settings.get("student_id_suffix") or "（未設定）"
    grade = settings.get("grade") or "（未指定）"
    exclude_ext = "排除外校課" if settings.get("exclude_external") else "包含外校課"
    embed.add_field(name="🎓 系級", value=f"{dept_label}（`{edu_code}`）" if edu_code != "（未設定）" else "（未設定）", inline=False)
    embed.add_field(name="年級／班別", value=f"{grade}｜{open_class}", inline=True)
    embed.add_field(name="學號後兩碼", value=f"`{suffix}`" if suffix != "（未設定）" else suffix, inline=True)
    embed.add_field(name="查課範圍", value=exclude_ext, inline=True)
    if settings.get("updated_at"):
        embed.set_footer(text=f"最後更新 {settings['updated_at']}｜僅你本人可見")
    return embed


async def _handle_syllabus_button(interaction: discord.Interaction, course: dict) -> None:
    """CourseSearchView 大綱按鈕回呼：解析課程大綱並以私密 Embed 回覆。"""
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)
    target = dict(course)
    course_no = normalize_course_no(target.get("CourseNo", ""))
    if course_no and not str(target.get("Contents") or "").strip():
        live = await _fetch_first_course(course_no)
        if live:
            target = live
    embed = await _build_full_syllabus_embed(target)
    await interaction.followup.send(embed=embed, ephemeral=True)


async def _get_user_occupied_slots(supabase, user_id: str) -> set[str]:
    records = get_user_tracking_records(supabase, user_id)
    if not records:
        return set()
    tasks = [_fetch_first_course(normalize_course_no(item.get("course_no", ""))) for item in records]
    courses = await asyncio.gather(*tasks, return_exceptions=True)
    occupied: set[str] = set()
    for course in courses:
        if isinstance(course, dict):
            occupied.update(extract_slot_codes(_course_time(course)))
    return occupied


def _extract_catalog_courses_from_text(*texts: str) -> list[dict]:
    """用 COURSE_NO_RE 掃描文字中的課號，回傳存在於本地課程目錄的有效課程清單（去重保序）。"""
    matched: list[dict] = []
    seen: set[str] = set()
    for text in texts:
        if not text:
            continue
        for match in COURSE_NO_RE.finditer(text):
            raw_no = match.group(1).upper()
            if not re.search(r"[A-Z]", raw_no) or raw_no in seen:
                continue
            course = catalog.get_course(raw_no)
            if course:
                seen.add(raw_no)
                matched.append(course)
    return matched


def _chat_reply_chunks(message: str) -> list[str]:
    chunks: list[str] = []
    remaining = message
    while remaining:
        chunk = remaining[:CHAT_MESSAGE_LIMIT]
        if len(remaining) > CHAT_MESSAGE_LIMIT:
            split_at = chunk.rfind("\n")
            if split_at > 0:
                chunk = chunk[:split_at]
        chunks.append(chunk)
        remaining = remaining[len(chunk):].lstrip("\n")
    return chunks


async def _send_chat_reply_via(send_fn, message: str, *, view=None, reference=None, files=None):
    """以任意 send 函式送出 /聊 形式回覆（embed 分段）；reference 只掛第一段。"""
    chunks = _chat_reply_chunks(message)
    last_msg = None
    for idx, chunk in enumerate(chunks):
        is_last = idx == len(chunks) - 1
        embed = discord.Embed(
            title="💬 AI 助理" if idx == 0 else None,
            description=chunk,
            color=discord.Color.blurple(),
        )
        if len(chunks) > 1:
            embed.set_footer(text=f"{idx + 1}/{len(chunks)}")
        kwargs: dict = {"embed": embed, "allowed_mentions": discord.AllowedMentions.none()}
        if idx == 0 and reference is not None:
            kwargs["reference"] = reference
            kwargs["mention_author"] = False
        if is_last and view is not None:
            kwargs["view"] = view
        if is_last and files:
            kwargs["files"] = [
                discord.File(io.BytesIO(data), filename=name) for name, data in files
            ]
        sent = await send_fn(**kwargs)
        if is_last:
            last_msg = sent
    return last_msg


async def _send_chat_reply(
    interaction: discord.Interaction,
    message: str,
    *,
    view: discord.ui.View | None = None,
    files=None,
) -> discord.Message | None:
    async def _send(**kwargs):
        if view is not None and kwargs.get("view") is view:
            kwargs["wait"] = True
        return await interaction.followup.send(**kwargs)

    return await _send_chat_reply_via(_send, message, view=view, files=files)


CHAT_GREETING = (
    "嗨！直接跟我說就好，例如：\n"
    "• 「這週有什麼作業要交」\n"
    "• 「週四下午不衝堂的人文通識」\n"
    "• 「幫我追蹤作業系統」\n"
    "也可以傳 PDF／截圖給我看；群組裡 @我、私訊直接聊。"
)

CHAT_BUSY_TEXT = "⏳ 上一則還在處理，稍等一下再問我。"


def chat_trigger_text(
    content: str,
    *,
    is_dm: bool,
    author_is_bot: bool,
    bot_user_id: int | None,
    mentioned_ids,
) -> str | None:
    """判斷訊息是否觸發 AI 對話；觸發時回傳剝除 @機器人 後的文字（可為空字串）。

    私訊直接觸發；群組只有 @機器人 才觸發；bot 訊息一律忽略。
    """
    if author_is_bot or bot_user_id is None:
        return None
    if not is_dm and bot_user_id not in set(mentioned_ids or ()):
        return None
    text = re.sub(rf"<@!?{bot_user_id}>", "", content or "")
    return text.strip()


class ChatCooldown:
    """每位使用者同時只跑一個 AI 請求，且兩次開始至少間隔 min_interval 秒。"""

    def __init__(self, min_interval: float = 2.0):
        self.min_interval = min_interval
        self._busy: set[int] = set()
        self._last_start: dict[int, float] = {}

    def try_acquire(self, user_id: int, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if user_id in self._busy:
            return False
        if now - self._last_start.get(user_id, float("-inf")) < self.min_interval:
            return False
        self._busy.add(user_id)
        self._last_start[user_id] = now
        return True

    def release(self, user_id: int) -> None:
        self._busy.discard(user_id)


async def _format_tracking_page(
    records: list[dict],
    page: int,
    tracker_counts: dict[str, int] | None = None,
) -> str:
    if not records:
        return "📭 追蹤清單是空的。用 `/查課` 找課後點「🔔 追蹤」加入。"

    counts = tracker_counts or {}
    total_pages = max(1, ceil(len(records) / PAGE_SIZE))
    page = min(max(page, 0), total_pages - 1)
    start = page * PAGE_SIZE
    page_records = records[start:start + PAGE_SIZE]

    tasks = [
        fetch_course_data(build_course_payload(course_no=normalize_course_no(item.get("course_no", ""))))
        for item in page_records
    ]
    course_results = await asyncio.gather(*tasks, return_exceptions=True)

    lines = [f"🔔 **追蹤清單**（共 {len(records)} 門｜第 {page + 1}/{total_pages} 頁）\n"]
    for item, courses in zip(page_records, course_results):
        course_no = normalize_course_no(item.get("course_no", ""))
        course_name = item.get("course_name", "未知課程")
        auto_remove = "｜通知後移除" if _truthy(item.get("auto_remove", False)) else ""
        wishlist = "｜⭐ 收藏" if _truthy(item.get("is_wishlist", False)) else ""
        notify_disabled = "｜🔕 不通知" if not _is_notify_enabled(item) else ""
        threshold = _safe_positive_int(item.get("notify_threshold", 1), default=1)
        threshold_tag = f"｜門檻 ≥{threshold}" if threshold > 1 else ""
        heat_count = counts.get(course_no, 0)
        heat_tag = f"｜🔥 {heat_count} 人追蹤" if heat_count > 1 else ""

        if isinstance(courses, Exception) or not courses:
            lines.append(
                f"• **{course_name}** `{course_no}`｜⚠️ 名額查詢失敗"
                f"{threshold_tag}{auto_remove}{wishlist}{notify_disabled}{heat_tag}{_record_note(item)}\n"
            )
            continue

        course = courses[0]
        current, maximum, _ = _course_remaining(course)
        status = format_course_status(current, maximum)
        lines.append(
            f"• **{course_name}** `{course_no}`｜👥 {current}/{maximum}｜{status}"
            f"{threshold_tag}{auto_remove}{wishlist}{notify_disabled}{heat_tag}{_record_note(item)}\n"
        )
    return "".join(lines)


class CourseTrackView(discord.ui.View):
    def __init__(self, supabase, course: dict, course_no: str, author_id: int):
        super().__init__(timeout=180.0)
        self.supabase = supabase
        self.course = course
        self.course_no = course_no
        self.author_id = author_id
        self.add_item(discord.ui.Button(label="前往選課系統", style=discord.ButtonStyle.link, url=COURSE_SELECTION_URL))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此按鈕。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="加追蹤", style=discord.ButtonStyle.green)
    async def add_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        course_name = self.course.get("CourseName", "未知課程")
        success = insert_tracking_record(
            self.supabase,
            str(interaction.user.id),
            self.course_no,
            course_name,
            notify_threshold=1,
        )
        local_ok = monitor.register_tracking_subscription(str(interaction.user.id), self.course_no, course_name)
        if success or local_ok:
            await interaction.followup.send(
                f"📌 已將 **{course_name} ({self.course_no})** 加入你的追蹤清單。",
                ephemeral=True,
            )
        else:
            await interaction.followup.send("⚠️ 加入失敗或已存在於追蹤清單。", ephemeral=True)

    @discord.ui.button(label="刪追蹤", style=discord.ButtonStyle.red)
    async def remove_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        deleted = delete_tracking_record(self.supabase, str(interaction.user.id), self.course_no)
        local_deleted = monitor.unregister_tracking_subscription(str(interaction.user.id), self.course_no)
        if deleted or local_deleted:
            await interaction.followup.send(
                f"🗑️ 已將課號 **{self.course_no}** 從你的追蹤清單移除。",
                ephemeral=True,
            )
        else:
            await interaction.followup.send("❓ 移除失敗或清單中不存在該課程。", ephemeral=True)


class AddTrackingButton(discord.ui.Button):
    def __init__(self, supabase, course: dict, course_no: str, author_id: int):
        label = course_no if len(course_no) <= 70 else course_no[:67] + "..."
        super().__init__(label=f"加追蹤 {label}", style=discord.ButtonStyle.green)
        self.supabase = supabase
        self.course = course
        self.course_no = course_no
        self.author_id = author_id

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此按鈕。", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        course_name = self.course.get("CourseName", "未知課程")
        success = insert_tracking_record(self.supabase, str(interaction.user.id), self.course_no, course_name)
        local_ok = monitor.register_tracking_subscription(str(interaction.user.id), self.course_no, course_name)
        if success or local_ok:
            await interaction.followup.send(
                f"📌 已將 **{course_name} ({self.course_no})** 加入你的追蹤清單。",
                ephemeral=True,
            )
        else:
            await interaction.followup.send("⚠️ 加入失敗或已存在於追蹤清單。", ephemeral=True)


class SearchTrackingView(discord.ui.View):
    def __init__(
        self,
        supabase,
        courses: list[dict],
        author_id: int,
        keyword: str,
        page: int = 0,
        tracker_counts: dict[str, int] | None = None,
    ):
        super().__init__(timeout=180.0)
        self.supabase = supabase
        self.courses = courses
        self.author_id = author_id
        self.keyword = keyword
        self.tracker_counts = tracker_counts or {}
        self.total_pages = max(1, ceil(len(courses) / PAGE_SIZE))
        self.page = min(max(page, 0), self.total_pages - 1)
        self._build_items()

    def _build_items(self) -> None:
        self.clear_items()
        start = self.page * PAGE_SIZE
        for course in self.courses[start:start + PAGE_SIZE]:
            course_no = normalize_course_no(course.get("CourseNo", ""))
            button = AddTrackingButton(self.supabase, course, course_no, self.author_id)
            self.add_item(button)

        prev_button = discord.ui.Button(label="上一頁", style=discord.ButtonStyle.gray, disabled=self.page <= 0, row=1)
        next_button = discord.ui.Button(
            label="下一頁",
            style=discord.ButtonStyle.gray,
            disabled=self.page >= self.total_pages - 1,
            row=1,
        )
        prev_button.callback = self._prev_page_callback
        next_button.callback = self._next_page_callback
        self.add_item(prev_button)
        self.add_item(next_button)

    async def _prev_page_callback(self, interaction: discord.Interaction) -> None:
        await self._change_page(interaction, self.page - 1)

    async def _next_page_callback(self, interaction: discord.Interaction) -> None:
        await self._change_page(interaction, self.page + 1)

    async def _change_page(self, interaction: discord.Interaction, page: int) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此按鈕。", ephemeral=True)
            return

        self.page = min(max(page, 0), self.total_pages - 1)
        self._build_items()
        content = format_search_results(
            self.courses,
            self.keyword,
            self.page,
            PAGE_SIZE,
            tracker_counts=self.tracker_counts,
        )
        await interaction.response.edit_message(content=content, view=self)


class TrackingSettingsModal(discord.ui.Modal, title="編輯課程備註與通知門檻"):
    def __init__(self, supabase, user_id: str, course_no: str, current_note: str, current_threshold: int):
        super().__init__()
        self.supabase = supabase
        self.user_id = user_id
        self.course_no = course_no

        self.note_input = discord.ui.TextInput(
            label="個人備註（留空可清除）",
            default=current_note[:200],
            required=False,
            max_length=200,
            placeholder="例如：優先選、必選通識、作業少",
        )
        self.threshold_input = discord.ui.TextInput(
            label="名額通知門檻（剩餘 ≥ N 才通知）",
            default=str(max(1, current_threshold)),
            required=False,
            max_length=4,
            placeholder="1",
        )
        self.add_item(self.note_input)
        self.add_item(self.threshold_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        fields: dict = {"note": str(self.note_input.value or "").strip()}
        raw_threshold = str(self.threshold_input.value or "").strip()
        if raw_threshold:
            if not raw_threshold.isdigit() or int(raw_threshold) < 1:
                await interaction.response.send_message("⚠️ 通知門檻請輸入大於等於 1 的正整數。", ephemeral=True)
                return
            fields["notify_threshold"] = int(raw_threshold)

        updated = update_tracking_fields(self.supabase, self.user_id, self.course_no, fields)
        if updated:
            await interaction.response.send_message(
                f"✅ 已更新 **{self.course_no}** 的備註／通知門檻設定。",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "⚠️ 無法更新設定（請確認 Supabase `tracking_list` 是否已建立 `note` / `notify_threshold` 欄位）。",
                ephemeral=True,
            )


class TrackingCourseSettingsView(discord.ui.View):
    def __init__(self, supabase, record: dict, author_id: int):
        super().__init__(timeout=180.0)
        self.supabase = supabase
        self.record = dict(record)
        self.author_id = author_id
        self.course_no = normalize_course_no(record.get("course_no", ""))
        self.course_name = record.get("course_name", "未知課程")
        self._sync_button_labels()

    def _sync_button_labels(self) -> None:
        notify_on = _is_notify_enabled(self.record)
        auto_rm = _truthy(self.record.get("auto_remove", False))
        wishlist = _truthy(self.record.get("is_wishlist", False))

        self.toggle_notify_btn.label = f"通知：{'開啟' if notify_on else '關閉'}"
        self.toggle_notify_btn.style = discord.ButtonStyle.green if notify_on else discord.ButtonStyle.gray
        self.toggle_auto_remove_btn.label = f"通知後自動移除：{'開' if auto_rm else '關'}"
        self.toggle_wishlist_btn.label = f"想選清單：{'是' if wishlist else '否'}"

    def _summary_text(self) -> str:
        notify_on = "開啟" if _is_notify_enabled(self.record) else "關閉"
        auto_rm = "開啟" if _truthy(self.record.get("auto_remove", False)) else "關閉"
        wishlist = "是" if _truthy(self.record.get("is_wishlist", False)) else "否"
        threshold = _safe_positive_int(self.record.get("notify_threshold", 1), default=1)
        note = str(self.record.get("note") or "").strip() or "（無）"
        return (
            f"⚙️ **課程設定：{self.course_name} ({self.course_no})**\n"
            f"- 名額通知：{notify_on}（剩餘 ≥ {threshold}）\n"
            f"- 通知後自動移除：{auto_rm}\n"
            f"- 想選清單／收藏：{wishlist}\n"
            f"- 備註：{note}"
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此面板。", ephemeral=True)
            return False
        return True

    async def _toggle_field(self, interaction: discord.Interaction, field_name: str, new_value: bool) -> None:
        await interaction.response.defer()
        updated = update_tracking_fields(self.supabase, str(interaction.user.id), self.course_no, {field_name: new_value})
        if not updated:
            await interaction.followup.send(
                f"⚠️ 更新 `{field_name}` 失敗，請確認 Supabase `tracking_list` 已建立該欄位。",
                ephemeral=True,
            )
            return
        self.record[field_name] = new_value
        self._sync_button_labels()
        await interaction.edit_original_response(content=self._summary_text(), view=self)

    @discord.ui.button(label="通知：開啟", style=discord.ButtonStyle.green, row=0)
    async def toggle_notify_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle_field(interaction, "notify_enabled", not _is_notify_enabled(self.record))

    @discord.ui.button(label="通知後自動移除：關", style=discord.ButtonStyle.blurple, row=0)
    async def toggle_auto_remove_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle_field(interaction, "auto_remove", not _truthy(self.record.get("auto_remove", False)))

    @discord.ui.button(label="想選清單：否", style=discord.ButtonStyle.blurple, row=0)
    async def toggle_wishlist_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle_field(interaction, "is_wishlist", not _truthy(self.record.get("is_wishlist", False)))

    @discord.ui.button(label="編輯備註與門檻", style=discord.ButtonStyle.secondary, row=1)
    async def edit_modal_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        modal = TrackingSettingsModal(
            self.supabase,
            str(interaction.user.id),
            self.course_no,
            str(self.record.get("note") or ""),
            _safe_positive_int(self.record.get("notify_threshold", 1), default=1),
        )
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="近期名額變動", style=discord.ButtonStyle.secondary, row=1)
    async def history_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        snapshots = get_recent_course_snapshots(self.supabase, self.course_no, limit=8)
        if not snapshots:
            await interaction.followup.send(
                f"📉 目前尚無 **{self.course_no}** 的名額歷史紀錄（若尚未建立 `course_snapshots` 表，可參考 README 的 SQL）。",
                ephemeral=True,
            )
            return
        lines = [f"📈 **{self.course_name} ({self.course_no}) 近期名額變動：**"]
        for snap in snapshots:
            ts = str(snap.get("recorded_at", ""))[:19].replace("T", " ")
            lines.append(f"- `{ts}`：{snap.get('enrolled')}/{snap.get('capacity')}（剩餘 {snap.get('remaining')}）")
        await interaction.followup.send("\n".join(lines), ephemeral=True)


class TrackingListView(discord.ui.View):
    def __init__(
        self,
        supabase,
        records: list[dict],
        author_id: int,
        page: int = 0,
        tracker_counts: dict[str, int] | None = None,
    ):
        super().__init__(timeout=180.0)
        self.supabase = supabase
        self.records = list(records)
        self.author_id = author_id
        self.tracker_counts = tracker_counts or {}
        self.total_pages = max(1, ceil(len(self.records) / PAGE_SIZE))
        self.page = min(max(page, 0), self.total_pages - 1)
        self.message: discord.Message | None = None
        self._build_items()

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時追蹤清單面板失敗", exc_info=True)

    def _build_items(self) -> None:
        self.clear_items()
        self.total_pages = max(1, ceil(len(self.records) / PAGE_SIZE))
        self.page = min(max(self.page, 0), self.total_pages - 1)
        start = self.page * PAGE_SIZE
        page_items = self.records[start:start + PAGE_SIZE]

        for item in page_items:
            course_no = normalize_course_no(item.get("course_no", ""))
            button = discord.ui.Button(label=f"刪追蹤 {course_no}", style=discord.ButtonStyle.red, row=0)

            async def callback(interaction: discord.Interaction, course_no=course_no):
                if interaction.user.id != self.author_id:
                    await interaction.response.send_message("只有原始使用者可操作此按鈕。", ephemeral=True)
                    return

                await interaction.response.defer()
                deleted = delete_tracking_record(self.supabase, str(interaction.user.id), course_no)
                local_deleted = monitor.unregister_tracking_subscription(str(interaction.user.id), course_no)
                if not (deleted or local_deleted):
                    await interaction.followup.send("❓ 移除失敗或清單中不存在該課程。", ephemeral=True)
                    return

                self.records = [
                    r for r in self.records if normalize_course_no(r.get("course_no", "")) != course_no
                ]
                self._build_items()
                content = await _format_tracking_page(self.records, self.page, self.tracker_counts)
                await interaction.edit_original_response(content=content, view=self if self.records else None)

            button.callback = callback
            self.add_item(button)

        prev_button = discord.ui.Button(label="上一頁", style=discord.ButtonStyle.gray, disabled=self.page <= 0, row=1)
        next_button = discord.ui.Button(
            label="下一頁",
            style=discord.ButtonStyle.gray,
            disabled=self.page >= self.total_pages - 1,
            row=1,
        )

        async def prev_callback(interaction: discord.Interaction):
            await self._change_page(interaction, self.page - 1)

        async def next_callback(interaction: discord.Interaction):
            await self._change_page(interaction, self.page + 1)

        prev_button.callback = prev_callback
        next_button.callback = next_callback
        self.add_item(prev_button)
        self.add_item(next_button)

        if page_items:
            options = [
                discord.SelectOption(
                    label=f"{item.get('course_name', '未知課程')[:60]} ({normalize_course_no(item.get('course_no', ''))})",
                    value=normalize_course_no(item.get("course_no", "")),
                    description="設定通知開關、門檻、備註或查看名額變動",
                )
                for item in page_items
            ]
            select = discord.ui.Select(placeholder="⚙️ 選擇課程進行進階設定…", options=options, row=2)

            async def select_callback(interaction: discord.Interaction):
                if interaction.user.id != self.author_id:
                    await interaction.response.send_message("只有原始使用者可操作此選單。", ephemeral=True)
                    return
                await interaction.response.defer(ephemeral=True)
                selected_no = select.values[0]
                fresh = get_tracking_record(self.supabase, str(interaction.user.id), selected_no)
                if not fresh:
                    await interaction.followup.send("❓ 找不到這門課的追蹤紀錄。", ephemeral=True)
                    return
                panel = TrackingCourseSettingsView(self.supabase, fresh, self.author_id)
                await interaction.followup.send(panel._summary_text(), view=panel, ephemeral=True)

            select.callback = select_callback
            self.add_item(select)

    async def _change_page(self, interaction: discord.Interaction, page: int) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此按鈕。", ephemeral=True)
            return
        await interaction.response.defer()
        self.page = min(max(page, 0), self.total_pages - 1)
        self._build_items()
        content = await _format_tracking_page(self.records, self.page, self.tracker_counts)
        await interaction.edit_original_response(content=content, view=self)


# ---------------------------------------------------------------------------
# 自動排課
# ---------------------------------------------------------------------------


async def _fetch_sections_for_token(token: str) -> list[dict]:
    """依課號（精確）或課名（包含）取得所有可選班別。"""
    normalized = normalize_course_no(token)
    if _COURSE_NO_RE.match(normalized):
        courses = await fetch_course_data(build_course_payload(course_no=normalized))
        exact = [c for c in courses if normalize_course_no(str(c.get("CourseNo", ""))) == normalized]
        if exact:
            return exact
    courses = await fetch_course_data(build_course_payload(course_name=token.strip()))
    keyword = token.strip().lower()
    return [c for c in courses if keyword in str(c.get("CourseName", "")).lower()]


async def _build_groups_from_request(
    raw_groups: list[list[str]],
    only_available: bool,
) -> list[ScheduleGroup]:
    async def build_one(alternatives: list[str]) -> ScheduleGroup:
        label = " | ".join(alternatives)
        results = await asyncio.gather(
            *[_fetch_sections_for_token(token) for token in alternatives],
            return_exceptions=True,
        )
        sections = []
        seen: set[str] = set()
        for result in results:
            if not isinstance(result, list):
                continue
            for course in result:
                section = section_from_course(course, label)
                if not section.course_no or section.course_no in seen:
                    continue
                if only_available and section.capacity > 0 and section.remaining <= 0:
                    continue
                seen.add(section.course_no)
                sections.append(section)
        # 名額多的班別優先，避免組合爆炸時先捨棄熱門班
        sections.sort(key=lambda s: (-s.remaining, s.course_no))
        return ScheduleGroup(label=label, sections=sections[:MAX_SECTIONS_PER_GROUP])

    return list(await asyncio.gather(*[build_one(alternatives) for alternatives in raw_groups]))


async def _build_groups_from_tracking(records: list[dict], only_available: bool) -> list[ScheduleGroup]:
    """以追蹤清單建立組別：同課名的多個課號視為同一門課的不同班別。"""
    tasks = [_fetch_first_course(normalize_course_no(item.get("course_no", ""))) for item in records]
    live_courses = await asyncio.gather(*tasks, return_exceptions=True)

    grouped: dict[str, ScheduleGroup] = {}
    for record, live in zip(records, live_courses):
        course_name = str(record.get("course_name") or "未知課程")
        group = grouped.setdefault(course_name, ScheduleGroup(label=course_name, sections=[]))
        if not isinstance(live, dict):
            continue
        section = section_from_course(live, course_name)
        if only_available and section.capacity > 0 and section.remaining <= 0:
            continue
        if all(existing.course_no != section.course_no for existing in group.sections):
            group.sections.append(section)
    return list(grouped.values())


class ScheduleCompareView(discord.ui.View):
    """逐一瀏覽排課方案並以課表圖片比較。"""

    def __init__(self, supabase, result: ScheduleResult, author_id: int, display_name: str, header: str):
        super().__init__(timeout=900.0)
        self.supabase = supabase
        self.options = result.options
        self.author_id = author_id
        self.display_name = display_name
        self.header = header
        self.index = 0
        self._build_items()

    @property
    def current(self):
        return self.options[self.index]

    def _build_items(self) -> None:
        self.clear_items()
        total = len(self.options)
        prev_button = discord.ui.Button(label="◀ 上一個", style=discord.ButtonStyle.gray, disabled=self.index <= 0)
        next_button = discord.ui.Button(
            label="下一個 ▶", style=discord.ButtonStyle.gray, disabled=self.index >= total - 1
        )
        add_button = discord.ui.Button(label="⭐ 此方案加入想選清單", style=discord.ButtonStyle.green)
        prev_button.callback = self._prev_callback
        next_button.callback = self._next_callback
        add_button.callback = self._add_wishlist_callback
        self.add_item(prev_button)
        self.add_item(next_button)
        self.add_item(add_button)

        if total > 1:
            select = discord.ui.Select(
                placeholder=f"跳到方案（目前 {self.index + 1}/{total}）",
                options=[
                    discord.SelectOption(
                        label=f"方案 {idx + 1}",
                        description=describe_option(option)[:100],
                        value=str(idx),
                        default=idx == self.index,
                    )
                    for idx, option in enumerate(self.options[:MAX_SCHEDULE_OPTIONS])
                ],
                row=1,
            )

            async def select_callback(interaction: discord.Interaction) -> None:
                await self._show(interaction, int(select.values[0]))

            select.callback = select_callback
            self.add_item(select)

    def build_content(self) -> str:
        option = self.current
        lines = [
            self.header,
            f"\n🗂️ **方案 {self.index + 1}/{len(self.options)}**：{describe_option(option)}",
        ]
        for section in sorted(option.sections, key=lambda s: s.group):
            seat = f"剩 {section.remaining}/{section.capacity}" if section.capacity > 0 else "名額未知"
            teacher = f"｜{section.teacher}" if section.teacher else ""
            time_text = section.time_str or "未定"
            lines.append(f"- **{section.course_name}** `{section.course_no}`{teacher}｜{time_text}｜{seat}")
        if option.skipped_groups:
            lines.append(f"⚠️ 此方案未排入：{'、'.join(option.skipped_groups)}")
        content = "\n".join(lines)
        if not PIL_AVAILABLE:
            content += "\n\n" + render_timetable_text(option.to_timetable_courses())
        return content[:CHAT_MESSAGE_LIMIT]

    async def render_file(self) -> discord.File | None:
        png_bytes = await asyncio.to_thread(
            render_timetable_png,
            self.current.to_timetable_courses(),
            title=f"{self.display_name} 的排課方案 {self.index + 1}/{len(self.options)}",
        )
        if not png_bytes:
            return None
        return discord.File(io.BytesIO(png_bytes), filename=f"schedule_{self.index + 1}.png")

    async def _prev_callback(self, interaction: discord.Interaction) -> None:
        await self._show(interaction, self.index - 1)

    async def _next_callback(self, interaction: discord.Interaction) -> None:
        await self._show(interaction, self.index + 1)

    async def _show(self, interaction: discord.Interaction, index: int) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此按鈕。", ephemeral=True)
            return
        await interaction.response.defer()
        self.index = min(max(index, 0), len(self.options) - 1)
        self._build_items()
        file = await self.render_file()
        await interaction.edit_original_response(
            content=self.build_content(),
            attachments=[file] if file else [],
            view=self,
        )

    async def _add_wishlist_callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此按鈕。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        user_id = str(interaction.user.id)
        added: list[str] = []
        existed: list[str] = []
        for section in self.current.sections:
            if get_tracking_record(self.supabase, user_id, section.course_no):
                existed.append(section.course_no)
                continue
            success = insert_tracking_record(
                self.supabase,
                user_id,
                section.course_no,
                section.course_name,
                is_wishlist=True,
                notify_enabled=False,
            )
            if success:
                added.append(section.course_no)
        lines = [f"⭐ 已將方案 {self.index + 1} 的 **{len(added)}** 門課加入想選清單。"]
        if existed:
            lines.append(f"已在清單中：{'、'.join(existed)}")
        failed = len(self.current.sections) - len(added) - len(existed)
        if failed:
            lines.append(f"⚠️ {failed} 門加入失敗，請稍後再試。")
        lines.append("可用 `/課表` 或 `/我的追蹤` 查看。")
        await interaction.followup.send("\n".join(lines), ephemeral=True)


_PARSE_QUERY_CACHE: dict[str, tuple[float, dict]] = {}
_PARSE_QUERY_CACHE_TTL = 600.0
_PARSE_QUERY_CACHE_MAX = 256


async def _cached_parse_course_query(query: str) -> dict:
    """快取常見自然語言查詢的解析結果（TTL 10 分鐘），降低重複呼叫 Gemini 的延遲與 503 風險。"""
    key = query.strip().lower()
    now = time.monotonic()
    cached = _PARSE_QUERY_CACHE.get(key)
    if cached is not None and (now - cached[0]) < _PARSE_QUERY_CACHE_TTL:
        return dict(cached[1])
    parsed = await parse_course_query(query)
    if len(_PARSE_QUERY_CACHE) >= _PARSE_QUERY_CACHE_MAX:
        oldest_key = min(_PARSE_QUERY_CACHE.items(), key=lambda kv: kv[1][0])[0]
        _PARSE_QUERY_CACHE.pop(oldest_key, None)
    _PARSE_QUERY_CACHE[key] = (now, dict(parsed))
    return parsed


def _format_freshness_note(outcome, elapsed_sec: float) -> str:
    """組合 /查課 結果卡片的新鮮度與耗時標示。"""
    if not outcome.api_failed and not outcome.used_catalog:
        return f"即時 API 查詢（更新於剛剛 · {elapsed_sec:.1f}s）"
    if not outcome.api_failed and outcome.used_catalog:
        return f"即時 API ＋ 本地目錄（更新於剛剛 · {elapsed_sec:.1f}s）"
    age = int(max(0, outcome.catalog_age_seconds))
    if age < 60:
        age_text = f"{age} 秒前"
    else:
        age_text = f"{age // 60} 分鐘前"
    return f"本地快取（更新於 {age_text} · 官方 API 暫時無回應）"


class CourseTrackingCog(commands.Cog):
    def __init__(self, bot: commands.Bot, supabase):
        self.bot = bot
        self.supabase = supabase
        self._chat_cooldown = ChatCooldown()

    async def _autocomplete_query(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return [
            app_commands.Choice(name=label, value=value)
            for label, value in autocomplete_query_choices(current, limit=25)
        ]

    async def _autocomplete_course(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return [
            app_commands.Choice(name=label, value=value)
            for label, value in autocomplete_course_choices(current, limit=25)
        ]

    async def _autocomplete_semester(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        base_year = int(COURSE_SEMESTER[:3]) if len(COURSE_SEMESTER) >= 3 and COURSE_SEMESTER[:3].isdigit() else 115
        candidates = []
        for yr in (base_year + 1, base_year, base_year - 1, base_year - 2):
            for term, term_label in (("2", "第2學期（下）"), ("1", "第1學期（上）")):
                code = f"{yr}{term}"
                default_tag = "｜系統預設" if code == COURSE_SEMESTER else ""
                candidates.append((f"{code}（{yr} 學年{term_label}{default_tag}）", code))
        prefix = str(current or "").strip()
        if prefix:
            candidates = [(name, val) for name, val in candidates if prefix in name or prefix in val]
        return [app_commands.Choice(name=name, value=val) for name, val in candidates[:25]]

    @app_commands.command(name="help", description="30 秒快速上手導覽與 8 大指令互動教學選單")
    async def help_command(self, interaction: discord.Interaction) -> None:
        view = HelpView(
            initial_page="home",
            supabase=self.supabase,
            semester=COURSE_SEMESTER,
            timetable_store=timetable_store,
            on_syllabus_click=_handle_syllabus_button,
        )
        await interaction.response.send_message(
            embed=build_help_embed("home"),
            view=view,
            ephemeral=False,
        )
        record_event(interaction.user.id, "view_help")
        try:
            view.message = await interaction.original_response()
        except Exception:
            logger.debug("取得 /help 原始訊息失敗", exc_info=True)

    async def _process_chat(
        self,
        *,
        user_id: int,
        channel_id: str,
        message: str,
        attachments: list,
        clear_memory: bool = False,
        empty_text: str = "⚠️ 請輸入想聊的內容或上傳圖片／檔案。",
        on_progress=None,
        guild_id: int | None = None,
        member=None,
        is_admin: bool = False,
        display_name: str = "",
    ) -> tuple[str, ChatActionView | None, list]:
        """AI 對話核心（/聊、@機器人、私訊共用）；回傳 (回覆文字, 按鈕 view, 附圖)。"""
        user_id_str = str(user_id)

        async def _clear_memory() -> None:
            clear_channel_file_context(channel_id, user_id_str)
            default_chat_memory.clear(user_id_str)
            try:
                delete_user_chat_history(self.supabase, user_id_str)
            except Exception:
                logger.debug("清除舊版 Supabase 聊天歷史失敗（可忽略）", exc_info=True)

        if clear_memory:
            await _clear_memory()
            if not message.strip() and not attachments:
                return "🗑️ 已清除你的對話記憶與檔案脈絡。", None, []

        if not message.strip() and not attachments:
            return empty_text, None, []

        binary_attachments: list[tuple[bytes, str]] = []
        has_image = False
        attached_file_context: dict | None = None
        attachment_tags: list[str] = []
        uploaded_text_sources: list[str] = []
        uploaded_file_meta: tuple[str, str] | None = None
        submission_attachments: list[tuple[str, bytes, str]] = []

        for label, attachment in attachments:
            max_bytes, limit_label = get_attachment_size_limit(
                attachment.filename or "",
                attachment.content_type,
            )
            if attachment.size > max_bytes:
                return (
                    f"⚠️ {label}「{attachment.filename}」大小超過 {limit_label} 上限，請縮小後再上傳。",
                    None,
                    [],
                )
            try:
                raw_bytes = await attachment.read()
            except Exception:
                logger.exception("讀取 Discord 附件失敗：%s", attachment.filename)
                return f"⚠️ 無法下載你上傳的{label}，請再試一次。", None, []

            submission_attachments.append(
                (attachment.filename or "uploaded_file", raw_bytes, attachment.content_type or "")
            )
            try:
                parsed_att = parse_uploaded_file(
                    attachment.filename or "uploaded_file",
                    raw_bytes,
                    content_type=attachment.content_type,
                )
            except UnsupportedFileError:
                # 讀不了內容的檔案（如 zip）仍保留：可當繳交作業的附件
                attachment_tags.append(f"[附檔：{attachment.filename}（無法讀內容，可繳交）]")
                attached_file_context = {
                    "filename": attachment.filename or "uploaded_file",
                    "kind": "file",
                    "note": "此附件無法讀取內容，但使用者可要求繳交此檔。",
                }
                continue

            if parsed_att.kind == "image" and parsed_att.raw_bytes:
                has_image = True
                binary_attachments.append((parsed_att.raw_bytes, parsed_att.mime_type))
                attachment_tags.append(f"[附圖：{parsed_att.filename}]")
                uploaded_file_meta = uploaded_file_meta or (parsed_att.filename, "image")
            elif parsed_att.kind == "pdf" and parsed_att.raw_bytes:
                binary_attachments.append((parsed_att.raw_bytes, parsed_att.mime_type))
                attached_file_context = {
                    "filename": parsed_att.filename,
                    "kind": "pdf",
                    "truncated": False,
                }
                attachment_tags.append(f"[附檔：{parsed_att.filename}]")
                uploaded_file_meta = (parsed_att.filename, "pdf")
            elif parsed_att.kind == "text":
                attached_file_context = {
                    "filename": parsed_att.filename,
                    "kind": "text",
                    "text_content": parsed_att.text_content,
                    "truncated": parsed_att.truncated,
                }
                uploaded_text_sources.append(parsed_att.text_content)
                attachment_tags.append(f"[附檔：{parsed_att.filename}]")
                uploaded_file_meta = (parsed_att.filename, "text")

        if attached_file_context is None and not has_image:
            attached_file_context = get_channel_file_context(channel_id, user_id_str)

        runtime = ChatToolRuntime(
            self.supabase,
            user_id_str,
            guild_id=guild_id,
            member=member,
            is_admin=is_admin,
            display_name=display_name,
            attachments=submission_attachments,
        )
        try:
            result = await run_chat_turn(
                message,
                default_chat_memory.get_turns(user_id_str),
                runtime,
                attachments=binary_attachments or None,
                attached_file_context=attached_file_context,
                on_progress=on_progress,
            )
        except Exception:
            logger.exception("AI 工具對話失敗")
            result = None

        if result is None or not result.text:
            # 模型沒回文字但工具已產生附圖（如課表圖）：圖照樣送出，不要丟棄
            salvage_files = list(getattr(result, "files", None) or runtime.output_files)
            if salvage_files:
                salvage_text = (
                    "🎬 MCP 教學影片如下。"
                    if any(name.endswith(".mp4") for name, _ in salvage_files)
                    else "課表圖如下。"
                )
                return salvage_text, None, salvage_files
            return (
                "⚠️ 無法取得模型回覆，可能是免費額度暫時限流或模型繁忙，請確認 GEMINI_API_KEY 後稍後再試。",
                None,
                [],
            )

        reply = result.text
        if uploaded_file_meta is not None:
            meta_name, meta_kind = uploaded_file_meta
            if uploaded_text_sources:
                save_channel_file_context(
                    channel_id,
                    user_id_str,
                    meta_name,
                    meta_kind,
                    "\n".join(uploaded_text_sources),
                    truncated=bool(attached_file_context and attached_file_context.get("truncated")),
                )
            else:
                save_channel_file_context(channel_id, user_id_str, meta_name, meta_kind, reply)

        stored_user_message = (
            f"{' '.join(attachment_tags)} {message}" if attachment_tags else message
        )
        try:
            default_chat_memory.append_turn(
                user_id_str,
                stored_user_message,
                reply,
                tool_records=result.tool_records,
            )
        except Exception:
            logger.exception("儲存對話記憶失敗")
            reply += "\n\n⚠️ 本次回覆成功，但對話記憶未能儲存。"

        response = reply
        if result.tools_used_labels:
            response += f"\n\n🔧 已查詢：{'、'.join(result.tools_used_labels)}"
        if result.pending_actions:
            blocks = []
            for action in result.pending_actions:
                block = f"• {action.label}"
                if getattr(action, "detail", ""):
                    block += f"\n{action.detail}"
                blocks.append(block)
            response += "\n\n⏳ 待確認（按下方按鈕才生效）：\n" + "\n".join(blocks)

        import_courses = None
        if attachment_tags:
            detected_courses = _extract_catalog_courses_from_text(*uploaded_text_sources, reply)
            if len(detected_courses) >= 2:
                import_courses = detected_courses

        view = ChatActionView(
            user_id,
            pending_actions=result.pending_actions,
            execute_write_fn=runtime.execute_write,
            clear_memory_fn=_clear_memory,
            import_courses=import_courses,
            show_moodle_bind_button=result.needs_moodle_binding,
            show_settings_button=result.needs_settings,
            timetable_store=timetable_store,
        )
        return response, view, list(result.files)

    @app_commands.command(name="聊", description="與 AI 助理對話：查課、作業、成績、課表、讀檔案截圖，記得上下文")
    @app_commands.describe(
        message="想聊或想問的內容，例如：這週有什麼作業／週四下午不衝堂的通識（僅清除記憶可留空）",
        image="可選：上傳圖片進行辨識或討論（PNG/JPG/WebP/GIF，8MB 內）",
        file="可選：上傳檔案讓 AI 閱讀分析（PDF/DOCX/PPTX/XLSX/XLS/ZIP/TXT/MD/CSV/JSON/程式碼，15MB 內）",
        清除記憶="可選：設為 True 以清除你的對話記憶與檔案脈絡",
    )
    async def chat_with_model(
        self,
        interaction: discord.Interaction,
        message: str = "",
        image: discord.Attachment | None = None,
        file: discord.Attachment | None = None,
        清除記憶: bool = False,
    ) -> None:
        """LLM 對話＋工具呼叫：唯讀直接查，寫入附確認按鈕，上下文存本機。"""
        await interaction.response.defer(thinking=True, ephemeral=True)
        attachments = [
            (label, att)
            for label, att in (("圖片", image), ("檔案", file))
            if att is not None
        ]
        if not self._chat_cooldown.try_acquire(interaction.user.id):
            await interaction.followup.send(CHAT_BUSY_TEXT)
            return
        try:
            guild_admin = bool(
                interaction.guild
                and isinstance(interaction.user, discord.Member)
                and interaction.user.guild_permissions.administrator
            )
            response, view, files = await self._process_chat(
                user_id=interaction.user.id,
                channel_id=str(interaction.channel_id or "dm"),
                message=message,
                attachments=attachments,
                clear_memory=清除記憶,
                guild_id=interaction.guild.id if interaction.guild else None,
                member=interaction.user if interaction.guild else None,
                is_admin=bool(
                    guild_admin
                    or (ADMIN_NOTIFY_USER_ID and str(interaction.user.id) == ADMIN_NOTIFY_USER_ID)
                ),
                display_name=interaction.user.display_name,
            )
        finally:
            self._chat_cooldown.release(interaction.user.id)
        sent_msg = await _send_chat_reply(interaction, response, view=view, files=files)
        if view is not None and sent_msg is not None:
            view.message = sent_msg

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """不用指令也能聊：私訊直接觸發，群組 @機器人 觸發。"""
        bot_user = self.bot.user
        text = chat_trigger_text(
            message.content,
            is_dm=message.guild is None,
            author_is_bot=bool(message.author.bot),
            bot_user_id=bot_user.id if bot_user else None,
            mentioned_ids=[u.id for u in message.mentions],
        )
        if text is None:
            return
        attachments = [
            (
                "圖片"
                if (att.content_type or "").startswith("image/")
                else "檔案",
                att,
            )
            for att in message.attachments
        ]
        is_dm = message.guild is None
        if not text and not attachments:
            await _send_chat_reply_via(
                message.channel.send,
                CHAT_GREETING,
                reference=None if is_dm else message,
            )
            return
        if not self._chat_cooldown.try_acquire(message.author.id):
            await _send_chat_reply_via(
                message.channel.send,
                CHAT_BUSY_TEXT,
                reference=None if is_dm else message,
            )
            return
        # 進度提示：超過 2.5 秒還沒回，先送一則狀態訊息並隨步驟更新，完成後刪除
        progress_state = {"text": "🤔 思考中…", "msg": None}

        async def _on_progress(stage: str) -> None:
            progress_state["text"] = stage
            msg = progress_state["msg"]
            if msg is not None:
                await msg.edit(content=stage)

        async def _show_progress_later() -> None:
            await asyncio.sleep(2.5)
            try:
                progress_state["msg"] = await message.channel.send(
                    progress_state["text"],
                    reference=None if is_dm else message,
                    mention_author=False,
                )
            except Exception:
                logger.debug("送出進度提示失敗（可忽略）", exc_info=True)

        progress_task = asyncio.create_task(_show_progress_later())
        try:
            async with message.channel.typing():
                guild_admin = bool(
                    message.guild
                    and isinstance(message.author, discord.Member)
                    and message.author.guild_permissions.administrator
                )
                response, view, files = await self._process_chat(
                    user_id=message.author.id,
                    channel_id=str(message.channel.id),
                    message=text,
                    attachments=attachments,
                    empty_text=CHAT_GREETING,
                    on_progress=_on_progress,
                    guild_id=message.guild.id if message.guild else None,
                    member=message.author if message.guild else None,
                    is_admin=bool(
                        guild_admin
                        or (ADMIN_NOTIFY_USER_ID and str(message.author.id) == ADMIN_NOTIFY_USER_ID)
                    ),
                    display_name=getattr(message.author, 'display_name', ''),
                )
        finally:
            self._chat_cooldown.release(message.author.id)
            progress_task.cancel()
            if progress_state["msg"] is not None:
                try:
                    await progress_state["msg"].delete()
                except Exception:
                    logger.debug("刪除進度提示失敗（可忽略）", exc_info=True)
        sent_msg = await _send_chat_reply_via(
            message.channel.send,
            response,
            view=view,
            reference=None if is_dm else message,
            files=files,
        )
        if view is not None and sent_msg is not None:
            view.message = sent_msg

    @app_commands.command(name="查課", description="用自然語言查詢課程（支援通識、外語、空堂不衝堂、有空位篩選）")
    @app_commands.describe(
        query="輸入課程條件，例如：週四下午不衝堂的英文通識、有空位的作業系統",
        exclude_conflicts="自動排除與你追蹤清單／個人課表衝堂的課程",
        only_available="只顯示目前還有空位的課程",
        semester="選填：指定學年度／學期（如 1151、1142，留空依個人設定或系統預設）",
    )
    @app_commands.autocomplete(query=_autocomplete_query, semester=_autocomplete_semester)
    async def nlp_search_course(
        self,
        interaction: discord.Interaction,
        query: str,
        exclude_conflicts: bool = False,
        only_available: bool = False,
        semester: str = "",
    ) -> None:
        """使用自然語言查詢課程，透過模型／規則解析條件後結合即時 API 與本地目錄進行篩選排序。"""
        await interaction.response.defer(thinking=True)
        t0 = time.monotonic()

        try:
            explicit_semester = validate_semester(semester)
        except ValueError as exc:
            await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
            return

        try:
            await interaction.edit_original_response(content="🔍 正在理解你的需求並查詢最新名額…")
        except Exception:
            pass

        user_id = str(interaction.user.id)
        user_cfg = get_user_settings(user_id) or {}
        effective_semester = explicit_semester or get_effective_semester(user_cfg, COURSE_SEMESTER)
        parsed = await _cached_parse_course_query(query)
        want_no_conflict = exclude_conflicts or bool(parsed.get("exclude_conflicts", False))
        occupied_slots: set[str] = set()
        personal_courses = await _hydrate_personal_courses(
            timetable_store.get_courses(user_id, semester=effective_semester)
        )
        if want_no_conflict:
            occupied_slots = await _get_user_occupied_slots(self.supabase, user_id)

        course_query = query_from_parsed(
            parsed,
            only_available=False,
            exclude_slots=occupied_slots,
            exclude_external=bool(user_cfg.get("exclude_external", False)),
            user_grade=str(user_cfg.get("grade") or ""),
            semester=effective_semester,
        )
        want_only_available = only_available or bool(parsed.get("only_available", False))
        outcome = await run_search(course_query)
        courses = outcome.courses
        if want_no_conflict and personal_courses:
            courses = filter_non_conflicting_courses(courses, personal_courses)

        display_keyword = (
            course_query.course_no
            or course_query.keyword
            or course_query.teacher
            or query
        )
        tags: list[str] = []
        if course_query.code_prefixes:
            tags.append(f"類別:{'/'.join(course_query.code_prefixes)}")
        if course_query.only_general:
            tags.append("通識")
        if course_query.dimension:
            tags.append(f"向度{course_query.dimension}")
        if course_query.english_taught:
            tags.append("英語授課")
        if course_query.only_undergraduate:
            tags.append("大學部")
        if course_query.only_master:
            tags.append("研究所")
        if course_query.day or course_query.periods:
            explicit_periods = parsed.get("periods", [])
            period_type = parsed.get("period_type", "none")
            time_label = f"{course_query.day}{''.join(sorted(explicit_periods)) if explicit_periods else ('' if period_type == 'none' else period_type)}"
            tags.append(f"時間:{time_label}")
        if want_only_available:
            tags.append("有空位")
        if want_no_conflict:
            tags.append("不衝堂")
        if effective_semester != COURSE_SEMESTER:
            tags.append(f"學期:{effective_semester}")

        if tags:
            display_keyword = f"{display_keyword} ({' / '.join(tags)})"

        if not courses:
            if outcome.api_failed and not outcome.used_catalog:
                await interaction.edit_original_response(content="⚠️ 查課 API 暫時沒有回應，且本地課程目錄尚未準備好，請稍後再試。")
            else:
                await interaction.edit_original_response(content=f"❌ 找不到符合「{display_keyword}」的課程。")
            return

        course_nos = [normalize_course_no(c.get("CourseNo", "")) for c in courses]
        tracker_counts = get_course_tracker_counts(self.supabase, course_nos)
        tracked_course_nos = {
            normalize_course_no(r.get("course_no", ""))
            for r in get_user_tracking_records(self.supabase, user_id)
            if r.get("course_no")
        }

        user_suffix = (
            str(user_cfg.get("student_id_suffix") or "").strip()
            or timetable_store.get_student_id_suffix(user_id)
        )
        view = CourseSearchView(
            self.supabase,
            courses,
            interaction.user.id,
            display_keyword,
            page=0,
            page_size=PAGE_SIZE,
            tracker_counts=tracker_counts,
            only_available=want_only_available,
            tracked_course_nos=tracked_course_nos,
            on_syllabus_click=_handle_syllabus_button,
            student_id_suffix=user_suffix,
            personal_courses=personal_courses,
            timetable_store=timetable_store,
            show_onboarding_nudge=(not user_cfg and not personal_courses),
            semester=effective_semester,
            freshness_note=_format_freshness_note(outcome, time.monotonic() - t0),
        )
        view.message = await interaction.edit_original_response(
            content=view.build_content(),
            view=view,
        )
        record_event(
            user_id,
            "search_course",
            {"semester": effective_semester, "result_count": len(courses)},
        )

    async def _handle_timetable_screenshot_import(
        self, interaction: discord.Interaction, attachment: discord.Attachment
    ) -> None:
        """TAT 等課表截圖匯入：辨識課名+節次 → 對應目錄班別 → 確認後匯入。"""
        if attachment.size > 8 * 1024 * 1024:
            await interaction.followup.send("⚠️ 截圖超過 8MB，請縮小後再上傳。", ephemeral=True)
            return
        mime = (attachment.content_type or "").split(";")[0].strip().lower()
        if mime not in {"image/png", "image/jpeg", "image/webp"}:
            await interaction.followup.send("⚠️ 請上傳 PNG/JPG/WebP 的課表截圖。", ephemeral=True)
            return
        try:
            data = await attachment.read()
            parsed = await recognize_timetable_screenshot(data, mime)
        except Exception:
            logger.exception("TAT 截圖辨識失敗")
            parsed = []
        if not parsed:
            await interaction.followup.send(
                "⚠️ 辨識不到課表內容，請確認截圖包含完整的課表格子（星期與節次）後再試一次。",
                ephemeral=True,
            )
            return
        if not catalog.ready:
            catalog.load_from_disk()
        matched, unmatched = match_catalog_courses(parsed, catalog.courses)
        lines = [f"📸 辨識到 **{len(parsed)}** 門課，對應到課程目錄 **{len(matched)}** 門："]
        for course in matched:
            lines.append(
                f"✅ `{course.get('CourseNo')}` {course.get('CourseName', '')}"
                f"（{course.get('Node', '')}）"
            )
        for entry in unmatched:
            slots = "、".join(entry.get("slots") or [])
            lines.append(f"❓ {entry['name']}（{slots}）— 目錄對不到，未匯入")
        if not matched:
            await interaction.followup.send("\n".join(lines), ephemeral=True)
            return
        lines.append("\n確認無誤後按下方按鈕匯入你的個人課表。")
        view = ImportCoursesToTimetableView(matched, interaction.user.id)
        message = "\n".join(lines)
        if len(message) > 1950:
            message = message[:1900].rsplit("\n", 1)[0] + "\n…（清單過長已省略）\n確認無誤後按下方按鈕匯入你的個人課表。"
        view.message = await interaction.followup.send(
            message, view=view, ephemeral=True, wait=True
        )
        record_event(
            str(interaction.user.id),
            "tat_screenshot_import",
            {"parsed": len(parsed), "matched": len(matched), "unmatched": len(unmatched)},
        )

    @app_commands.command(name="課表", description="開啟週課表：類型可選個人課表（預設）或班級課表")
    @app_commands.describe(
        類型="個人課表（預設，含互動管理面板）或班級課表（自己班全班開課，只看不寫入）",
        背景圖="可選：上傳圖片設為課表背景（PNG/JPG/WebP，8MB 內），之後每次開課表自動套用",
        匯入截圖="可選：上傳 TAT 等課表 App 截圖，自動辨識課名與節次並匯入個人課表",
    )
    @app_commands.choices(
        類型=[
            app_commands.Choice(name="個人課表", value="personal"),
            app_commands.Choice(name="班級課表", value="class"),
        ]
    )
    async def timetable_dashboard(
        self,
        interaction: discord.Interaction,
        類型: app_commands.Choice[str] | None = None,
        背景圖: discord.Attachment | None = None,
        匯入截圖: discord.Attachment | None = None,
    ) -> None:
        user_id = str(interaction.user.id)
        if 類型 is not None and 類型.value == "class" and 匯入截圖 is None:
            user_cfg = get_user_settings(user_id) or {}
            await show_class_timetable(
                interaction,
                semester=get_effective_semester(user_cfg, COURSE_SEMESTER),
                timetable_store=timetable_store,
                ephemeral=True,
            )
            return
        await interaction.response.defer(thinking=True)
        if 匯入截圖 is not None:
            await self._handle_timetable_screenshot_import(interaction, 匯入截圖)
            return
        bg_notice = ""
        if 背景圖 is not None:
            if 背景圖.size > 8 * 1024 * 1024:
                bg_notice = "⚠️ 背景圖超過 8MB，未套用。\n"
            else:
                try:
                    data = await 背景圖.read()
                except Exception:
                    logger.exception("讀取背景圖附件失敗")
                    data = b""
                if data and save_background_image(user_id, data):
                    bg_notice = "🖼️ 背景圖已更新，之後開課表會自動套用（面板按「🖼️ 移除背景圖」可還原）。\n"
                else:
                    bg_notice = "⚠️ 背景圖格式不支援或讀取失敗，請用 PNG/JPG/WebP、8MB 內的圖片。\n"
        user_cfg = get_user_settings(user_id) or {}
        effective_semester = get_effective_semester(user_cfg, COURSE_SEMESTER)
        user_courses = await _hydrate_personal_courses(
            timetable_store.get_courses(user_id, semester=effective_semester)
        )
        view = TimetableDashboardView(
            interaction.user.id,
            semester=effective_semester,
            timetable_store=timetable_store,
            hydrate_courses_fn=_hydrate_personal_courses,
        )

        if not user_courses:
            if not user_cfg.get("edu_code"):
                hint = (
                    "📸 **最快 30 秒上手**：打 `/課表` 在「匯入截圖」附上 TAT 課表截圖，系統自動辨識並一鍵匯入！\n"
                    "🎓 或點下方 **「📥 帶入必修」** 設定學籍帶入官方必修，亦可點 **「🧩 候選排課」** 試排多組不衝堂課表。"
                )
            else:
                hint = (
                    "🎓 點下方 **「📥 帶入必修」** 依已存學籍一鍵帶入官方必修！\n"
                    "💡 也可以點 **「➕ 匯入課號」** 手動加入，或點 **「🧩 候選排課」** 產生不衝堂組合。"
                )
            view.message = await interaction.followup.send(
                f"{bg_notice}📭 你的個人課表目前是空的。\n{hint}",
                view=view,
                wait=True,
            )
            return

        total_credits = sum(_safe_float(c.get("credit", 0)) for c in user_courses)
        credit_text = f"｜總學分約 **{total_credits:g}**" if total_credits > 0 else ""
        summary = f"{bg_notice}📅 **{interaction.user.display_name} 的個人課表**（共 {len(user_courses)} 門{credit_text}）"
        if not user_cfg.get("edu_code"):
            summary += "\n💡 *尚未設定學籍，點下方「📥 帶入必修」可快速完成設定！*"

        if RENDERER_PIL_AVAILABLE:
            buf = await asyncio.to_thread(
                render_weekly_timetable,
                user_courses,
                title=f"{interaction.user.display_name} 的個人課表",
                subtitle=f"共 {len(user_courses)} 門課" + (f"｜{total_credits:g} 學分" if total_credits > 0 else ""),
                theme=get_effective_timetable_theme(user_cfg),
                background_image=load_background_image(user_id),
            )
            view.message = await interaction.followup.send(
                content=summary,
                file=discord.File(buf, filename="personal_timetable.png"),
                view=view,
                wait=True,
            )
            record_event(
                user_id,
                "render_timetable",
                {
                    "semester": effective_semester,
                    "course_count": len(user_courses),
                    "theme": get_effective_timetable_theme(user_cfg),
                },
            )
        else:
            fallback_text = render_timetable_text(user_courses)
            view.message = await interaction.followup.send(
                f"{summary}\n\n{fallback_text}",
                view=view,
                wait=True,
            )

    @app_commands.command(name="追蹤", description="查看名額追蹤清單與剩餘名額，可下拉取消追蹤或立即私訊摘要")
    async def tracking_dashboard(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        records = get_user_tracking_records(self.supabase, str(interaction.user.id))
        if not records:
            await interaction.followup.send(
                "📭 你的追蹤清單目前是空的喔！\n💡 在 `/查課` 結果卡片點擊「🔔 追蹤」即可開始盯盤。",
                ephemeral=True,
            )
            return

        course_nos = [normalize_course_no(item.get("course_no", "")) for item in records]
        tracker_counts = get_course_tracker_counts(self.supabase, course_nos)
        content = await _format_tracking_page(records, 0, tracker_counts)
        view = TrackingDashboardView(
            self.supabase,
            records,
            interaction.user.id,
            format_page_fn=_format_tracking_page,
            page=0,
            page_size=PAGE_SIZE,
            tracker_counts=tracker_counts,
        )
        view.message = await interaction.followup.send(
            content,
            view=view,
            wait=True,
        )

    @app_commands.command(name="設定", description="私密開啟個人學籍與查課偏好設定面板")
    async def settings_dashboard(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        current = get_user_settings(str(interaction.user.id))
        embed = build_user_settings_embed(current)
        view = SettingsDashboardView(
            interaction.user.id,
            semester=get_effective_semester(current, COURSE_SEMESTER),
            timetable_store=timetable_store,
        )
        view.message = await interaction.followup.send(
            embed=embed,
            view=view,
            ephemeral=True,
            wait=True,
        )


    @app_commands.command(name="moodle", description="開啟 Moodle 中心（修課、成績、通知、作業、課程檔案）")
    async def moodle_hub_dashboard(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        from moodle_store import default_moodle_store
        from moodle_views import (
            MoodleHubView,
            MoodleSettingsView,
            build_moodle_hub_embed,
            build_moodle_settings_embed,
        )

        uid = str(interaction.user.id)
        current_cfg = get_user_settings(uid)
        effective_sem = get_effective_semester(current_cfg, COURSE_SEMESTER)
        binding = default_moodle_store.get_binding(uid)
        if binding is None:
            view = MoodleSettingsView(
                interaction.user.id,
                store=default_moodle_store,
                timetable_store=timetable_store,
                semester=effective_sem,
            )
            view.message = await interaction.followup.send(
                embed=build_moodle_settings_embed(None),
                view=view,
                ephemeral=True,
                wait=True,
            )
            return

        view = MoodleHubView(
            interaction.user.id,
            store=default_moodle_store,
            timetable_store=timetable_store,
            semester=effective_sem,
        )
        await interaction.followup.send(
            embed=build_moodle_hub_embed(binding),
            view=view,
            ephemeral=True,
        )

    @app_commands.command(name="mcp", description="MCP 設定：領取你的個人 KEY，串接 ChatGPT／Gemini／Claude 查你的 Moodle 與課表")
    async def mcp_admin_dashboard(self, interaction: discord.Interaction) -> None:
        import asyncio as _asyncio

        from mcp_admin import (
            McpAdminView,
            build_mcp_panel_embed,
            check_mcp_health,
            default_tunnel_config,
            is_mcp_admin,
            mask_key,
            tunnel_manager,
        )
        from mcp_keys import default_mcp_key_store
        from moodle_store import default_moodle_store

        guild_admin = bool(
            interaction.guild
            and isinstance(interaction.user, discord.Member)
            and interaction.user.guild_permissions.administrator
        )
        is_owner = await self.bot.is_owner(interaction.user)
        admin = is_mcp_admin(
            interaction.user.id,
            ADMIN_NOTIFY_USER_ID,
            guild_administrator=guild_admin,
            is_bot_owner=is_owner,
        )
        await interaction.response.defer(ephemeral=True)
        healthy = await _asyncio.to_thread(check_mcp_health)
        embed = build_mcp_panel_embed(
            key_set=default_mcp_key_store.has_key(interaction.user.id),
            key_hint=default_mcp_key_store.key_hint(interaction.user.id),
            moodle_bound=default_moodle_store.get_binding(str(interaction.user.id)) is not None,
            healthy=healthy,
            tunnel_url=tunnel_manager.display_url,
            is_admin=admin,
            missing_config=tunnel_manager.missing_config,
            ngrok_token_hint=mask_key(default_tunnel_config.ngrok_token()) if default_tunnel_config.ngrok_token() else "",
            ngrok_domain=default_tunnel_config.ngrok_domain,
        )
        await interaction.followup.send(
            embed=embed,
            view=McpAdminView(interaction.user.id, is_admin=admin),
            ephemeral=True,
        )

    @app_commands.command(name="音樂", description="播放 YouTube 音樂或開啟互動播放器控制面板")
    @app_commands.describe(查詢="選填：歌名關鍵字、YouTube 影片或播放清單網址（留空開啟播放器面板）")
    async def music_dashboard(self, interaction: discord.Interaction, 查詢: str = "") -> None:
        if not is_voice_enabled():
            await interaction.response.send_message(
                "🔇 目前部署環境未開放語音連線（`ENABLE_VOICE=false`），文字查課、課表、追蹤私訊與 `/聊` 皆正常運作。",
                ephemeral=True,
            )
            return
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ 音樂功能僅能在伺服器頻道使用。", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        guild_id = interaction.guild.id
        status_banner = ""

        query_text = 查詢.strip()
        if query_text:
            try:
                is_direct_url = query_text.lower().startswith(("http://", "https://"))
                if is_playlist_url(query_text):
                    list_title, playlist_tracks, total_count = await fetch_playlist_tracks(
                        query_text, requester_id=interaction.user.id
                    )
                    if not voice_manager.has_active_connection(guild_id):
                        await voice_manager.join(interaction.user)
                    first_pos = None
                    for playlist_track in playlist_tracks:
                        pos = await voice_manager.enqueue_music(guild_id, playlist_track)
                        if first_pos is None:
                            first_pos = pos
                    # 匯入數少於總數可能是超過上限截斷，也可能是私人／已刪除／直播被跳過，
                    # 兩種情況都只陳述數字，不誤稱「僅匯入前 N 首」。
                    truncated = (
                        f"（清單共 {total_count} 首，本次匯入 {len(playlist_tracks)} 首）"
                        if total_count > len(playlist_tracks)
                        else ""
                    )
                    status_banner = (
                        f"✅ 已匯入播放清單 **{list_title}**，共 {len(playlist_tracks)} 首{truncated}"
                        + ("，開始播放" if first_pos == 0 else f"，排在第 {first_pos} 首起")
                    )
                elif not is_direct_url:
                    tracks = await search_tracks(query_text, limit=5, requester_id=interaction.user.id)
                    if len(tracks) > 1:
                        picker_embed = build_music_search_embed(query_text, tracks)
                        picker_view = MusicSearchPickerView(
                            guild_id,
                            interaction.user.id,
                            tracks,
                            voice_manager_obj=voice_manager,
                        )
                        picker_view.message = await interaction.followup.send(
                            embed=picker_embed,
                            view=picker_view,
                            wait=True,
                        )
                        return
                    track = tracks[0]
                else:
                    track = await search_track(query_text, requester_id=interaction.user.id)

                if not is_playlist_url(query_text):
                    if not voice_manager.has_active_connection(guild_id):
                        await voice_manager.join(interaction.user)
                    pos = await voice_manager.enqueue_music(guild_id, track)
                    status_banner = (
                        f"✅ 開始播放 **{track.title}**"
                        if pos == 0
                        else f"✅ 已加入待播清單（第 {pos} 首）：**{track.title}**"
                    )
            except (FfmpegNotFoundError, VoiceServiceError, MusicResolutionError) as exc:
                await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
                return
            except Exception as exc:
                logger.exception("音樂播放失敗")
                await interaction.followup.send(f"⚠️ 音樂播放失敗：{exc}", ephemeral=True)
                return

        snap = voice_manager.get_queue_snapshot(guild_id)
        embed = build_music_dashboard_embed(snap, status_banner=status_banner)
        view = MusicDashboardView(guild_id, voice_manager_obj=voice_manager)
        view.message = await interaction.followup.send(embed=embed, view=view, wait=True)

    @app_commands.command(name="語音", description="加入語音頻道待機（接收名額釋出廣播）或播報中文 TTS 語音")
    @app_commands.describe(說話內容="選填：要播報的中文文字（留空則加入語音頻道待機或顯示連線狀態）")
    async def voice_command(self, interaction: discord.Interaction, 說話內容: str = "") -> None:
        if not is_voice_enabled():
            await interaction.response.send_message(
                "🔇 目前部署環境未開放語音連線（`ENABLE_VOICE=false`），文字查課、課表、追蹤私訊與 `/聊` 皆正常運作。",
                ephemeral=True,
            )
            return
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ 語音功能僅能在伺服器頻道使用。", ephemeral=True)
            return

        guild_id = interaction.guild.id
        raw_text = 說話內容.strip()
        if raw_text:
            cleaned = clean_tts_text(raw_text)
            if not cleaned:
                await interaction.response.send_message("⚠️ 清理後沒有可播報的文字內容。", ephemeral=True)
                return
            await interaction.response.defer(thinking=True)
            try:
                if not voice_manager.has_active_connection(guild_id):
                    await voice_manager.join(interaction.user)
                await voice_manager.enqueue_tts(guild_id, cleaned)
                view = VoiceStatusView(voice_manager_obj=voice_manager)
                ellipsis = "…" if len(cleaned) > 60 else ""
                view.message = await interaction.followup.send(
                    f"🗣️ 已排入語音播報：「{cleaned[:60]}{ellipsis}」",
                    view=view,
                    wait=True,
                )
            except (FfmpegNotFoundError, VoiceServiceError) as exc:
                await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
            except Exception as exc:
                logger.exception("TTS 語音播報失敗")
                await interaction.followup.send(f"⚠️ 語音播報失敗：{exc}", ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        view = VoiceStatusView(voice_manager_obj=voice_manager)
        if voice_manager.has_active_connection(guild_id):
            session = voice_manager.get_session(guild_id)
            ch_name = getattr(getattr(getattr(session, "voice_client", None), "channel", None), "name", "語音頻道")
            view.message = await interaction.followup.send(
                f"🎙️ 目前已連線至 **{ch_name}** 待機中（偵測到追蹤名額釋出時會自動語音廣播）。",
                view=view,
                wait=True,
            )
            return

        try:
            vc = await voice_manager.join(interaction.user)
            ch_name = getattr(getattr(vc, "channel", None), "name", "語音頻道")
            view.message = await interaction.followup.send(
                f"🎙️ 已加入語音頻道 **{ch_name}** 待機中（追蹤課程釋出名額時將自動廣播提醒）！",
                view=view,
                wait=True,
            )
        except (FfmpegNotFoundError, VoiceServiceError) as exc:
            await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
        except Exception as exc:
            logger.exception("加入語音頻道失敗")
            await interaction.followup.send(f"⚠️ 加入語音頻道失敗：{exc}", ephemeral=True)


def pick_welcome_channel(guild: discord.Guild):
    """優先選取 system_channel，否則尋找第一個具備發訊與嵌入權限的文字頻道。"""
    me = getattr(guild, "me", None)

    def _can_send(channel) -> bool:
        if channel is None:
            return False
        if me is None:
            return True
        try:
            perms = channel.permissions_for(me)
            return bool(getattr(perms, "send_messages", False) and getattr(perms, "embed_links", False))
        except Exception:
            return False

    system_ch = getattr(guild, "system_channel", None)
    if _can_send(system_ch):
        return system_ch

    for ch in getattr(guild, "text_channels", []) or []:
        if _can_send(ch):
            return ch
    return None


async def send_guild_welcome(guild: discord.Guild, *, supabase=None) -> bool:
    """機器人加入新伺服器時自動發送歡迎卡片，妥善處理 Forbidden 權限不足例外。"""
    channel = pick_welcome_channel(guild)
    if channel is None:
        logger.info("伺服器 %s 無可發送歡迎卡片的文字頻道。", getattr(guild, "name", guild))
        return False

    view = OnboardingView(
        supabase=supabase,
        semester=COURSE_SEMESTER,
        timetable_store=timetable_store,
        on_syllabus_click=_handle_syllabus_button,
    )
    try:
        sent = await channel.send(embed=build_onboarding_embed(), view=view)
        view.message = sent
        return True
    except discord.Forbidden:
        logger.warning(
            "無法在伺服器 %s 的頻道 %s 發送歡迎卡片（權限不足 Forbidden）。",
            getattr(guild, "name", guild),
            getattr(channel, "name", channel),
        )
        return False
    except Exception:
        logger.exception("發送伺服器歡迎卡片失敗：%s", getattr(guild, "name", guild))
        return False


def sync_voice_command_visibility(tree: app_commands.CommandTree) -> list[str]:
    """依 ENABLE_VOICE 動態隱藏未啟用的語音斜線指令，避免部署環境出現死入口。"""
    removed: list[str] = []
    if not is_voice_enabled():
        for cmd_name in ("音樂", "語音"):
            if tree.remove_command(cmd_name) is not None:
                removed.append(cmd_name)
    return removed


def create_bot(supabase):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    configure_timetable_supabase(supabase)
    configure_user_settings_supabase(supabase)
    configure_telemetry_supabase(supabase)
    configure_persistent_runtime(
        supabase=supabase,
        timetable_store=timetable_store,
        on_syllabus_click=_handle_syllabus_button,
    )
    intents = discord.Intents.default()
    intents.message_content = True

    proxy = get_proxy_url()
    if proxy:
        logger.info("🌐 偵測到代理設定，Discord Bot 將透過代理連線：%s", proxy)
    bot = commands.Bot(command_prefix="$", intents=intents, help_command=None, proxy=proxy)
    original_close = bot.close

    async def close_with_course_api_session() -> None:
        await close_course_api_session()
        await original_close()

    bot.close = close_with_course_api_session

    @bot.event
    async def on_ready():
        logger.info("✅ Bot 已登入：%s", bot.user)
        if not getattr(bot, "_initialized", False):
            try:
                from morning_push import PersistentPausePushButton

                bot.add_dynamic_items(PersistentCourseActionButton, PersistentPausePushButton)
                await bot.add_cog(CourseTrackingCog(bot, supabase))
                removed_voice_cmds = sync_voice_command_visibility(bot.tree)
                if removed_voice_cmds:
                    logger.info(
                        "🔇 ENABLE_VOICE=false，已從斜線指令樹隱藏：%s",
                        "、".join(f"/{c}" for c in removed_voice_cmds),
                    )
                bot._initialized = True
                logger.info("✅ Cog 已註冊")
            except Exception:
                logger.exception("無法註冊 Cog")

        try:
            synced = await bot.tree.sync()
            logger.info("✅ 已同步 %d 個斜線指令", len(synced))
        except Exception:
            logger.exception("同步指令失敗")

        try:
            catalog.start(interval_minutes=30)
            logger.info("✅ 本地課程目錄快取任務已啟動")
        except Exception:
            logger.exception("無法啟動本地課程目錄快取任務")

        try:
            if not getattr(bot, "_edu_tree_task", None):
                bot._edu_tree_task = asyncio.create_task(build_edu_tree(COURSE_SEMESTER))
                logger.info("✅ EduCode 階層樹背景快取任務已啟動")
        except Exception:
            logger.exception("無法啟動 EduCode 階層樹快取任務")

        try:
            from monitor import setup_daily_summary, setup_monitor

            if not getattr(bot, "_monitor_task", None):
                monitor_task = setup_monitor(bot, supabase)
                monitor_task.start()
                bot._monitor_task = monitor_task

            if not getattr(bot, "_daily_summary_task", None):
                daily_summary_task = setup_daily_summary(bot, supabase)
                daily_summary_task.start()
                bot._daily_summary_task = daily_summary_task

            if not getattr(bot, "_morning_push_task", None):
                from morning_push import setup_morning_push

                morning_push_task = setup_morning_push(bot, supabase, timetable_store)
                morning_push_task.start()
                bot._morning_push_task = morning_push_task

            if not getattr(bot, "_moodle_monitor_task", None):
                from moodle_service import setup_moodle_monitor
                from moodle_store import configure_moodle_supabase

                configure_moodle_supabase(supabase)
                from mcp_keys import configure_mcp_keys_supabase

                configure_mcp_keys_supabase(supabase)
                from mcp_admin import configure_tunnel_url_notifier

                configure_tunnel_url_notifier(bot, supabase)
                moodle_monitor_task = setup_moodle_monitor(bot)
                moodle_monitor_task.start()
                bot._moodle_monitor_task = moodle_monitor_task

            logger.info("✅ 自動監聽系統 (monitor.py, morning_push.py & moodle_service.py) 已啟動！")
        except Exception:
            logger.exception("無法啟動監控任務")

    @bot.tree.error
    async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        if isinstance(error, app_commands.MissingPermissions):
            msg = "⚠️ 你沒有權限執行這個指令。"
        elif isinstance(error, app_commands.NoPrivateMessage):
            msg = "⚠️ 此指令無法在私訊中使用，請在伺服器頻道執行。"
        else:
            logger.exception("斜線指令執行錯誤：%s", error)
            msg = f"⚠️ 指令執行發生錯誤：{error.__class__.__name__}"
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(msg, ephemeral=True)
            else:
                await interaction.followup.send(msg, ephemeral=True)
        except Exception:
            pass

    @bot.event
    async def on_voice_state_update(
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        guild = member.guild
        session = voice_manager.get_session(guild.id)
        if session is None:
            return
        bot_channel = getattr(session.voice_client, "channel", None)
        if should_auto_leave(bot_channel):
            logger.info("語音頻道已無真人成員，自動離開伺服器 %s 的語音頻道。", guild.name)
            await voice_manager.leave(guild)

    @bot.event
    async def on_guild_join(guild: discord.Guild):
        logger.info("🎉 已加入新伺服器：%s (%s)", guild.name, guild.id)
        await send_guild_welcome(guild, supabase=supabase)

    @bot.event
    async def on_command_error(ctx: commands.Context, error: Exception) -> None:
        original = getattr(error, "original", error)
        if isinstance(original, commands.MissingRequiredArgument):
            usage = f"{ctx.prefix}{ctx.command.qualified_name} {ctx.command.signature}" if ctx.command else "請參考指令說明使用方式"
            await ctx.send(f"⚠️ 缺少必要參數：`{original.param.name}`。用法：{usage}")
            return
        if isinstance(original, commands.MissingPermissions):
            await ctx.send("⚠️ 你沒有權限使用這個指令。")
            return
        if isinstance(original, commands.BadArgument):
            await ctx.send("⚠️ 參數格式不正確，請用 `/指令` 查看用法。")
            return

        logger.exception("指令執行錯誤：%s", original)
        try:
            await ctx.send(f"⚠️ 指令執行發生錯誤：{original.__class__.__name__}: {original}")
        except Exception:
            pass

    return bot
