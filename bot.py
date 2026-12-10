import asyncio
import io
import logging
import re
from datetime import datetime, timezone
from math import ceil
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands

from chat_context import (
    build_chat_prompt,
    clear_channel_file_context,
    format_chat_sources,
    get_channel_file_context,
    save_channel_file_context,
)
from config import ADMIN_NOTIFY_USER_ID, COURSE_QUERY_URL, COURSE_SELECTION_URL, COURSE_SEMESTER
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
    get_user_chat_courses,
    get_user_chat_history,
    get_user_tracking_records,
    insert_tracking_record,
    save_chat_turn,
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
from gemini_client import generate_text, get_active_gemini_model, parse_course_query
from music_resolver import MusicResolutionError, search_track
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
from timetable import PIL_AVAILABLE, render_timetable_png, render_timetable_text
from timetable_renderer import (
    PIL_AVAILABLE as RENDERER_PIL_AVAILABLE,
    get_font_status,
    render_weekly_timetable,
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
    CourseSearchView,
    EduCodeSelectView,
    HelpView,
    ImportCoursesToTimetableView,
    OnboardingPromptView,
    OnboardingView,
    build_help_embed,
    build_onboarding_embed,
)
from user_settings import (
    configure_supabase as configure_user_settings_supabase,
    delete_user_settings,
    get_user_settings,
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
CHAT_HISTORY_TURNS = 5
CHAT_COURSE_LIMIT = 20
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


def _build_user_settings_embed(settings: dict, title: str = "⚙️ 你的個人設定摘要") -> discord.Embed:
    embed = discord.Embed(title=title, color=discord.Color.teal())
    edu_code = settings.get("edu_code") or "（未設定）"
    dept_label = settings.get("dept_label") or edu_code
    open_class = settings.get("open_class") or "不分班"
    suffix = settings.get("student_id_suffix") or "（未設定）"
    grade = settings.get("grade") or "（未指定）"
    exclude_ext = "✅ 預設排除外校課程" if settings.get("exclude_external") else "🌐 包含臺大／師大外校課程"

    embed.add_field(name="🎓 系級", value=f"{dept_label}", inline=False)
    embed.add_field(name="🏷️ 系級代碼", value=f"`{edu_code}`", inline=True)
    embed.add_field(name="📚 年級", value=str(grade), inline=True)
    embed.add_field(name="👥 班別", value=open_class, inline=True)
    embed.add_field(name="🎫 學號後兩碼", value=f"`{suffix}`" if suffix != "（未設定）" else suffix, inline=True)
    embed.add_field(name="🏫 查課偏好", value=exclude_ext, inline=True)
    if settings.get("updated_at"):
        embed.set_footer(text=f"最後更新：{settings['updated_at']}｜此訊息僅你本人可見")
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


async def _build_chat_courses(supabase, user_id: str) -> tuple[list[dict], int]:
    records = get_user_chat_courses(supabase, user_id, CHAT_COURSE_LIMIT)
    omitted_course_count = max(0, len(records) - CHAT_COURSE_LIMIT)
    records = records[:CHAT_COURSE_LIMIT]

    tasks = [
        fetch_course_data(
            build_course_payload(course_no=normalize_course_no(record.get("course_no", "")))
        )
        if record.get("course_no")
        else asyncio.sleep(0, result=[])
        for record in records
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    courses = []
    for index, (record, result) in enumerate(zip(records, results), start=1):
        live_course = None
        if isinstance(result, Exception):
            logger.warning(
                "聊天課程 API 查詢失敗：user_id=%s course_no=%s",
                user_id,
                record.get("course_no"),
                exc_info=(type(result), result, result.__traceback__),
            )
        elif result:
            live_course = result[0]

        live_data = None
        if live_course:
            seats = seat_info(live_course)
            live_data = {
                "course_no": live_course.get("CourseNo"),
                "course_name": live_course.get("CourseName"),
                "teacher": live_course.get("CourseTeacher"),
                "time": _course_time(live_course),
                "enrolled": seats.enrolled,
                "capacity": seats.capacity,
            }

        courses.append(
            {
                "source_id": f"S{index}",
                "course_no": normalize_course_no(record.get("course_no", "")),
                "course_name": record.get("course_name", "未知課程"),
                "tracking_note": str(record.get("note") or "")[:300],
                "is_wishlist": _truthy(record.get("is_wishlist", False)),
                "live_data": live_data,
            }
        )
    return courses, omitted_course_count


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


async def _send_chat_reply(
    interaction: discord.Interaction,
    message: str,
    *,
    view: discord.ui.View | None = None,
) -> discord.Message | None:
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

    last_msg: discord.Message | None = None
    for idx, chunk in enumerate(chunks):
        is_last = idx == len(chunks) - 1
        kwargs: dict = {"allowed_mentions": discord.AllowedMentions.none()}
        if is_last and view is not None:
            kwargs["view"] = view
            kwargs["wait"] = True
        sent = await interaction.followup.send(chunk, **kwargs)
        if is_last:
            last_msg = sent
    return last_msg


async def _format_tracking_page(
    records: list[dict],
    page: int,
    tracker_counts: dict[str, int] | None = None,
) -> str:
    if not records:
        return "📭 你的追蹤清單目前是空的喔！"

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

    lines = [f"📋 **你的追蹤清單** 第 {page + 1}/{total_pages} 頁（共 {len(records)} 門）\n"]
    for item, courses in zip(page_records, course_results):
        course_no = normalize_course_no(item.get("course_no", ""))
        course_name = item.get("course_name", "未知課程")
        auto_remove = " | 通知後自動移除" if _truthy(item.get("auto_remove", False)) else ""
        wishlist = " | ⭐ 收藏" if _truthy(item.get("is_wishlist", False)) else ""
        notify_disabled = " | 🔕 不通知" if not _is_notify_enabled(item) else ""
        threshold = _safe_positive_int(item.get("notify_threshold", 1), default=1)
        threshold_tag = f" | 門檻≥{threshold}" if threshold > 1 else ""
        heat_count = counts.get(course_no, 0)
        heat_tag = f" | 🔥 {heat_count}人追蹤" if heat_count > 1 else ""

        if isinstance(courses, Exception) or not courses:
            lines.append(
                f"🔹 **{course_name}** ({course_no}) | 查詢失敗"
                f"{threshold_tag}{auto_remove}{wishlist}{notify_disabled}{heat_tag}{_record_note(item)}\n"
            )
            continue

        course = courses[0]
        current, maximum, _ = _course_remaining(course)
        status = format_course_status(current, maximum)
        lines.append(
            f"🔹 **{course_name}** ({course_no}) | 👥 {current}/{maximum} ➡️ {status}"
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


class CourseTrackingCog(commands.Cog):
    def __init__(self, bot: commands.Bot, supabase):
        self.bot = bot
        self.supabase = supabase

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

    @app_commands.command(name="help", description="開啟公開共享的互動式功能教學與指令選單")
    async def help_command(self, interaction: discord.Interaction) -> None:
        view = HelpView(initial_page="home")
        await interaction.response.send_message(
            embed=build_help_embed("home"),
            view=view,
            ephemeral=False,
        )
        try:
            view.message = await interaction.original_response()
        except Exception:
            logger.debug("取得 /help 原始訊息失敗", exc_info=True)

    @app_commands.command(name="start", description="發送公開共享的 30 秒快速上手引導與一鍵試玩卡片")
    async def start_command(self, interaction: discord.Interaction) -> None:
        view = OnboardingView(
            supabase=self.supabase,
            semester=COURSE_SEMESTER,
            timetable_store=timetable_store,
            on_syllabus_click=_handle_syllabus_button,
        )
        await interaction.response.send_message(
            embed=build_onboarding_embed(),
            view=view,
            ephemeral=False,
        )
        try:
            view.message = await interaction.original_response()
        except Exception:
            logger.debug("取得 /start 原始訊息失敗", exc_info=True)

    @app_commands.command(name="聊", description="與 AI 助理聊天（支援圖片、PDF／DOCX／文字／程式碼檔案閱讀，也可清除記憶）")
    @app_commands.describe(
        message="想聊或想問的任何內容（若僅要清除記憶可留空並勾選 清除記憶）",
        image="可選：上傳圖片進行辨識或討論（PNG/JPG/WebP/GIF，8MB 內）",
        file="可選：上傳檔案讓 AI 閱讀分析（PDF/DOCX/TXT/MD/CSV/JSON/程式碼，15MB 內）",
        清除記憶="可選：設為 True 以清除你的近期聊天記憶與檔案脈絡",
    )
    async def chat_with_model(
        self,
        interaction: discord.Interaction,
        message: str = "",
        image: discord.Attachment | None = None,
        file: discord.Attachment | None = None,
        清除記憶: bool = False,
    ) -> None:
        """以近期對話、個人追蹤課程與可選圖片／檔案作為上下文向 Gemini 發問。"""
        await interaction.response.defer(thinking=True, ephemeral=True)

        channel_id = str(interaction.channel_id or "dm")
        user_id = str(interaction.user.id)
        if 清除記憶:
            clear_channel_file_context(channel_id, user_id)
            try:
                delete_user_chat_history(self.supabase, user_id)
            except Exception:
                logger.exception("清除使用者聊天記憶失敗")
                await interaction.followup.send("⚠️ 清除聊天記憶失敗，請稍後再試。")
                return
            if not message.strip() and image is None and file is None:
                await interaction.followup.send("🗑️ 已清除你的近期聊天記憶與檔案脈絡。")
                return

        if not message.strip() and image is None and file is None:
            await interaction.followup.send("⚠️ 請輸入想聊的內容或上傳圖片／檔案。")
            return

        binary_attachments: list[tuple[bytes, str]] = []
        has_image = False
        attached_file_context: dict | None = None
        attachment_tags: list[str] = []
        uploaded_text_sources: list[str] = []
        uploaded_file_meta: tuple[str, str] | None = None

        for label, attachment in (("圖片", image), ("檔案", file)):
            if attachment is None:
                continue
            max_bytes, limit_label = get_attachment_size_limit(
                attachment.filename or "",
                attachment.content_type,
            )
            if attachment.size > max_bytes:
                await interaction.followup.send(
                    f"⚠️ {label}「{attachment.filename}」大小超過 {limit_label} 上限，請縮小後再上傳。"
                )
                return
            try:
                raw_bytes = await attachment.read()
            except Exception:
                logger.exception("讀取 Discord 附件失敗：%s", attachment.filename)
                await interaction.followup.send(f"⚠️ 無法下載你上傳的{label}，請再試一次。")
                return

            try:
                parsed_att = parse_uploaded_file(
                    attachment.filename or "uploaded_file",
                    raw_bytes,
                    content_type=attachment.content_type,
                )
            except UnsupportedFileError as exc:
                await interaction.followup.send(f"⚠️ {exc}")
                return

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

        channel_id = str(interaction.channel_id or "dm")
        user_id = str(interaction.user.id)
        if attached_file_context is None and not has_image:
            attached_file_context = get_channel_file_context(channel_id, user_id)

        try:
            history = get_user_chat_history(self.supabase, user_id, CHAT_HISTORY_TURNS)
            courses, omitted_course_count = await _build_chat_courses(self.supabase, user_id)
        except Exception:
            logger.exception("準備聊天上下文失敗")
            await interaction.followup.send(
                "⚠️ 無法讀取聊天上下文，請確認 Supabase 的 `chat_history` 資料表、"
                "`tracking_list` 權限及連線設定。"
            )
            return

        prompt = build_chat_prompt(
            message,
            history,
            courses,
            omitted_course_count,
            has_image=has_image,
            attached_file=attached_file_context,
        )
        try:
            reply = await generate_text(
                prompt,
                attachments=binary_attachments or None,
            )
        except Exception:
            logger.exception("Gemini 聊天回覆失敗")
            reply = ""

        if not reply:
            await interaction.followup.send(
                "⚠️ 無法取得模型回覆，可能是免費額度暫時限流或模型繁忙，請確認 GEMINI_API_KEY 後稍後再試。"
            )
            return

        if uploaded_file_meta is not None:
            meta_name, meta_kind = uploaded_file_meta
            if uploaded_text_sources:
                save_channel_file_context(
                    channel_id,
                    user_id,
                    meta_name,
                    meta_kind,
                    "\n".join(uploaded_text_sources),
                    truncated=bool(attached_file_context and attached_file_context.get("truncated")),
                )
            else:
                save_channel_file_context(
                    channel_id,
                    user_id,
                    meta_name,
                    meta_kind,
                    reply,
                )

        used_course_sources = any(f"[{course['source_id']}]" in reply for course in courses)
        if used_course_sources:
            retrieved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            sources = format_chat_sources(
                courses,
                COURSE_QUERY_URL,
                COURSE_SEMESTER,
                retrieved_at,
                omitted_course_count,
            )
            response = f"{reply}\n\n{sources}" if sources else reply
        else:
            response = reply
        stored_user_message = (
            f"{' '.join(attachment_tags)} {message}" if attachment_tags else message
        )
        try:
            save_chat_turn(
                self.supabase,
                user_id,
                stored_user_message,
                reply,
                CHAT_HISTORY_TURNS,
            )
        except Exception:
            response += "\n\n⚠️ 本次回覆成功，但對話記憶未能儲存。"

        import_view: ImportCoursesToTimetableView | None = None
        if attachment_tags:
            detected_courses = _extract_catalog_courses_from_text(*uploaded_text_sources, reply)
            if len(detected_courses) >= 2:
                import_view = ImportCoursesToTimetableView(detected_courses, interaction.user.id)

        sent_msg = await _send_chat_reply(interaction, response, view=import_view)
        if import_view is not None and sent_msg is not None:
            import_view.message = sent_msg

    @app_commands.command(name="查課", description="用自然語言查詢課程（支援通識、外語、空堂不衝堂、有空位篩選）")
    @app_commands.describe(
        query="輸入課程條件，例如：週四下午不衝堂的英文通識、有空位的作業系統",
        exclude_conflicts="自動排除與你追蹤清單／個人課表衝堂的課程",
        only_available="只顯示目前還有空位的課程",
    )
    @app_commands.autocomplete(query=_autocomplete_query)
    async def nlp_search_course(
        self,
        interaction: discord.Interaction,
        query: str,
        exclude_conflicts: bool = False,
        only_available: bool = False,
    ) -> None:
        """使用自然語言查詢課程，透過模型／規則解析條件後結合即時 API 與本地目錄進行篩選排序。"""
        await interaction.response.defer(thinking=True)

        user_id = str(interaction.user.id)
        user_cfg = get_user_settings(user_id) or {}
        parsed = await parse_course_query(query)
        want_no_conflict = exclude_conflicts or bool(parsed.get("exclude_conflicts", False))
        occupied_slots: set[str] = set()
        personal_courses = await _hydrate_personal_courses(
            timetable_store.get_courses(user_id, semester=COURSE_SEMESTER)
        )
        if want_no_conflict:
            occupied_slots = await _get_user_occupied_slots(self.supabase, user_id)

        course_query = query_from_parsed(
            parsed,
            only_available=False,
            exclude_slots=occupied_slots,
            exclude_external=bool(user_cfg.get("exclude_external", False)),
            user_grade=str(user_cfg.get("grade") or ""),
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

        if tags:
            display_keyword = f"{display_keyword} ({' / '.join(tags)})"

        if not courses:
            if outcome.api_failed and not outcome.used_catalog:
                await interaction.followup.send("⚠️ 查課 API 暫時沒有回應，且本地課程目錄尚未準備好，請稍後再試。")
            else:
                await interaction.followup.send(f"❌ 找不到符合「{display_keyword}」的課程。")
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
            semester=COURSE_SEMESTER,
        )
        view.message = await interaction.followup.send(
            content=view.build_content(),
            view=view,
            wait=True,
        )

    @app_commands.command(name="大綱", description="解析指定課程的大綱、評分比例、期中期末考與分組報告重點")
    @app_commands.describe(
        course_no="請輸入或選擇課號（支援自動補全）",
        force_refresh="是否忽略快取重新解析（預設否）",
    )
    @app_commands.autocomplete(course_no=_autocomplete_course)
    async def course_syllabus(
        self,
        interaction: discord.Interaction,
        course_no: str,
        force_refresh: bool = False,
    ) -> None:
        await interaction.response.defer(thinking=True)
        normalized = normalize_course_no(course_no)
        course = await _resolve_course(normalized)
        if course and not str(course.get("Contents") or "").strip():
            live = await _fetch_first_course(normalized)
            if live:
                course = live
        if not course:
            await interaction.followup.send(f"❌ 查無課號 `{normalized}` 的課程資料。")
            return

        embed = await _build_full_syllabus_embed(course, force_refresh=force_refresh)
        await interaction.followup.send(embed=embed)

    timetable_group = app_commands.Group(name="課表", description="個人週課表、官方必修帶入、智慧排課與衝堂檢查")

    async def _autocomplete_edu_code(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return [
            app_commands.Choice(name=label, value=value)
            for label, value in suggest_edu_code_choices(current, semester=COURSE_SEMESTER, limit=25)
        ]

    @timetable_group.command(name="查看", description="繪製視覺化週課表圖片（預設顯示個人課表，也可切換追蹤清單）")
    @app_commands.describe(
        來源="要繪製的來源：個人課表（預設）或追蹤清單",
        include_wishlist="來源為追蹤清單時，是否包含「想選清單／收藏」課程（預設包含）",
    )
    async def show_timetable(
        self,
        interaction: discord.Interaction,
        來源: Literal["個人課表", "追蹤清單"] = "個人課表",
        include_wishlist: bool = True,
    ) -> None:
        await interaction.response.defer(thinking=True)
        user_id = str(interaction.user.id)

        if 來源 == "個人課表":
            user_courses = await _hydrate_personal_courses(
                timetable_store.get_courses(user_id, semester=COURSE_SEMESTER)
            )
            if not user_courses:
                onboarding_view = OnboardingPromptView(
                    interaction.user.id,
                    semester=COURSE_SEMESTER,
                    timetable_store=timetable_store,
                )
                onboarding_view.message = await interaction.followup.send(
                    "📭 你的個人課表目前是空的。\n"
                    "💡 點擊下方按鈕快速設定學籍並一鍵帶入官方必修，或用 `/課表 匯入 courses:<課號>` 手動加入課程。",
                    view=onboarding_view,
                    wait=True,
                )
                return

            total_credits = sum(_safe_float(c.get("credit", 0)) for c in user_courses)
            credit_text = f"｜總學分約 **{total_credits:g}**" if total_credits > 0 else ""
            summary = f"📅 **{interaction.user.display_name} 的個人課表**（共 {len(user_courses)} 門{credit_text}）"

            if RENDERER_PIL_AVAILABLE:
                buf = await asyncio.to_thread(
                    render_weekly_timetable,
                    user_courses,
                    title=f"{interaction.user.display_name} 的個人課表",
                    subtitle=f"共 {len(user_courses)} 門課" + (f"｜{total_credits:g} 學分" if total_credits > 0 else ""),
                )
                await interaction.followup.send(
                    content=summary,
                    file=discord.File(buf, filename="personal_timetable.png"),
                )
            else:
                fallback_text = render_timetable_text(user_courses)
                await interaction.followup.send(f"{summary}\n\n{fallback_text}")
            return

        # 來源 == "追蹤清單"
        records = get_user_tracking_records(self.supabase, user_id)
        if not include_wishlist:
            records = [r for r in records if not _truthy(r.get("is_wishlist", False))]
        if not records:
            await interaction.followup.send("📭 沒有可繪製課表的追蹤課程，請先用 `/追蹤 加入` 加入課程。")
            return

        tasks = [_fetch_first_course(normalize_course_no(item.get("course_no", ""))) for item in records]
        live_courses = await asyncio.gather(*tasks, return_exceptions=True)

        timetable_courses: list[dict] = []
        conflict_entries: list[tuple[str, str]] = []
        total_credits = 0.0

        for record, live in zip(records, live_courses):
            course_no = normalize_course_no(record.get("course_no", ""))
            course_name = record.get("course_name", "未知課程")
            time_str = _course_time(live) if isinstance(live, dict) else ""
            if isinstance(live, dict):
                total_credits += _safe_float(live.get("CreditPoint", 0))
            timetable_courses.append(
                {
                    "course_no": course_no,
                    "course_name": course_name,
                    "time_str": time_str,
                    "node": time_str,
                    "room": str(live.get("ClassRoomNo") or live.get("Room") or "").strip() if isinstance(live, dict) else "",
                    "teacher": str(live.get("CourseTeacher") or "").strip() if isinstance(live, dict) else "",
                    "is_wishlist": _truthy(record.get("is_wishlist", False)),
                }
            )
            if time_str and time_str != "未定":
                conflict_entries.append((f"{course_name} ({course_no})", time_str))

        conflicts = find_time_conflicts(conflict_entries)
        credit_text = f"｜總學分約 **{total_credits:g}**" if total_credits > 0 else ""
        conflict_text = (
            f"｜⚠️ 偵測到 **{len(conflicts)}** 個衝堂節次"
            if conflicts
            else "｜✅ 目前無衝堂"
        )
        summary = f"📅 **{interaction.user.display_name} 的追蹤課表**（共 {len(timetable_courses)} 門{credit_text}{conflict_text}）"

        if RENDERER_PIL_AVAILABLE:
            buf = await asyncio.to_thread(
                render_weekly_timetable,
                timetable_courses,
                title=f"{interaction.user.display_name} 的追蹤課表",
                subtitle=f"共 {len(timetable_courses)} 門課" + (f"｜{total_credits:g} 學分" if total_credits > 0 else ""),
            )
            await interaction.followup.send(content=summary, file=discord.File(buf, filename="timetable.png"))
        else:
            fallback_text = render_timetable_text(timetable_courses)
            await interaction.followup.send(f"{summary}\n\n{fallback_text}")

    @timetable_group.command(name="匯入", description="手動匯入一或多門課號至個人課表（自動檢查跨校衝堂）")
    @app_commands.describe(courses="要匯入的課號（多門可用逗號分隔，支援自動補全）")
    @app_commands.autocomplete(courses=_autocomplete_course)
    async def import_personal_courses(self, interaction: discord.Interaction, courses: str) -> None:
        await interaction.response.defer(thinking=True)
        user_id = str(interaction.user.id)
        tokens = [normalize_course_no(t) for t in re.split(r"[,、;\s]+", courses) if t.strip()]
        if not tokens:
            await interaction.followup.send("⚠️ 請輸入要匯入的課號（多門可用逗號分隔）。")
            return
        resolved_list = await asyncio.gather(*[_resolve_course(no) for no in tokens], return_exceptions=True)
        found: list[dict] = []
        missing: list[str] = []
        for no, item in zip(tokens, resolved_list):
            if isinstance(item, dict):
                found.append(item)
            else:
                missing.append(no)

        if not found:
            await interaction.followup.send(f"❌ 查無任何有效課號：{'、'.join(missing)}")
            return

        existing = await _hydrate_personal_courses(
            timetable_store.get_courses(user_id, semester=COURSE_SEMESTER)
        )
        conflict_lines: list[str] = []
        for candidate in found:
            conflicts = find_course_conflicts(existing, candidate)
            if conflicts:
                names = "、".join(f"{c['course_name']}({c['course_no']})" for c in conflicts)
                conflict_lines.append(
                    f"⚠️ `{candidate.get('CourseNo')}` {candidate.get('CourseName', '')} 與 {names} 衝堂"
                )

        result = timetable_store.import_courses(
            user_id,
            found,
            source="manual",
            semester=COURSE_SEMESTER,
        )
        lines = [f"✅ 已匯入 **{len(result['added'])}** 門課至個人課表。"]
        if result["skipped"]:
            lines.append(f"ℹ️ 已存在略過：{'、'.join(c['course_no'] for c in result['skipped'])}")
        if missing:
            lines.append(f"❓ 查無課號：{'、'.join(missing)}")
        if conflict_lines:
            lines.append("\n".join(conflict_lines))
        lines.append("💡 使用 `/課表 查看` 產生週課表圖片。")
        await interaction.followup.send("\n".join(lines))

    @timetable_group.command(name="移除", description="從個人課表移除指定課號")
    @app_commands.describe(courses="要移除的課號（多門可用逗號分隔，支援自動補全）")
    @app_commands.autocomplete(courses=_autocomplete_course)
    async def remove_personal_courses(self, interaction: discord.Interaction, courses: str) -> None:
        await interaction.response.defer(thinking=True)
        user_id = str(interaction.user.id)
        tokens = [normalize_course_no(t) for t in re.split(r"[,、;\s]+", courses) if t.strip()]
        if not tokens:
            await interaction.followup.send("⚠️ 請輸入要移除的課號。")
            return
        removed = [no for no in tokens if timetable_store.remove_course(user_id, no, semester=COURSE_SEMESTER)]
        not_found = [no for no in tokens if no not in removed]
        lines = []
        if removed:
            lines.append(f"🗑️ 已從個人課表移除：{'、'.join(f'`{no}`' for no in removed)}")
        if not_found:
            lines.append(f"❓ 課表中找不到：{'、'.join(f'`{no}`' for no in not_found)}")
        await interaction.followup.send("\n".join(lines))

    @timetable_group.command(name="清空", description="清空個人課表（可選擇只清空預帶必修）")
    @app_commands.describe(僅清空必修="設為 True 僅移除預帶必修（保留手動加入的課程）")
    async def clear_personal_timetable(
        self,
        interaction: discord.Interaction,
        僅清空必修: bool = False,
    ) -> None:
        await interaction.response.defer(thinking=True)
        user_id = str(interaction.user.id)
        src = "required" if 僅清空必修 else None
        cleared = timetable_store.clear_timetable(user_id, semester=COURSE_SEMESTER, source=src)
        scope = "預帶必修" if 僅清空必修 else "個人課表"
        await interaction.followup.send(f"🗑️ 已清空你的{scope}（共移除 **{cleared}** 門課）。")

    @timetable_group.command(name="帶入必修", description="依系所／學制／年級一鍵帶入官方班級必修至個人課表")
    @app_commands.describe(
        edu_code="可選：系級代碼（支援自動補全；留空則自動讀取 /設定 學籍）",
        班別="可選：甲、乙等；留空則自動讀取 /設定 學籍",
        學號後兩碼="可選：2 位數字（如 08）；留空則自動讀取 /設定 學籍",
    )
    @app_commands.autocomplete(edu_code=_autocomplete_edu_code)
    async def import_required_timetable(
        self,
        interaction: discord.Interaction,
        edu_code: str = "",
        班別: str = "",
        學號後兩碼: str = "",
    ) -> None:
        await interaction.response.defer(thinking=True)
        user_id = str(interaction.user.id)

        resolved_code = edu_code.strip()
        if resolved_code:
            parsed_edu = resolve_edu_input(resolved_code, semester=COURSE_SEMESTER, limit=25)
            if parsed_edu["status"] == "not_found":
                await interaction.followup.send(
                    f"⚠️ 無法辨識系級「{resolved_code}」，請改輸入如 `電機三`、`資工四` 或點選自動補全。",
                    ephemeral=True,
                )
                return
            if parsed_edu["status"] == "ambiguous":
                select_view = EduCodeSelectView(
                    interaction.user.id,
                    parsed_edu["candidates"],
                    semester=COURSE_SEMESTER,
                    raw_class=班別,
                    raw_suffix=學號後兩碼,
                    timetable_store=timetable_store,
                    import_required=True,
                )
                select_view.message = await interaction.followup.send(
                    f"🔍 找到 **{len(parsed_edu['candidates'])}** 個與「**{resolved_code}**」相符的系級，請點選確認以完成帶入必修：",
                    view=select_view,
                    ephemeral=True,
                    wait=True,
                )
                return
            resolved_code = str(parsed_edu["match"]["edu_code"])

        result = await import_edu_required(
            user_id,
            COURSE_SEMESTER,
            resolved_code,
            open_class=班別,
            student_id_suffix=學號後兩碼,
            store=timetable_store,
        )
        if result.get("missing_edu_code"):
            onboarding_view = OnboardingPromptView(
                interaction.user.id,
                semester=COURSE_SEMESTER,
                timetable_store=timetable_store,
            )
            onboarding_view.message = await interaction.followup.send(
                "⚠️ 尚未設定系級代碼。點擊下方按鈕即可立即設定學籍（支援如「資工三」「電機一」）並自動帶入官方必修！",
                view=onboarding_view,
                ephemeral=True,
                wait=True,
            )
            return

        effective_edu_code = result["edu_code"]
        effective_class = result.get("open_class") or ""
        added = result["added"]
        skipped = result["skipped"]
        notices = result["notices"]
        filtered_out = result.get("filtered_out") or []
        needs_student_id = result.get("needs_student_id") or []
        effective_suffix = result.get("student_id_suffix") or ""

        if not added and not skipped and not notices and not needs_student_id:
            await interaction.followup.send(
                f"❌ 查無 `{effective_edu_code}`（學期 {COURSE_SEMESTER}）的官方必修課程，請確認系級代碼或班別。"
            )
            return

        class_tag = f"｜班別：{effective_class}" if effective_class else ""
        suffix_tag = f"｜學號後兩碼：`{effective_suffix}`" if effective_suffix else ""
        lines = [
            f"🎓 **官方必修帶入完成**（`{effective_edu_code}`{class_tag}{suffix_tag}）",
            f"✅ 新增 **{len(added)}** 門必修課（以 `[必]` 標記於課表圖片）",
        ]
        if added:
            lines.append("• " + "、".join(f"`{c['course_no']}` {c['course_name']}" for c in added[:12]))
        if skipped:
            lines.append(f"ℹ️ 已存在略過：{len(skipped)} 門")
        if filtered_out and effective_suffix:
            lines.append(f"🎫 已依學號後兩碼 `{effective_suffix}` 自動排除 **{len(filtered_out)}** 門不符分流組別的必修課")
        if needs_student_id:
            lines.append(
                f"\n⚠️ **以下 {len(needs_student_id)} 門必修具有學號後兩碼分流限制，因尚未設定 `學號後兩碼` 而暫時略過：**"
            )
            for c in needs_student_id[:8]:
                lines.append(f"- `{c.get('CourseNo')}` {c.get('CourseName', '')}（{c.get('Contents', '')[:45]}）")
            lines.append("💡 請重新執行 `/課表 帶入必修` 並填入 `學號後兩碼`（例如 `08`），系統會記住你的設定並自動帶入符合組別。")
        if notices:
            lines.append("\n📢 **學校系統提醒：**")
            for note in notices[:5]:
                lines.append(f"- {note}")

        user_courses = await _hydrate_personal_courses(
            timetable_store.get_courses(user_id, semester=COURSE_SEMESTER)
        )
        if user_courses and RENDERER_PIL_AVAILABLE:
            buf = await asyncio.to_thread(
                render_weekly_timetable,
                user_courses,
                title=f"{interaction.user.display_name} 的個人課表（含官方必修）",
                subtitle=f"共 {len(user_courses)} 門課",
            )
            await interaction.followup.send(
                content="\n".join(lines)[:CHAT_MESSAGE_LIMIT],
                file=discord.File(buf, filename="required_timetable.png"),
            )
        else:
            await interaction.followup.send("\n".join(lines)[:CHAT_MESSAGE_LIMIT])

    @timetable_group.command(name="排課", description="輸入多門想選的課，自動找出所有不衝堂組合並畫成課表比較")
    @app_commands.describe(
        courses="課名或課號，用逗號分隔；同一門課的替代選項用 | 分隔。留空則使用你的追蹤清單",
        only_available="只考慮還有名額的班別（預設否）",
        sort="方案排序方式（預設：綜合推薦）",
    )
    @app_commands.choices(
        sort=[app_commands.Choice(name=label, value=key) for key, label in SORT_MODES.items()]
    )
    async def auto_schedule(
        self,
        interaction: discord.Interaction,
        courses: str = "",
        only_available: bool = False,
        sort: app_commands.Choice[str] | None = None,
    ) -> None:
        await interaction.response.defer(thinking=True)
        sort_mode = sort.value if sort else "balanced"

        raw_groups = parse_schedule_request(courses)
        if raw_groups:
            if len(raw_groups) > MAX_GROUPS:
                await interaction.followup.send(f"⚠️ 一次最多排 {MAX_GROUPS} 門課，請減少課程數量。")
                return
            groups = await _build_groups_from_request(raw_groups, only_available)
            source_text = "你輸入的課程"
        else:
            records = get_user_tracking_records(self.supabase, str(interaction.user.id))
            if not records:
                await interaction.followup.send(
                    "📭 請輸入想選的課，例如：`/排課 courses:微積分, 普通物理, 英文`\n"
                    "或先用 `/加追蹤` 將課程加入追蹤清單後再執行 `/排課`。"
                )
                return
            groups = await _build_groups_from_tracking(records, only_available)
            source_text = "你的追蹤清單（同課名視為擇一班別）"
            if len(groups) > MAX_GROUPS:
                await interaction.followup.send(
                    f"⚠️ 追蹤清單有 {len(groups)} 門不同的課，超過上限 {MAX_GROUPS}；請改用 `courses` 參數指定要排的課。"
                )
                return

        missing = [g.label for g in groups if not g.sections]
        if all(not g.sections for g in groups):
            hint = "（已排除額滿班別）" if only_available else ""
            await interaction.followup.send(f"❌ 找不到任何可排入的班別{hint}，請確認課名或課號。")
            return

        result = await asyncio.to_thread(
            generate_schedules,
            groups,
            sort_mode=sort_mode,
            max_results=MAX_SCHEDULE_OPTIONS,
        )
        if not result.options:
            await interaction.followup.send("❌ 找不到任何可行的排課組合。")
            return

        section_counts = "、".join(f"{g.label}×{len(g.sections)}" for g in groups if g.sections)
        header_lines = [
            f"🧩 **自動排課結果**（來源：{source_text}｜排序：{SORT_MODES.get(sort_mode, '綜合推薦')}）",
            f"候選班別：{section_counts}",
        ]
        found_text = f"{result.total_found}{'+' if result.truncated else ''}"
        if result.full_match:
            header_lines.append(
                f"✅ 共找到 **{found_text}** 種不衝堂組合，顯示前 {len(result.options)} 種。"
            )
        else:
            header_lines.append(
                f"⚠️ 無法把 {result.group_count} 門課全部排入；以下為最多可排 "
                f"**{result.options[0].course_count}** 門的 {found_text} 種組合。"
            )
        if missing:
            header_lines.append(f"❓ 查無可用班別：{'、'.join(missing)}")
        if result.truncated:
            header_lines.append("ℹ️ 組合數量過多，僅比較部分組合；可改用課號縮小範圍。")

        view = ScheduleCompareView(
            self.supabase,
            result,
            interaction.user.id,
            interaction.user.display_name,
            "\n".join(header_lines),
        )
        file = await view.render_file()
        if file:
            await interaction.followup.send(content=view.build_content(), file=file, view=view)
        else:
            await interaction.followup.send(content=view.build_content(), view=view)

    settings_group = app_commands.Group(name="設定", description="管理個人學籍資訊與查課偏好設定")

    @settings_group.command(name="學籍", description="設定你的系級、班別與學號後兩碼（支援直接輸入「電機三」「資工四」）")
    @app_commands.describe(
        系級="輸入中文系級或系碼（如 電機三、電機、資工四、EE3，或點選自動補全）",
        班別="可選：甲、乙或「不分班」",
        學號後兩碼="可選：2 位數字（例如 08），用於自動過濾分流必修與查課標示",
    )
    @app_commands.autocomplete(系級=_autocomplete_edu_code)
    async def set_academic_profile(
        self,
        interaction: discord.Interaction,
        系級: str,
        班別: str = "",
        學號後兩碼: str = "",
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        raw_input = 系級.strip()
        resolved = resolve_edu_input(raw_input, semester=COURSE_SEMESTER, limit=25)
        if resolved["status"] == "not_found":
            await interaction.followup.send(
                f"⚠️ 無法辨識系級「{raw_input}」，請輸入如 `電機三`、`資工四`、`電機碩` 或從自動補全選擇。",
                ephemeral=True,
            )
            return

        if resolved["status"] == "ambiguous":
            select_view = EduCodeSelectView(
                interaction.user.id,
                resolved["candidates"],
                semester=COURSE_SEMESTER,
                raw_class=班別,
                raw_suffix=學號後兩碼,
                timetable_store=timetable_store,
                import_required=False,
            )
            select_view.message = await interaction.followup.send(
                f"🔍 找到 **{len(resolved['candidates'])}** 個與「**{raw_input}**」相符的系級，請從下方選單點選確認：",
                view=select_view,
                ephemeral=True,
                wait=True,
            )
            return

        matched_entry = resolved["match"]
        code = str(matched_entry["edu_code"])
        dept_label = str(matched_entry.get("dept_label") or matched_entry.get("label") or code)
        grade = str(matched_entry.get("grade") or "")

        try:
            saved = upsert_user_settings(
                str(interaction.user.id),
                edu_code=code,
                dept_label=dept_label,
                open_class=班別,
                student_id_suffix=學號後兩碼,
                grade=grade,
            )
        except ValueError as exc:
            await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
            return

        if saved.get("student_id_suffix"):
            timetable_store.set_student_id_suffix(str(interaction.user.id), saved["student_id_suffix"])

        embed = _build_user_settings_embed(saved, title="✅ 個人學籍設定已儲存")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @settings_group.command(name="偏好", description="設定查課預設偏好（例如是否排除外校課程）")
    @app_commands.describe(排除外校課程="查課時是否預設排除臺大（3T）／師大（3N）外校課程")
    async def set_search_preferences(
        self,
        interaction: discord.Interaction,
        排除外校課程: bool,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        saved = upsert_user_settings(
            str(interaction.user.id),
            exclude_external=排除外校課程,
        )
        embed = _build_user_settings_embed(saved, title="✅ 查課偏好設定已更新")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @settings_group.command(name="檢視", description="檢視你目前儲存的個人學籍與查課偏好設定")
    async def view_settings(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        current = get_user_settings(str(interaction.user.id))
        if not current:
            await interaction.followup.send(
                "📭 你尚未建立個人設定，可使用 `/設定 學籍` 開始設定系級與學號後兩碼。",
                ephemeral=True,
            )
            return
        embed = _build_user_settings_embed(current)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @settings_group.command(name="清除", description="清除你的所有個人學籍與查課偏好設定")
    async def clear_settings(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        deleted = delete_user_settings(str(interaction.user.id))
        timetable_store.set_student_id_suffix(str(interaction.user.id), "")
        if deleted:
            await interaction.followup.send("🗑️ 已清除你的個人學籍與查課偏好設定。", ephemeral=True)
        else:
            await interaction.followup.send("ℹ️ 資料庫中目前沒有你的個人設定紀錄。", ephemeral=True)

    @timetable_group.command(name="衝堂", description="檢查個人課表或追蹤清單是否有節次／跨校衝堂")
    @app_commands.describe(來源="要檢查的來源：個人課表（預設）或追蹤清單")
    async def check_conflicts(
        self,
        interaction: discord.Interaction,
        來源: Literal["個人課表", "追蹤清單"] = "個人課表",
    ) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        user_id = str(interaction.user.id)

        if 來源 == "個人課表":
            personal = await _hydrate_personal_courses(
                timetable_store.get_courses(user_id, semester=COURSE_SEMESTER)
            )
            if len(personal) < 2:
                await interaction.followup.send("目前個人課表少於兩門課，沒有可檢查的衝堂組合。")
                return
            pairs: list[str] = []
            seen_pairs: set[tuple[str, str]] = set()
            for idx, course in enumerate(personal):
                others = personal[idx + 1 :]
                for hit in find_course_conflicts(others, course):
                    pair_key = tuple(sorted((course["course_no"], hit["course_no"])))
                    if pair_key in seen_pairs:
                        continue
                    seen_pairs.add(pair_key)
                    pairs.append(
                        f"- `{course['course_no']}` {course['course_name']} ⚔️ `{hit['course_no']}` {hit['course_name']}"
                    )
            if not pairs:
                await interaction.followup.send("✅ 你的個人課表目前沒有任何節次或跨校衝堂。")
                return
            await interaction.followup.send(
                "⚠️ **個人課表偵測到衝堂：**\n" + "\n".join(pairs) + "\n\n💡 可使用 `/課表 查看` 檢視視覺化週課表。"
            )
            return

        records = get_user_tracking_records(self.supabase, user_id)
        if len(records) < 2:
            await interaction.followup.send("目前追蹤少於兩門課，沒有可檢查的衝堂組合。")
            return

        tasks = [_fetch_first_course(normalize_course_no(item.get("course_no", ""))) for item in records]
        courses = await asyncio.gather(*tasks, return_exceptions=True)

        entries: list[tuple[str, str]] = []
        for record, course in zip(records, courses):
            if not isinstance(course, dict):
                continue
            time_text = _course_time(course)
            if not time_text or time_text == "未定":
                continue
            entries.append((f"{record.get('course_name', '未知課程')} ({record.get('course_no')})", time_text))

        conflicts = find_time_conflicts(entries)
        if not conflicts:
            await interaction.followup.send("✅ 追蹤清單目前沒有發現任何節次衝堂。")
            return

        lines = ["⚠️ **偵測到節次衝堂：**\n"]
        for slot, names in sorted(conflicts.items()):
            lines.append(f"- `{slot}`：{' / '.join(names)}\n")
        lines.append("\n💡 可使用 `/課表 查看 來源:追蹤清單` 查看完整視覺化課表。")
        await interaction.followup.send("".join(lines))

    tracking_group = app_commands.Group(name="追蹤", description="名額追蹤清單管理與每日摘要通知")

    @tracking_group.command(name="加入", description="將指定課程加入追蹤清單並開啟通知")
    @app_commands.describe(course_no="請輸入要追蹤的課號")
    @app_commands.autocomplete(course_no=_autocomplete_course)
    async def add_tracking(self, interaction: discord.Interaction, course_no: str) -> None:
        await interaction.response.defer(thinking=True)
        course_no = normalize_course_no(course_no)
        course = await _resolve_course(course_no, prefer_live=True)

        if not course:
            await interaction.followup.send(f"❌ 查無此課號 ({course_no})", ephemeral=True)
            return

        course_name = course.get("CourseName", "未知課程")
        user_id = str(interaction.user.id)
        existing = get_tracking_record(self.supabase, user_id, course_no)

        if existing:
            updated = update_tracking_fields(
                self.supabase,
                user_id,
                course_no,
                {"notify_enabled": True},
            )
            monitor.register_tracking_subscription(user_id, course_no, course_name, notify_enabled=True)
            if updated:
                await interaction.followup.send(f"📌 已將 **{course_name} ({course_no})** 轉為追蹤通知。")
            else:
                await interaction.followup.send("⚠️ 你已收藏或追蹤這門課，但更新通知設定失敗。", ephemeral=True)
            return

        success = insert_tracking_record(self.supabase, user_id, course_no, course_name)
        local_ok = monitor.register_tracking_subscription(user_id, course_no, course_name)
        if success or local_ok:
            await interaction.followup.send(f"📌 成功將 **{course_name} ({course_no})** 加入你的追蹤清單！")
        else:
            await interaction.followup.send("⚠️ 你可能已經追蹤過這門課了，或資料庫寫入失敗。", ephemeral=True)

    @tracking_group.command(name="清單", description="查看你的追蹤清單並進行通知／備註設定")
    async def view_tracking(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        records = get_user_tracking_records(self.supabase, str(interaction.user.id))
        if not records:
            await interaction.followup.send("📭 你的追蹤清單目前是空的喔！", ephemeral=True)
            return

        course_nos = [normalize_course_no(item.get("course_no", "")) for item in records]
        tracker_counts = get_course_tracker_counts(self.supabase, course_nos)
        content = await _format_tracking_page(records, 0, tracker_counts)
        view = TrackingListView(self.supabase, records, interaction.user.id, page=0, tracker_counts=tracker_counts)
        view.message = await interaction.followup.send(
            content,
            view=view,
            wait=True,
        )

    @tracking_group.command(name="移除", description="從追蹤清單中移除指定課程")
    @app_commands.describe(course_no="請輸入要取消追蹤的課號")
    @app_commands.autocomplete(course_no=_autocomplete_course)
    async def remove_tracking(self, interaction: discord.Interaction, course_no: str) -> None:
        await interaction.response.defer(thinking=True)
        course_no = normalize_course_no(course_no)
        user_id = str(interaction.user.id)
        deleted = delete_tracking_record(self.supabase, user_id, course_no)
        local_deleted = monitor.unregister_tracking_subscription(user_id, course_no)

        if deleted or local_deleted:
            await interaction.followup.send(f"🗑️ 已將課號 **{course_no}** 從你的清單中移除。")
        else:
            await interaction.followup.send(f"❓ 清單裡好像沒有課號為 **{course_no}** 的課喔！", ephemeral=True)

    @tracking_group.command(name="摘要", description="立即私訊今日追蹤課程摘要")
    async def daily_summary(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        records = get_user_tracking_records(self.supabase, str(interaction.user.id))
        if not records:
            await interaction.followup.send("📭 你的追蹤清單目前是空的喔！")
            return

        course_nos = [normalize_course_no(item.get("course_no", "")) for item in records]
        tracker_counts = get_course_tracker_counts(self.supabase, course_nos)
        content = await _format_tracking_page(records, 0, tracker_counts)
        try:
            await interaction.user.send("🌅 **今日追蹤課程摘要**\n" + content)
            await interaction.followup.send("✅ 已將今日摘要私訊給你。")
        except Exception:
            await interaction.followup.send("⚠️ 無法傳送私訊給你（請確認已開啟伺服器私訊權限）。")

    voice_group = app_commands.Group(name="語音", description="語音頻道連線、中文 TTS 廣播與語音念課表")

    @voice_group.command(name="加入", description="讓機器人加入你所在的語音頻道")
    async def voice_join(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ 語音功能僅能在伺服器頻道使用。", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        try:
            vc = await voice_manager.join(interaction.user)
            ch_name = getattr(getattr(vc, "channel", None), "name", "語音頻道")
            await interaction.followup.send(f"🎙️ 已加入語音頻道 **{ch_name}**！")
        except (FfmpegNotFoundError, VoiceServiceError) as exc:
            await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
        except Exception as exc:
            logger.exception("加入語音頻道失敗")
            await interaction.followup.send(f"⚠️ 加入語音頻道失敗：{exc}", ephemeral=True)

    @voice_group.command(name="離開", description="讓機器人離開語音頻道並清空佇列")
    async def voice_leave(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ 語音功能僅能在伺服器頻道使用。", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        left = await voice_manager.leave(interaction.guild)
        if left:
            await interaction.followup.send("👋 已離開語音頻道並清空播放佇列。")
        else:
            await interaction.followup.send("ℹ️ 機器人目前未連線到任何語音頻道。", ephemeral=True)

    @voice_group.command(name="說話", description="在語音頻道播報中文 TTS 語音（未在頻道時自動加入）")
    @app_commands.describe(內容="要播報的文字（單次上限 150 字，自動過濾網址與符號）")
    async def voice_speak(self, interaction: discord.Interaction, 內容: str) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ 語音功能僅能在伺服器頻道使用。", ephemeral=True)
            return
        cleaned = clean_tts_text(內容)
        if not cleaned:
            await interaction.response.send_message("⚠️ 清理後沒有可播報的文字內容。", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        try:
            if not voice_manager.has_active_connection(interaction.guild.id):
                await voice_manager.join(interaction.user)
            await voice_manager.enqueue_tts(interaction.guild.id, cleaned)
            await interaction.followup.send(f"🗣️ 已排入語音播報：「{cleaned[:60]}{'…' if len(cleaned) > 60 else ''}」")
        except (FfmpegNotFoundError, VoiceServiceError) as exc:
            await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
        except Exception as exc:
            logger.exception("TTS 語音播報失敗")
            await interaction.followup.send(f"⚠️ 語音播報失敗：{exc}", ephemeral=True)

    @voice_group.command(name="念課表", description="用中文語音播報你的個人課表（未填星期則念今天）")
    @app_commands.describe(星期="可選：週一～週日 或 M/T/W/R/F/S/U（留空為今天）")
    async def voice_read_timetable(self, interaction: discord.Interaction, 星期: str = "") -> None:
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ 語音功能僅能在伺服器頻道使用。", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        user_id = str(interaction.user.id)
        courses = await _hydrate_personal_courses(
            timetable_store.get_courses(user_id, semester=COURSE_SEMESTER)
        )
        speech = format_timetable_speech(courses, weekday=星期)
        try:
            if not voice_manager.has_active_connection(interaction.guild.id):
                await voice_manager.join(interaction.user)
            await voice_manager.enqueue_tts(interaction.guild.id, speech)
            await interaction.followup.send(f"📅 **語音念課表已排入**\n{speech}")
        except (FfmpegNotFoundError, VoiceServiceError) as exc:
            await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
        except Exception as exc:
            logger.exception("語音念課表失敗")
            await interaction.followup.send(f"⚠️ 語音念課表失敗：{exc}", ephemeral=True)

    music_group = app_commands.Group(name="音樂", description="YouTube 語音頻道音樂播放（搶課通知會自動優先插播）")

    @music_group.command(name="播放", description="搜尋歌名或貼上 YouTube 網址播放音樂（未在頻道時自動加入）")
    @app_commands.describe(查詢="輸入歌名關鍵字或 YouTube 網址")
    async def music_play(self, interaction: discord.Interaction, 查詢: str) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ 音樂功能僅能在伺服器頻道使用。", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        try:
            if not voice_manager.has_active_connection(interaction.guild.id):
                await voice_manager.join(interaction.user)
            track = await search_track(查詢, requester_id=interaction.user.id)
            pos = await voice_manager.enqueue_music(interaction.guild.id, track)
            status_title = "🎵 開始播放" if pos == 0 else f"🎵 已加入佇列（第 {pos} 首）"
            embed = discord.Embed(
                title=status_title,
                description=f"**{track.title}**\n⏱️ {track.formatted_duration()}｜點播：<@{interaction.user.id}>",
                color=discord.Color.green(),
            )
            await interaction.followup.send(embed=embed)
        except (FfmpegNotFoundError, VoiceServiceError, MusicResolutionError) as exc:
            await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
        except Exception as exc:
            logger.exception("音樂播放失敗")
            await interaction.followup.send(f"⚠️ 音樂播放失敗：{exc}", ephemeral=True)

    @music_group.command(name="暫停", description="暫停目前播放的音樂")
    async def music_pause(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ 音樂功能僅能在伺服器頻道使用。", ephemeral=True)
            return
        if voice_manager.pause(interaction.guild.id):
            await interaction.response.send_message("⏸️ 已暫停播放。")
        else:
            await interaction.response.send_message("ℹ️ 目前沒有正在播放的音樂。", ephemeral=True)

    @music_group.command(name="繼續", description="繼續播放暫停中的音樂")
    async def music_resume(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ 音樂功能僅能在伺服器頻道使用。", ephemeral=True)
            return
        if voice_manager.resume(interaction.guild.id):
            await interaction.response.send_message("▶️ 已恢復播放。")
        else:
            await interaction.response.send_message("ℹ️ 目前沒有暫停中的音樂。", ephemeral=True)

    @music_group.command(name="跳過", description="跳過目前播放的曲目")
    async def music_skip(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ 音樂功能僅能在伺服器頻道使用。", ephemeral=True)
            return
        if voice_manager.skip(interaction.guild.id):
            await interaction.response.send_message("⏭️ 已跳過目前曲目。")
        else:
            await interaction.response.send_message("ℹ️ 目前沒有可跳過的曲目。", ephemeral=True)

    @music_group.command(name="清單", description="查看目前播放與待播音樂佇列（最多前 10 首）")
    async def music_queue_list(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ 音樂功能僅能在伺服器頻道使用。", ephemeral=True)
            return
        snap = voice_manager.get_queue_snapshot(interaction.guild.id)
        current = snap.get("current_track")
        upcoming = snap.get("music_queue") or []
        if not current and not upcoming:
            await interaction.response.send_message("📭 目前播放清單是空的。", ephemeral=True)
            return

        embed = discord.Embed(title="🎶 音樂播放清單", color=discord.Color.blurple())
        if current is not None:
            state = "⏸️ 暫停中" if snap.get("is_paused") else "▶️ 播放中"
            embed.add_field(
                name=state,
                value=f"**{current.title}**（{current.formatted_duration()}）",
                inline=False,
            )
        if upcoming:
            lines = [
                f"`{idx}.` {t.title[:36]}（{t.formatted_duration()}）"
                for idx, t in enumerate(upcoming[:10], start=1)
            ]
            if len(upcoming) > 10:
                lines.append(f"…另有 {len(upcoming) - 10} 首")
            embed.add_field(
                name=f"待播（共 {len(upcoming)} 首）",
                value="\n".join(lines)[:1024],
                inline=False,
            )
        await interaction.response.send_message(embed=embed)

    @music_group.command(name="停止", description="停止音樂並清空待播清單（維持語音連線）")
    async def music_stop(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ 音樂功能僅能在伺服器頻道使用。", ephemeral=True)
            return
        if voice_manager.stop(interaction.guild.id):
            await interaction.response.send_message("⏹️ 已停止播放並清空待播清單。")
        else:
            await interaction.response.send_message("ℹ️ 目前沒有使用中的播放佇列。", ephemeral=True)

    system_group = app_commands.Group(name="系統", description="機器人系統健康檢查與管理統計")

    @system_group.command(name="狀態", description="檢查系統、API、監控任務與中文字型狀態")
    async def health_check(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        supabase_ok = check_supabase_connection(self.supabase)
        api_ok = bool(await fetch_course_data(build_course_payload(course_no="GE3910301")))
        monitor_running = bool(getattr(self.bot, "_monitor_task", None) and self.bot._monitor_task.is_running())
        daily_running = bool(getattr(self.bot, "_daily_summary_task", None) and self.bot._daily_summary_task.is_running())
        font_info = get_font_status()
        font_line = (
            f"✅ `{font_info['path']}`"
            if font_info["found"]
            else "⚠️ 未偵測到中文字型（課表圖片可能亂碼）"
        )
        await interaction.followup.send(
            "**系統狀態**\n"
            f"Discord：✅ 已連線\n"
            f"Supabase：{'✅' if supabase_ok else '❌'}\n"
            f"查課 API：{'✅' if api_ok else '❌'}\n"
            f"監控任務：{'✅ 執行中' if monitor_running else '❌ 未執行'}\n"
            f"每日摘要：{'✅ 執行中' if daily_running else '❌ 未執行'}\n"
            f"Gemini 模型：`{get_active_gemini_model()}`\n"
            f"課表繪圖 (Pillow)：{'✅ 可用' if RENDERER_PIL_AVAILABLE else '⚠️ 未安裝（使用文字模式）'}\n"
            f"課表中文字型：{font_line}"
        )

    @system_group.command(name="管理", description="查看管理統計（需伺服器管理權限或機器人管理員）")
    async def admin_stats(self, interaction: discord.Interaction) -> None:
        is_bot_admin = bool(ADMIN_NOTIFY_USER_ID and str(interaction.user.id) == str(ADMIN_NOTIFY_USER_ID).strip())
        has_guild_perm = bool(
            interaction.guild is not None
            and getattr(interaction.user, "guild_permissions", None)
            and interaction.user.guild_permissions.manage_guild
        )
        if not (is_bot_admin or has_guild_perm):
            await interaction.response.send_message(
                "⚠️ 此指令需要「管理伺服器」權限（或由機器人管理員執行）。",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)
        stats = get_tracking_stats(self.supabase)
        monitor_running = bool(getattr(self.bot, "_monitor_task", None) and self.bot._monitor_task.is_running())
        daily_running = bool(getattr(self.bot, "_daily_summary_task", None) and self.bot._daily_summary_task.is_running())
        await interaction.followup.send(
            "**管理統計**\n"
            f"追蹤筆數：{stats['records']}\n"
            f"使用者數：{stats['users']}\n"
            f"課程數：{stats['courses']}\n"
            f"監控任務：{'執行中' if monitor_running else '未執行'}\n"
            f"每日摘要：{'執行中' if daily_running else '未執行'}",
            ephemeral=True,
        )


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


def create_bot(supabase):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    configure_timetable_supabase(supabase)
    configure_user_settings_supabase(supabase)
    intents = discord.Intents.default()
    intents.message_content = True

    bot = commands.Bot(command_prefix="$", intents=intents, help_command=None)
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
                await bot.add_cog(CourseTrackingCog(bot, supabase))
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

            logger.info("✅ 自動監聽系統 (monitor.py) 已啟動！")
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
