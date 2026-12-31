"""互動式 Discord UI 元件（課程搜尋分頁、空位篩選、即時追蹤切換）。"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from math import ceil
from typing import Any

import discord

import monitor
from config import COURSE_SEMESTER
from course_api import normalize_course_no
from course_search import seat_info
from database import (
    delete_tracking_record,
    get_tracking_record,
    insert_tracking_record,
)
from formatters import format_search_results
from mcp_tutorial import send_mcp_tutorial_ephemeral

logger = logging.getLogger(__name__)

SyllabusCallback = Callable[[discord.Interaction, dict], Awaitable[None]]

# 追蹤仍在記憶體中存活的 CourseSearchView 訊息 ID，避免 DynamicItem 與活躍 View 重複觸發
_ACTIVE_COURSE_VIEW_MESSAGE_IDS: set[int] = set()
_PERSISTENT_RUNTIME: dict[str, Any] = {
    "supabase": None,
    "timetable_store": None,
    "on_syllabus_click": None,
}


def configure_persistent_runtime(
    *,
    supabase=None,
    timetable_store=None,
    on_syllabus_click: SyllabusCallback | None = None,
) -> None:
    """註冊 Bot 重啟後 DynamicItem 所需的共用的執行期依賴（Supabase、課表儲存、大綱回呼）。"""
    _PERSISTENT_RUNTIME["supabase"] = supabase
    _PERSISTENT_RUNTIME["timetable_store"] = timetable_store
    _PERSISTENT_RUNTIME["on_syllabus_click"] = on_syllabus_click


def _make_course_custom_id(action: str, semester: str, course_no: str) -> str:
    safe_sem = re.sub(r"[^0-9A-Za-z]", "", str(semester or COURSE_SEMESTER)) or COURSE_SEMESTER
    safe_no = re.sub(r"[^0-9A-Za-z_-]", "", normalize_course_no(course_no))
    return f"v1:course:{action}:{safe_sem}:{safe_no}"[:100]


class PersistentCourseActionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"v1:course:(?P<action>track|timetable|syllabus):(?P<semester>[0-9A-Za-z]+):(?P<course_no>[A-Za-z0-9_-]+)",
):
    """無狀態持久化課程按鈕：即使 Bot 重啟，舊的 /查課 卡片按鈕仍可正常操作而不報互動失敗。"""

    def __init__(
        self,
        *,
        action: str,
        semester: str,
        course_no: str,
        item: discord.ui.Button | None = None,
    ) -> None:
        self.action = action
        self.semester = semester
        self.course_no = normalize_course_no(course_no)
        btn = item or discord.ui.Button(
            label=self.course_no,
            style=discord.ButtonStyle.secondary,
            custom_id=_make_course_custom_id(self.action, self.semester, self.course_no),
        )
        super().__init__(btn)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> PersistentCourseActionButton:
        return cls(
            action=match.group("action"),
            semester=match.group("semester"),
            course_no=match.group("course_no"),
            item=item,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        msg = getattr(interaction, "message", None)
        msg_id = getattr(msg, "id", None)
        if msg_id is not None and msg_id in _ACTIVE_COURSE_VIEW_MESSAGE_IDS:
            return False
        return True

    async def _resolve_course_dict(self) -> dict:
        from course_api import build_course_payload, fetch_course_data
        from course_search import catalog

        target_no = self.course_no
        if self.semester == COURSE_SEMESTER and catalog.ready:
            for c in catalog.courses:
                if normalize_course_no(str(c.get("CourseNo") or "")) == target_no:
                    return dict(c)
        try:
            rows = await fetch_course_data(build_course_payload(course_no=target_no, semester=self.semester))
            for r in rows or []:
                if normalize_course_no(str(r.get("CourseNo") or "")) == target_no:
                    return dict(r)
            if rows:
                return dict(rows[0])
        except Exception:
            logger.debug("DynamicItem 查詢課程資料失敗：%s", target_no, exc_info=True)
        return {"CourseNo": target_no, "CourseName": target_no}

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)

        course = await self._resolve_course_dict()
        course_name = str(course.get("CourseName") or self.course_no)
        user_id = str(interaction.user.id)

        if self.action == "syllabus":
            cb = _PERSISTENT_RUNTIME.get("on_syllabus_click")
            if cb is None:
                await interaction.followup.send("⚠️ 尚未設定大綱查詢功能。", ephemeral=True)
                return
            await cb(interaction, course)
            return

        if self.action == "timetable":
            from timetable_service import default_store

            store = _PERSISTENT_RUNTIME.get("timetable_store") or default_store
            existing_courses = store.get_courses(user_id, semester=self.semester)
            in_tt = any(
                normalize_course_no(str(c.get("course_no") or c.get("CourseNo") or "")) == self.course_no
                for c in existing_courses
            )
            if in_tt:
                removed = store.remove_course(user_id, self.course_no, semester=self.semester)
                msg = (
                    f"➖ 已將 **{course_name} ({self.course_no})** 移出你的 {self.semester} 個人課表。"
                    if removed
                    else f"⚠️ 移出 **{course_name} ({self.course_no})** 失敗，請稍後再試。"
                )
            else:
                res = store.import_courses(user_id, [course], source="manual", semester=self.semester)
                msg = (
                    f"➕ 已將 **{course_name} ({self.course_no})** 加入你的 {self.semester} 個人課表。"
                    if res.get("added")
                    else f"ℹ️ **{course_name} ({self.course_no})** 已在你的課表中。"
                )
            await interaction.followup.send(msg, ephemeral=True)
            return

        if self.action == "track":
            supabase = _PERSISTENT_RUNTIME.get("supabase")
            existing = get_tracking_record(supabase, user_id, self.course_no) if supabase is not None else None
            if existing is not None:
                deleted_db = delete_tracking_record(supabase, user_id, self.course_no) if supabase is not None else False
                deleted_local = monitor.unregister_tracking_subscription(user_id, self.course_no)
                if deleted_db or deleted_local:
                    _clear_monitor_cache(user_id, self.course_no)
                    msg = f"🔕 已取消追蹤 **{course_name} ({self.course_no})**。"
                else:
                    msg = f"⚠️ 取消追蹤 **{course_name} ({self.course_no})** 失敗，請稍後再試。"
            else:
                inserted_db = (
                    insert_tracking_record(supabase, user_id, self.course_no, course_name)
                    if supabase is not None
                    else False
                )
                inserted_local = monitor.register_tracking_subscription(user_id, self.course_no, course_name)
                if inserted_db or inserted_local:
                    _clear_monitor_cache(user_id, self.course_no)
                    msg = f"🔔 已開始追蹤 **{course_name} ({self.course_no})**，名額變動時將立即通知你！"
                else:
                    msg = f"⚠️ 加入追蹤 **{course_name} ({self.course_no})** 失敗，請稍後再試。"
            await interaction.followup.send(msg, ephemeral=True)


def _truncate_label(text: str, max_len: int = 80) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def _clear_monitor_cache(user_id: str, course_no: str) -> None:
    """清除背景監控任務的快取，讓新增／取消追蹤狀態立即生效。"""
    key = (user_id, course_no)
    monitor.notified_records.discard(key)
    monitor.last_remaining.pop(key, None)


class CourseTrackToggleButton(discord.ui.Button["CourseSearchView"]):
    """單一課程的追蹤／取消追蹤切換按鈕。"""

    def __init__(
        self,
        course: dict,
        course_no: str,
        *,
        is_tracked: bool,
        semester: str = COURSE_SEMESTER,
        row: int = 0,
    ):
        self.course = course
        self.course_no = course_no
        label = (
            _truncate_label(f"🔕 取消追蹤 {course_no}")
            if is_tracked
            else _truncate_label(f"🔔 追蹤 {course_no}")
        )
        style = (
            discord.ButtonStyle.danger
            if is_tracked
            else discord.ButtonStyle.success
        )
        super().__init__(
            label=label,
            style=style,
            custom_id=_make_course_custom_id("track", semester, course_no),
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        await view._handle_track_toggle(interaction, self.course, self.course_no)


class CourseTimetableToggleButton(discord.ui.Button["CourseSearchView"]):
    """單一課程的加入／移出個人課表切換按鈕。"""

    def __init__(
        self,
        course: dict,
        course_no: str,
        *,
        in_timetable: bool,
        semester: str = COURSE_SEMESTER,
        row: int = 1,
    ):
        self.course = course
        self.course_no = course_no
        label = (
            _truncate_label(f"➖ 移出課表 {course_no}")
            if in_timetable
            else _truncate_label(f"➕ 加入課表 {course_no}")
        )
        style = (
            discord.ButtonStyle.secondary
            if in_timetable
            else discord.ButtonStyle.primary
        )
        super().__init__(
            label=label,
            style=style,
            custom_id=_make_course_custom_id("timetable", semester, course_no),
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        await view._handle_timetable_toggle(interaction, self.course, self.course_no)


class CourseSyllabusButton(discord.ui.Button["CourseSearchView"]):
    """單一課程的大綱與配分查詢按鈕（由外部提供 async callback）。"""

    def __init__(
        self,
        course: dict,
        course_no: str,
        *,
        semester: str = COURSE_SEMESTER,
        row: int = 2,
    ):
        self.course = course
        self.course_no = course_no
        super().__init__(
            label=_truncate_label(f"📖 大綱與配分 {course_no}"),
            style=discord.ButtonStyle.secondary,
            custom_id=_make_course_custom_id("syllabus", semester, course_no),
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        await view._handle_syllabus_click(interaction, self.course)


class CourseSearchView(discord.ui.View):
    """課程搜尋結果互動面板：分頁、只看有空位即時篩選、一鍵追蹤／取消追蹤。"""

    def __init__(
        self,
        supabase,
        courses: list[dict],
        author_id: int,
        keyword: str,
        page: int = 0,
        page_size: int = 5,
        tracker_counts: dict[str, int] | None = None,
        only_available: bool = False,
        tracked_course_nos: set[str] | None = None,
        on_syllabus_click: SyllabusCallback | None = None,
        student_id_suffix: str = "",
        personal_courses: list[dict] | None = None,
        timetable_store=None,
        show_onboarding_nudge: bool = False,
        semester: str = COURSE_SEMESTER,
        freshness_note: str = "",
        *,
        timeout: float | None = 180.0,
    ):
        super().__init__(timeout=timeout)
        self.supabase = supabase
        self.all_courses: list[dict] = list(courses)
        self.author_id = author_id
        self.keyword = keyword
        self.page_size = max(1, min(int(page_size), 5))
        self.tracker_counts: dict[str, int] = {
            normalize_course_no(str(k)): int(v)
            for k, v in (tracker_counts or {}).items()
            if str(k).strip()
        }
        self.only_available = bool(only_available)
        self.tracked_course_nos: set[str] = {
            normalize_course_no(str(c))
            for c in (tracked_course_nos or set())
            if str(c).strip()
        }
        self.on_syllabus_click = on_syllabus_click
        self.student_id_suffix = str(student_id_suffix or "").strip()
        self.personal_courses: list[dict] = list(personal_courses or [])
        self.timetable_store = timetable_store
        self.show_onboarding_nudge = bool(show_onboarding_nudge)
        self.semester = str(semester or COURSE_SEMESTER)
        self.freshness_note = str(freshness_note or "").strip()
        self.timetable_course_nos: set[str] = {
            normalize_course_no(str(c.get("course_no") or c.get("CourseNo") or ""))
            for c in self.personal_courses
            if str(c.get("course_no") or c.get("CourseNo") or "").strip()
        }
        self._pending_tracks: set[str] = set()
        self._message: discord.Message | None = None
        self._timed_out: bool = False

        self.filtered_courses: list[dict] = []
        self._apply_filters()
        self.page = min(max(int(page), 0), self.total_pages - 1)
        self._build_items()

    @property
    def message(self) -> discord.Message | None:
        return self._message

    @message.setter
    def message(self, value: discord.Message | None) -> None:
        old_id = getattr(self._message, "id", None)
        if old_id is not None:
            _ACTIVE_COURSE_VIEW_MESSAGE_IDS.discard(old_id)
        self._message = value
        new_id = getattr(value, "id", None)
        if new_id is not None:
            _ACTIVE_COURSE_VIEW_MESSAGE_IDS.add(new_id)

    @property
    def courses(self) -> list[dict]:
        """目前篩選後的課程清單。"""
        return self.filtered_courses

    @property
    def total_pages(self) -> int:
        return max(1, ceil(len(self.filtered_courses) / self.page_size))

    @property
    def current_page_courses(self) -> list[dict]:
        start = self.page * self.page_size
        return self.filtered_courses[start : start + self.page_size]

    def _apply_filters(self) -> None:
        if self.only_available:
            self.filtered_courses = [
                course
                for course in self.all_courses
                if seat_info(course).remaining > 0
            ]
        else:
            self.filtered_courses = list(self.all_courses)

    def _build_items(self) -> None:
        self.clear_items()
        page_courses = self.current_page_courses

        # 智慧救援：開啟「只看有空位」後為 0 筆，但放寬空位後有課程 -> 顯示一鍵切換額滿課程按鈕
        if self.only_available and not self.filtered_courses and self.all_courses:
            rescue_btn = discord.ui.Button(
                label="👀 顯示已額滿課程（可直接追蹤）",
                style=discord.ButtonStyle.primary,
                row=0,
            )
            rescue_btn.callback = self._toggle_available_callback
            self.add_item(rescue_btn)
            return

        # row=0：導覽與篩選（上一頁、頁碼、下一頁、只看有空位）
        prev_button = discord.ui.Button(
            label="上一頁",
            style=discord.ButtonStyle.secondary,
            disabled=self.page <= 0,
            row=0,
        )
        page_indicator = discord.ui.Button(
            label=f"第 {self.page + 1} / {self.total_pages} 頁",
            style=discord.ButtonStyle.secondary,
            disabled=True,
            row=0,
        )
        next_button = discord.ui.Button(
            label="下一頁",
            style=discord.ButtonStyle.secondary,
            disabled=self.page >= self.total_pages - 1,
            row=0,
        )
        available_button = discord.ui.Button(
            label="🟢 只看有空位：開" if self.only_available else "⚪ 只看有空位：關",
            style=(
                discord.ButtonStyle.success
                if self.only_available
                else discord.ButtonStyle.secondary
            ),
            row=0,
        )

        prev_button.callback = self._prev_page_callback
        next_button.callback = self._next_page_callback
        available_button.callback = self._toggle_available_callback

        self.add_item(prev_button)
        self.add_item(page_indicator)
        self.add_item(next_button)
        self.add_item(available_button)

        if self.show_onboarding_nudge:
            nudge_btn = discord.ui.Button(
                label="⚙️ 設定學籍",
                style=discord.ButtonStyle.primary,
                row=0,
            )
            nudge_btn.callback = self._open_onboarding_modal
            self.add_item(nudge_btn)

        if not page_courses:
            return

        # 單筆課程時：嚴格雙排佈局（row=0 導覽篩選，row=1 單課三大互動按鈕）
        if len(page_courses) == 1:
            course = page_courses[0]
            course_no = normalize_course_no(str(course.get("CourseNo") or ""))
            if course_no:
                self.add_item(
                    CourseTimetableToggleButton(
                        course,
                        course_no,
                        in_timetable=(course_no in self.timetable_course_nos),
                        semester=self.semester,
                        row=1,
                    )
                )
                self.add_item(
                    CourseTrackToggleButton(
                        course,
                        course_no,
                        is_tracked=(course_no in self.tracked_course_nos),
                        semester=self.semester,
                        row=1,
                    )
                )
                if self.on_syllabus_click is not None:
                    self.add_item(CourseSyllabusButton(course, course_no, semester=self.semester, row=1))
            return

        # 多筆課程時：分排擺放（每排最多 5 顆，避免超過 Discord 單排限制）
        for course in page_courses:
            course_no = normalize_course_no(str(course.get("CourseNo") or ""))
            if not course_no:
                continue
            self.add_item(
                CourseTrackToggleButton(
                    course,
                    course_no,
                    is_tracked=(course_no in self.tracked_course_nos),
                    semester=self.semester,
                    row=1,
                )
            )

        for course in page_courses:
            course_no = normalize_course_no(str(course.get("CourseNo") or ""))
            if not course_no:
                continue
            self.add_item(
                CourseTimetableToggleButton(
                    course,
                    course_no,
                    in_timetable=(course_no in self.timetable_course_nos),
                    semester=self.semester,
                    row=2,
                )
            )

        if self.on_syllabus_click is not None:
            for course in page_courses:
                course_no = normalize_course_no(str(course.get("CourseNo") or ""))
                if not course_no:
                    continue
                self.add_item(CourseSyllabusButton(course, course_no, semester=self.semester, row=3))

    def build_content(self) -> str:
        """產生目前分頁與篩選狀態的顯示文字。"""
        if not self.filtered_courses:
            if self.only_available and self.all_courses:
                return (
                    f"🔍 共有 **{len(self.all_courses)}** 門符合「**{self.keyword}**」的課程，"
                    "但目前已**全數額滿**（尚無有空位的課程）。\n"
                    "👇 點擊下方「👀 顯示已額滿課程（可直接追蹤）」按鈕，即可瀏覽並訂閱名額釋出通知。"
                )
            return format_search_results(
                [],
                self.keyword,
                page=0,
                limit=self.page_size,
                tracker_counts=self.tracker_counts,
                student_id_suffix=self.student_id_suffix,
                personal_courses=self.personal_courses,
            )

        body = format_search_results(
            self.filtered_courses,
            self.keyword,
            page=self.page,
            limit=self.page_size,
            tracker_counts=self.tracker_counts,
            student_id_suffix=self.student_id_suffix,
            personal_courses=self.personal_courses,
        )
        if self.only_available:
            header = (
                f"🟢 **篩選條件：只看有空位**（符合 {len(self.filtered_courses)} / "
                f"共 {len(self.all_courses)} 筆）\n"
            )
            body = header + body
        if self.show_onboarding_nudge:
            body += "\n💡 *設定學籍後可自動檢查衝堂與學號分流，點上方「⚙️ 設定學籍」即可 30 秒完成！*"
        if self.freshness_note:
            note_line = f"\n🕒 *{self.freshness_note}*"
            if len(body) + len(note_line) <= 2000:
                body += note_line
        return body

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "只有原始使用者可操作此按鈕。",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        self._timed_out = True
        msg_id = getattr(self._message, "id", None)
        if msg_id is not None:
            _ACTIVE_COURSE_VIEW_MESSAGE_IDS.discard(msg_id)
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is not None:
            timeout_note = "\n\n⌛ *此查詢面板已逾時，按鈕已停用，請重新執行 `/查課`。*"
            content = self.build_content()
            if len(content) + len(timeout_note) <= 2000:
                content += timeout_note
            try:
                await self.message.edit(content=content, view=self)
            except Exception:
                logger.debug("更新逾時查詢面板訊息失敗（訊息可能已被刪除）", exc_info=True)

    async def _ensure_author(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "只有原始使用者可操作此按鈕。",
                ephemeral=True,
            )
            return False
        return True

    async def _prev_page_callback(self, interaction: discord.Interaction) -> None:
        await self._change_page(interaction, self.page - 1)

    async def _next_page_callback(self, interaction: discord.Interaction) -> None:
        await self._change_page(interaction, self.page + 1)

    async def _change_page(self, interaction: discord.Interaction, page: int) -> None:
        if not await self._ensure_author(interaction):
            return
        self.page = min(max(page, 0), self.total_pages - 1)
        self._build_items()
        await interaction.response.edit_message(content=self.build_content(), view=self)

    async def _toggle_available_callback(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        self.only_available = not self.only_available
        self._apply_filters()
        self.page = 0
        self._build_items()
        await interaction.response.edit_message(content=self.build_content(), view=self)

    async def _open_onboarding_modal(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        await interaction.response.send_modal(
            AcademicOnboardingModal(semester=self.semester, timetable_store=self.timetable_store)
        )

    async def _handle_timetable_toggle(
        self,
        interaction: discord.Interaction,
        course: dict,
        course_no: str,
    ) -> None:
        if not await self._ensure_author(interaction):
            return

        course_no = normalize_course_no(course_no)
        if not interaction.response.is_done():
            await interaction.response.defer()

        from timetable_service import default_store, normalize_course as normalize_tt_course

        store = self.timetable_store if self.timetable_store is not None else default_store
        user_id = str(interaction.user.id)
        course_name = str(course.get("CourseName") or "未知課程")
        in_tt = course_no in self.timetable_course_nos

        if in_tt:
            removed = store.remove_course(user_id, course_no)
            if removed or course_no in self.timetable_course_nos:
                self.timetable_course_nos.discard(course_no)
                self.personal_courses = [
                    c for c in self.personal_courses
                    if normalize_course_no(str(c.get("course_no") or c.get("CourseNo") or "")) != course_no
                ]
                action_msg = f"➖ 已將 **{course_name} ({course_no})** 移出你的個人課表。"
            else:
                action_msg = f"⚠️ 移出 **{course_name} ({course_no})** 失敗，請稍後再試。"
        else:
            res = store.import_courses(user_id, [course], source="manual")
            if res["added"] or course_no not in self.timetable_course_nos:
                self.timetable_course_nos.add(course_no)
                norm_c = normalize_tt_course(course)
                norm_c["source"] = "manual"
                self.personal_courses.append(norm_c)
                action_msg = f"➕ 已將 **{course_name} ({course_no})** 加入你的個人課表。"
            else:
                action_msg = f"ℹ️ **{course_name} ({course_no})** 已在你的個人課表中。"

        total_credits = 0.0
        for item in self.personal_courses:
            try:
                total_credits += float(item.get("credit") or item.get("CreditPoint") or 0)
            except (TypeError, ValueError):
                pass
        credit_summary = f"\n📚 目前個人課表共 **{len(self.personal_courses)}** 門（總學分約 **{total_credits:g}**）。"

        self._build_items()
        await interaction.edit_original_response(content=self.build_content(), view=self)
        await interaction.followup.send(action_msg + credit_summary, ephemeral=True)

    async def _handle_syllabus_click(
        self,
        interaction: discord.Interaction,
        course: dict,
    ) -> None:
        if not await self._ensure_author(interaction):
            return
        if self.on_syllabus_click is None:
            await interaction.response.send_message(
                "⚠️ 尚未設定大綱查詢功能。",
                ephemeral=True,
            )
            return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        await self.on_syllabus_click(interaction, course)

    async def _handle_track_toggle(
        self,
        interaction: discord.Interaction,
        course: dict,
        course_no: str,
    ) -> None:
        if not await self._ensure_author(interaction):
            return

        course_no = normalize_course_no(course_no)
        if course_no in self._pending_tracks:
            await interaction.response.send_message(
                f"⏳ 正在處理 **{course_no}** 的追蹤請求，請稍候再試。",
                ephemeral=True,
            )
            return

        self._pending_tracks.add(course_no)
        try:
            if not interaction.response.is_done():
                await interaction.response.defer()

            user_id = str(interaction.user.id)
            course_name = str(course.get("CourseName") or "未知課程")
            existing = (
                get_tracking_record(self.supabase, user_id, course_no)
                if self.supabase is not None
                else None
            )
            is_tracked = (existing is not None) or (course_no in self.tracked_course_nos)

            if is_tracked:
                deleted_db = (
                    delete_tracking_record(self.supabase, user_id, course_no)
                    if self.supabase is not None
                    else False
                )
                deleted_local = monitor.unregister_tracking_subscription(user_id, course_no)
                if deleted_db or deleted_local or existing is None:
                    self.tracked_course_nos.discard(course_no)
                    _clear_monitor_cache(user_id, course_no)
                    if (deleted_db or deleted_local) and self.tracker_counts.get(course_no, 0) > 0:
                        self.tracker_counts[course_no] -= 1
                    feedback = f"🔕 已取消追蹤 **{course_name} ({course_no})**。"
                else:
                    feedback = f"⚠️ 取消追蹤 **{course_name} ({course_no})** 失敗，請稍後再試。"
            else:
                inserted_db = (
                    insert_tracking_record(
                        self.supabase,
                        user_id,
                        course_no,
                        course_name,
                    )
                    if self.supabase is not None
                    else False
                )
                inserted_local = monitor.register_tracking_subscription(
                    user_id,
                    course_no,
                    course_name,
                )
                if inserted_db or inserted_local:
                    self.tracked_course_nos.add(course_no)
                    _clear_monitor_cache(user_id, course_no)
                    self.tracker_counts[course_no] = self.tracker_counts.get(course_no, 0) + 1
                    feedback = (
                        f"🔔 已開始追蹤 **{course_name} ({course_no})**，"
                        "背景監控將自動偵測名額變動並通知你（重啟後亦自動恢復）。"
                    )
                else:
                    feedback = f"⚠️ 加入追蹤 **{course_name} ({course_no})** 失敗，請稍後再試。"

            self._build_items()
            await interaction.edit_original_response(content=self.build_content(), view=self)
            await interaction.followup.send(feedback, ephemeral=True)
        except Exception:
            logger.exception("切換課程追蹤狀態時發生錯誤：course_no=%s", course_no)
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    f"⚠️ 處理 **{course_no}** 追蹤狀態時發生錯誤，請稍後再試。",
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    f"⚠️ 處理 **{course_no}** 追蹤狀態時發生錯誤，請稍後再試。",
                    ephemeral=True,
                )
        finally:
            self._pending_tracks.discard(course_no)


class ImportCoursesToTimetableView(discord.ui.View):
    """將檔案／截圖辨識出的有效課號一鍵匯入個人課表（timetable_service）。"""

    def __init__(
        self,
        courses: list[dict],
        author_id: int,
        *,
        store=None,
        timeout: float | None = 180.0,
    ):
        super().__init__(timeout=timeout)
        self.courses: list[dict] = list(courses)
        self.author_id = author_id
        self.store = store
        self.message: discord.Message | None = None
        self._imported: bool = False

        import_btn = discord.ui.Button(
            label=_truncate_label(f"📥 一鍵匯入我的課表（共 {len(self.courses)} 門）"),
            style=discord.ButtonStyle.success,
        )
        import_btn.callback = self._import_callback
        self._import_btn = import_btn
        self.add_item(import_btn)

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時匯入課表按鈕失敗", exc_info=True)

    async def _import_callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此按鈕。", ephemeral=True)
            return
        if self._imported:
            await interaction.response.send_message("ℹ️ 這些課程已經匯入過你的個人課表了。", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        from timetable_service import default_store, find_course_conflicts

        target_store = self.store if self.store is not None else default_store
        user_id = str(interaction.user.id)
        existing = target_store.get_courses(user_id)

        conflict_lines: list[str] = []
        for candidate in self.courses:
            conflicts = find_course_conflicts(existing, candidate)
            if conflicts:
                names = "、".join(f"{c['course_name']}({c['course_no']})" for c in conflicts)
                conflict_lines.append(
                    f"⚠️ `{candidate.get('CourseNo')}` {candidate.get('CourseName', '')} 與 {names} 衝堂"
                )

        result = target_store.import_courses(user_id, self.courses, source="manual")
        self._imported = True
        self._import_btn.disabled = True
        self._import_btn.label = "✅ 已匯入我的課表"
        try:
            await interaction.edit_original_response(view=self)
        except Exception:
            logger.debug("更新匯入按鈕狀態失敗", exc_info=True)

        lines = [f"📥 已匯入 **{len(result['added'])}** 門課至你的個人課表。"]
        if result["added"]:
            lines.append("新增：" + "、".join(f"`{no}`" for no in result["added"]))
        if result["skipped"]:
            lines.append("已存在略過：" + "、".join(f"`{no}`" for no in result["skipped"]))
        if conflict_lines:
            lines.append("\n".join(conflict_lines))
        lines.append("💡 使用 `/課表` 產生視覺化週課表圖片。")
        message = "\n".join(lines)
        if len(message) > 1950:
            message = message[:1900].rsplit("\n", 1)[0] + "\n…（衝堂明細過長已省略，請用 `/課表` 查看）"
        await interaction.followup.send(message, ephemeral=True)


class ChatActionView(discord.ui.View):
    """ /聊 回覆按鈕：寫入動作確認／取消、清除記憶、（可選）一鍵匯入課表。

    LLM 提出的寫入動作只在使用者按「確認」後才透過 execute_write_fn 執行。
    未綁 Moodle／未設學籍時附引導按鈕，點了直接開對應面板（ephemeral、僅本人）。
    """

    def __init__(
        self,
        author_id: int,
        *,
        pending_actions: list | None = None,
        execute_write_fn: Callable[[Any], Awaitable[dict]] | None = None,
        clear_memory_fn: Callable[[], Awaitable[None]] | None = None,
        import_courses: list[dict] | None = None,
        show_moodle_bind_button: bool = False,
        show_settings_button: bool = False,
        timetable_store=None,
        semester: str = COURSE_SEMESTER,
        timeout: float | None = 600.0,
    ):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.pending_actions = list(pending_actions or [])
        self.execute_write_fn = execute_write_fn
        self.clear_memory_fn = clear_memory_fn
        self.timetable_store = timetable_store
        self.semester = semester
        self.message: discord.Message | None = None
        self._done: set[int] = set()

        for idx, action in enumerate(self.pending_actions[:4]):
            confirm = discord.ui.Button(
                label=_truncate_label(f"✅ 確認{action.label}"),
                style=(
                    discord.ButtonStyle.danger
                    if getattr(action, "danger", False)
                    else discord.ButtonStyle.success
                ),
                row=idx,
            )
            confirm.callback = self._make_confirm(idx)
            self.add_item(confirm)
            cancel = discord.ui.Button(
                label="取消",
                style=discord.ButtonStyle.secondary,
                row=idx,
            )
            cancel.callback = self._make_cancel(idx)
            self.add_item(cancel)

        if import_courses:
            self._import_view = ImportCoursesToTimetableView(import_courses, author_id)
            for item in self._import_view.children:
                if isinstance(item, discord.ui.Button):
                    item.row = 4
                    self.add_item(item)

        if show_moodle_bind_button:
            bind_btn = discord.ui.Button(
                label="🎓 前往綁定",
                style=discord.ButtonStyle.primary,
                row=4,
            )
            bind_btn.callback = self._moodle_bind_callback
            self.add_item(bind_btn)

        if show_settings_button:
            settings_btn = discord.ui.Button(
                label="⚙️ 前往設定",
                style=discord.ButtonStyle.primary,
                row=4,
            )
            settings_btn.callback = self._settings_callback
            self.add_item(settings_btn)

        clear_btn = discord.ui.Button(
            label="🗑️ 清除記憶",
            style=discord.ButtonStyle.secondary,
            row=4,
        )
        clear_btn.callback = self._clear_callback
        self.add_item(clear_btn)

    async def _moodle_bind_callback(self, interaction: discord.Interaction) -> None:
        """開 Moodle 綁定面板（與 /moodle 未綁定時同一面板，ephemeral）。"""
        await interaction.response.defer(ephemeral=True)
        from moodle_store import default_moodle_store
        from moodle_views import MoodleSettingsView, build_moodle_settings_embed
        from user_settings import get_effective_semester, get_user_settings

        uid = str(interaction.user.id)
        binding = default_moodle_store.get_binding(uid)
        view = MoodleSettingsView(
            interaction.user.id,
            store=default_moodle_store,
            timetable_store=self.timetable_store,
            semester=get_effective_semester(get_user_settings(uid), self.semester),
        )
        view.message = await interaction.followup.send(
            embed=build_moodle_settings_embed(binding),
            view=view,
            ephemeral=True,
            wait=True,
        )

    async def _settings_callback(self, interaction: discord.Interaction) -> None:
        """開 /設定 面板（ephemeral），讓使用者補學籍。"""
        await interaction.response.defer(ephemeral=True)
        from user_settings import get_effective_semester, get_user_settings

        current = get_user_settings(str(interaction.user.id))
        view = SettingsDashboardView(
            interaction.user.id,
            semester=get_effective_semester(current, self.semester),
            timetable_store=self.timetable_store,
        )
        view.message = await interaction.followup.send(
            embed=build_user_settings_embed(current),
            view=view,
            ephemeral=True,
            wait=True,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此按鈕。", ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時 /聊 按鈕失敗", exc_info=True)

    def _disable_row(self, row: int) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button) and item.row == row:
                item.disabled = True

    async def _refresh(self, interaction: discord.Interaction) -> None:
        try:
            await interaction.edit_original_response(view=self)
        except Exception:
            logger.debug("更新 /聊 按鈕狀態失敗", exc_info=True)

    def _make_confirm(self, idx: int):
        async def _callback(interaction: discord.Interaction) -> None:
            if idx in self._done:
                await interaction.response.send_message("ℹ️ 這個動作已經處理過了。", ephemeral=True)
                return
            self._done.add(idx)
            await interaction.response.defer(ephemeral=True)
            action = self.pending_actions[idx]
            if self.execute_write_fn is None:
                result = {"ok": False, "message": "⚠️ 執行環境未就緒，請稍後再試。"}
            else:
                try:
                    result = await self.execute_write_fn(action)
                except Exception:
                    logger.exception("/聊 寫入動作執行失敗（%s）", action.tool)
                    result = {"ok": False, "message": "⚠️ 執行失敗，請稍後再試。"}
            self._disable_row(idx)
            await self._refresh(interaction)
            await interaction.followup.send(str(result.get("message") or "完成。"), ephemeral=True)

        return _callback

    def _make_cancel(self, idx: int):
        async def _callback(interaction: discord.Interaction) -> None:
            if idx in self._done:
                await interaction.response.send_message("ℹ️ 這個動作已經處理過了。", ephemeral=True)
                return
            self._done.add(idx)
            action = self.pending_actions[idx]
            self._disable_row(idx)
            await interaction.response.defer(ephemeral=True)
            await self._refresh(interaction)
            await interaction.followup.send(f"已取消：{action.label}。", ephemeral=True)

        return _callback

    async def _clear_callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if self.clear_memory_fn is not None:
            try:
                await self.clear_memory_fn()
            except Exception:
                logger.exception("清除 /聊 記憶失敗")
                await interaction.followup.send("⚠️ 清除記憶失敗，請稍後再試。", ephemeral=True)
                return
        await interaction.followup.send("🗑️ 已清除你的 /聊 對話記憶與檔案脈絡。", ephemeral=True)


# ---------------------------------------------------------------------------
# 公開共享 /help 互動教學面板（5 分頁 Embed + 下拉選單）
# ---------------------------------------------------------------------------

HELP_PAGE_META: list[tuple[str, str, str, str]] = [
    ("home", "🏠", "總覽首頁", "指令總覽與快速上手"),
    ("search", "🔍", "智慧查課與大綱", "自然語言查課與大綱重點"),
    ("monitor", "🔔", "即時名額追蹤", "名額釋出私訊通知"),
    ("timetable", "📅", "個人課表與衝堂", "週課表圖與跨校衝堂"),
    ("chat_file", "📎", "AI 助理（@／私訊／聊）", "對話查課／Moodle／讀檔"),
    ("mcp", "🔌", "MCP 外部 AI 串接", "接 Gemini／ChatGPT／Claude"),
]


def _build_help_home_embed() -> discord.Embed:
    from config import is_voice_enabled

    voice_on = is_voice_enabled()
    cmd_lines = [
        "🔍 `/查課` — 找課、看大綱、加課表、追蹤",
        "📅 `/課表` — 週課表、帶必修、匯入／移除" + ("／念課表" if voice_on else ""),
        "🔔 `/追蹤` — 追蹤清單與名額通知",
        "⚙️ `/設定` — 學籍、主題、查課範圍、死線提醒",
    ]
    if voice_on:
        cmd_lines.append("🎵 `/音樂` — YouTube 播放面板")
        cmd_lines.append("🎙️ `/語音` — 語音待機與 TTS")
    cmd_lines.append("🎓 `/moodle` — 作業、成績、通知、檔案與 AI 分析")
    cmd_lines.append("🔌 `/mcp` — 領個人 KEY 接外部 AI")
    cmd_lines.append("📎 `/聊` — 跟 AI 對話查課／作業／成績，也可 @機器人 或私訊直接聊")
    cmd_lines.append("📖 `/help` — 本教學選單")

    cmd_count = len(cmd_lines)
    embed = discord.Embed(
        title="🏠 臺科大選課小幫手",
description="查課、排課、搶名額。個人資料依帳號獨立保存，下方選單切換教學。",
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name=f"指令（{cmd_count}）",
        value="\n".join(cmd_lines),
        inline=False,
    )
    embed.add_field(
        name="🚀 3 步上手",
        value=(
            "1️⃣ 點藍鈕設學籍＋帶入必修\n"
            "2️⃣ `/查課` 找課，按鈕加課表或追蹤\n"
            "3️⃣ `/課表` 看週課表"
        ),
        inline=False,
    )
    embed.add_field(
        name="🌐 GPA 查詢",
        value="歷年 GPA 與課程評價：[myNTUST](https://myntust.com/)",
        inline=False,
    )
    embed.set_footer(text="1/6")
    return embed


def _build_help_search_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🔍 智慧查課與大綱",
        description="自動補全、別名縮寫、空位篩選。",
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="查詢範例",
        value=(
            "• `週四下午不衝堂的人文通識`\n"
            "• `有空位的自然科學` / `英語授課通識`\n"
            "• `大一體育` / `興趣體育` / `大一英文`\n"
            "• 縮寫：`計概`、`普物`、`資結`、`os`、`ai`"
        ),
        inline=False,
    )
    embed.add_field(
        name="卡片按鈕",
        value=(
            "• **只看有空位** — 即時篩選未額滿\n"
            "• **➕ 加入課表** — 同步寫入個人課表\n"
            "• **📖 大綱與配分** — 查期中期末、分組與合開\n"
            "• **🌐 GPA 查詢** — [myNTUST](https://myntust.com/) 歷年成績分佈"
        ),
        inline=False,
    )
    embed.set_footer(text="2/6")
    return embed


def _build_help_monitor_embed() -> discord.Embed:
    from config import is_voice_enabled

    voice_on = is_voice_enabled()
    desc = (
        "每 2 分鐘盯盤，名額釋出立刻私訊＋語音插播。"
        if voice_on
        else "每 2 分鐘盯盤，名額釋出立刻私訊。"
    )
    embed = discord.Embed(
        title="🔔 即時名額追蹤",
        description=desc,
        color=discord.Color.blurple(),
    )
    ops = [
        "• `/查課` 卡片直接點 **🔔 追蹤**（再點取消）",
        "• `/追蹤` — 看名額、取消追蹤、私訊摘要",
    ]
    if voice_on:
        ops.append("• `/語音` — 進語音待機，名額釋出時優先插播提醒")
    embed.add_field(
        name="操作",
        value="\n".join(ops),
        inline=False,
    )
    embed.add_field(
        name="自動恢復",
        value="訂閱存雲端，重啟自動續盯。卡片顯示 🔥 追蹤人數。",
        inline=False,
    )
    embed.set_footer(text="3/6")
    return embed


def _build_help_timetable_embed() -> discord.Embed:
    from config import is_voice_enabled

    embed = discord.Embed(
        title="📅 個人課表與跨校衝堂",
        description="臺科大／台大（`3T`）／師大（`3N`）衝堂判定。",
        color=discord.Color.blurple(),
    )
    lines = [
        "• 週課表圖＋總學分，5 套主題在 `/設定` 切換",
        "• **📥 帶入必修** — 依學籍一鍵帶入",
        "• **🏫 班級課表** — `/課表` 類型選「班級課表」看全班開課",
        "• **➕ 匯入課號**・**🗑️ 移除課程**・**🧹 清空** — 面板按鈕操作",
        "• **追蹤自動進課表** — 追蹤的課自動同步；取消追蹤只移除追蹤來源",
        "• **🖼️ 背景圖**・**📸 TAT 截圖匯入** — `/課表` 附圖參數",
    ]
    if is_voice_enabled():
        lines.append("• **🔊 念今日課表** — 語音播報今天課程與教室")
    embed.add_field(
        name="功能",
        value="\n".join(lines),
        inline=False,
    )
    embed.add_field(
        name="💡 小技巧",
        value="先在 `/設定` 填系級（如 `電機三`）與學號後兩碼，自動過濾分流必修。",
        inline=False,
    )
    embed.set_footer(text="4/6｜必修課以金框 [必] 標示")
    return embed


def _build_help_chat_file_embed() -> discord.Embed:
    embed = discord.Embed(
        title="📎 AI 助理",
        description="不用指令：群組 @機器人、私訊直接講，或用 `/聊`。AI 會自己查資料回答，並記得上下文。",
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="可以問（預設查最新學期）",
        value=(
            "• 查課／課表：「週四下午不衝堂的人文通識」「給我課表圖」「幫我排課避開早八」\n"
            "• Moodle：「這週有什麼作業」「分析這份作業」「我成績如何」（需先綁定）\n"
            "• 音樂（伺服器頻道）：「播放周杰倫」「下一首」「音量 80」\n"
            "• 設定／MCP：「把主題換櫻花粉」「作業提前一天提醒我就好」「領 MCP KEY」\n"
            "• 課表截圖／背景：附截圖說「匯入課表」自動辨識匯入；附圖說「設為課表背景」換背景，按確認後生效\n"
            "• 天氣與追問：「今天會下雨嗎」「那第二門呢」會記得上一輪結果"
        ),
        inline=False,
    )
    embed.add_field(
        name="寫入要確認",
        value=(
            "查詢直接回答；會改資料或影響別人的事（追蹤、課表、音樂、設定、套用排課、"
            "解除綁定、領 KEY、繳交作業、換課表背景、匯入課表截圖）都會先跳確認按鈕，按了才生效。"
            "繳交作業要先附上檔案，確認前會顯示課程／作業／檔案摘要。"
        ),
        inline=False,
    )
    embed.add_field(
        name="檔案與截圖",
        value=(
            "• **PDF / DOCX / PPTX / XLSX / XLS / ZIP / TXT / 程式碼**（15 MB 內）、**圖片**（8 MB 內）\n"
            "• 辨識出 2 門以上課號附 **📥 一鍵匯入課表**"
        ),
        inline=False,
    )
    embed.add_field(
        name="記憶",
        value="記最近 20 輪，閒置 24 小時自動清除；回覆下方有 **🗑️ 清除記憶** 按鈕。",
        inline=False,
    )
    embed.set_footer(text="5/6｜/聊 與私訊僅你本人可見，群組 @ 會公開回覆")
    return embed


def _build_help_mcp_embed() -> discord.Embed:
    from mcp_admin import default_tunnel_config, format_mcp_url

    domain = default_tunnel_config.ngrok_domain
    fixed_url = format_mcp_url(f"https://{domain}" if domain else None)
    embed = discord.Embed(
        title="🔌 MCP 外部 AI 串接",
        description="把 Moodle、課表、查課接到 ChatGPT／Gemini／Claude，用自然語言查詢與操作（寫入會先跟你確認）。",
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="🌐 MCP 固定網址",
        value=(
            f"連接器填這個（ngrok 固定網址，重開不變、不用更新）：\n```\n{fixed_url}\n```"
            if fixed_url
            else "⚠️ 主機尚未設定 NGROK_DOMAIN，目前沒有固定網址；"
            "範例格式 `https://captive-imperfect-unmarked.ngrok-free.dev/mcp`，"
            "實際網址以 `/mcp` 面板顯示為準。"
        ),
        inline=False,
    )
    embed.add_field(
        name="串接步驟",
        value=(
            "1️⃣ `/moodle` 完成 SSO 綁定\n"
            "2️⃣ `/mcp` 領個人 KEY（只顯示一次，先存好），成功訊息會附固定網址\n"
            "3️⃣ 在 ChatGPT（開發者模式）／Gemini／Claude 新增自訂 MCP 連接器，"
            "填上方固定網址（`https://<固定網域>/mcp`）\n"
            "4️⃣ OAuth 授權頁輸入個人 KEY（只查得到自己的資料）\n"
            "5️⃣ 開始問：作業、成績、通知、教材、查課、課表、天氣，也能加追蹤、排課、改設定\n"
            "🎬 不會設定就點下方「教學影片」看 Gemini 設定示範"
        ),
        inline=False,
    )
    embed.add_field(
        name="範例",
        value=(
            "• 「我這週有什麼作業要交？」\n"
            "• 「幫我看演算法作業的說明和附件」\n"
            "• 「我星期三有哪些課？查週四下午有空位的英文通識」\n"
            "• 「把這門課加追蹤」「作業提前一天提醒我就好」（AI 會先列摘要、你同意才執行）"
        ),
        inline=False,
    )
    embed.add_field(
        name="常見問題",
        value=(
            "• 連不上：先看 `/mcp` 面板 Server 是否正常、網址是否為最新\n"
            "• 網址固定：ngrok 固定網址（例 `https://captive-imperfect-unmarked.ngrok-free.dev/mcp`），重開不變、不用更新連接器\n"
            "• ngrok 連不上：免費版有瀏覽器警告頁，部分連接器會被擋；先確認 `/mcp` 面板 tunnel 已啟動、主機 .env 已設 NGROK_AUTHTOKEN／NGROK_DOMAIN\n"
            "• 查不到資料：先確認 `/moodle` 已完成綁定\n"
            "• KEY 不要外流：等同你本人資料的鑰匙，遺失就到 `/mcp` 重新產生\n"
            "• 不能做的：音樂、繳交作業、解除綁定不在 MCP 內，請回 Discord / Moodle 操作"
        ),
        inline=False,
    )
    embed.set_footer(text="6/6｜勿分享個人 KEY")
    return embed


HELP_EMBED_BUILDERS: dict[str, Callable[[], discord.Embed]] = {
    "home": _build_help_home_embed,
    "search": _build_help_search_embed,
    "monitor": _build_help_monitor_embed,
    "timetable": _build_help_timetable_embed,
    "chat_file": _build_help_chat_file_embed,
    "mcp": _build_help_mcp_embed,
}


def build_help_embed(page: str = "home") -> discord.Embed:
    """依分頁鍵值建構 /help 對應的 Discord Embed。"""
    builder = HELP_EMBED_BUILDERS.get(page, _build_help_home_embed)
    return builder()


class IssueReportModal(discord.ui.Modal, title="🐛 問題回報與建議"):
    """透過 /help 讓使用者快速回報錯誤或提出功能建議。"""

    def __init__(self, *, supabase=None) -> None:
        super().__init__()
        self.supabase = supabase
        self.category_input = discord.ui.TextInput(
            label="回報類型（如：錯誤回報、查課異常、功能許願）",
            placeholder="例如：錯誤回報",
            default="錯誤回報",
            required=True,
            max_length=32,
        )
        self.detail_input = discord.ui.TextInput(
            label="詳細說明（請描述操作步驟或期望功能）",
            placeholder="例如：執行 /查課 輸入「微積分」時沒有回應...",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=1000,
        )
        self.add_item(self.category_input)
        self.add_item(self.detail_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        from config import ADMIN_NOTIFY_USER_ID
        from telemetry import submit_issue_report

        category = str(self.category_input.value or "錯誤回報").strip()
        detail = str(self.detail_input.value or "").strip()
        submit_issue_report(
            interaction.user.id,
            getattr(interaction.user, "display_name", str(interaction.user)),
            category,
            detail,
            supabase=self.supabase,
        )
        await interaction.response.send_message(
            f"✅ 已收到你的「**{category}**」回報！感謝協助改善臺科大選課小幫手。",
            ephemeral=True,
        )
        if ADMIN_NOTIFY_USER_ID and str(ADMIN_NOTIFY_USER_ID).isdigit():
            try:
                client = getattr(interaction, "client", None)
                if client is not None:
                    admin = client.get_user(int(ADMIN_NOTIFY_USER_ID)) or await client.fetch_user(int(ADMIN_NOTIFY_USER_ID))
                    if admin is not None:
                        await admin.send(
                            f"🐛 **新使用者回報（{category}）**\n"
                            f"回報者：{interaction.user} (`{interaction.user.id}`)\n"
                            f"內容：{detail[:1500]}"
                        )
            except Exception:
                logger.debug("轉發問題回報給管理員失敗", exc_info=True)


class HelpView(discord.ui.View):
    """公開共享的 /help 互動面板：5 分頁下拉選單 + 30 秒快速上手按鈕（不限制互動者身分）。"""

    def __init__(
        self,
        *,
        initial_page: str = "home",
        supabase=None,
        semester: str = COURSE_SEMESTER,
        timetable_store=None,
        on_syllabus_click: SyllabusCallback | None = None,
        timeout: float | None = 300.0,
    ):
        super().__init__(timeout=timeout)
        self.current_page: str = initial_page if initial_page in HELP_EMBED_BUILDERS else "home"
        self.supabase = supabase
        self.semester = semester
        self.timetable_store = timetable_store
        self.on_syllabus_click = on_syllabus_click
        self.message: discord.Message | None = None

        self._select = self._create_select()
        self.add_item(self._select)

        setup_btn = discord.ui.Button(
            label="⚙️ 30 秒設定學籍＆帶入必修",
            style=discord.ButtonStyle.primary,
            row=1,
        )
        try_btn = discord.ui.Button(
            label="🔍 一鍵試玩智慧查課",
            style=discord.ButtonStyle.success,
            row=1,
        )
        myntust_btn = discord.ui.Button(
            label="🌐 myNTUST 查 GPA",
            style=discord.ButtonStyle.link,
            url="https://myntust.com/",
            row=1,
        )
        report_btn = discord.ui.Button(
            label="🐛 回報問題",
            style=discord.ButtonStyle.secondary,
            row=2,
        )
        self._tutorial_btn = discord.ui.Button(
            label="🎬 教學影片",
            style=discord.ButtonStyle.secondary,
            row=2,
        )
        setup_btn.callback = self._on_setup
        try_btn.callback = self._on_try_search
        report_btn.callback = self._on_report_issue
        self._tutorial_btn.callback = self._on_mcp_tutorial
        self.add_item(setup_btn)
        self.add_item(try_btn)
        self.add_item(myntust_btn)
        self.add_item(report_btn)
        self._sync_tutorial_button()

    def _sync_tutorial_button(self) -> None:
        """教學影片按鈕只出現在 /help 的 MCP 分頁。"""
        if self.current_page == "mcp":
            if self._tutorial_btn not in self.children:
                self.add_item(self._tutorial_btn)
        elif self._tutorial_btn in self.children:
            self.remove_item(self._tutorial_btn)

    def _build_options(self) -> list[discord.SelectOption]:
        return [
            discord.SelectOption(
                label=label,
                value=key,
                emoji=emoji,
                description=description,
                default=(key == self.current_page),
            )
            for key, emoji, label, description in HELP_PAGE_META
        ]

    def _create_select(self) -> discord.ui.Select:
        select = discord.ui.Select(
            placeholder="📚 選擇要查看的功能教學分頁…",
            options=self._build_options(),
            min_values=1,
            max_values=1,
            row=0,
        )
        select.callback = self._on_select
        return select

    async def _on_select(self, interaction: discord.Interaction) -> None:
        selected = self._select.values[0] if self._select.values else "home"
        if selected not in HELP_EMBED_BUILDERS:
            selected = "home"
        self.current_page = selected
        self._select.options = self._build_options()
        self._sync_tutorial_button()
        await interaction.response.edit_message(
            embed=build_help_embed(self.current_page),
            view=self,
        )

    async def _on_setup(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            AcademicOnboardingModal(
                semester=self.semester,
                timetable_store=self.timetable_store,
                import_required=True,
            )
        )

    async def _on_try_search(self, interaction: discord.Interaction) -> None:
        try_view = QuickTrySearchView(
            supabase=self.supabase,
            author_id=interaction.user.id,
            semester=self.semester,
            timetable_store=self.timetable_store,
            on_syllabus_click=self.on_syllabus_click,
        )
        await interaction.response.send_message(
            "🔍 **免打字體驗智慧查課！** 請點選下方任一範例立即查看即時卡片：",
            view=try_view,
            ephemeral=True,
        )
        try:
            try_view.message = await interaction.original_response()
        except Exception:
            logger.debug("取得試玩面板訊息失敗", exc_info=True)

    async def _on_mcp_tutorial(self, interaction: discord.Interaction) -> None:
        from mcp_admin import default_tunnel_config, format_mcp_url

        domain = default_tunnel_config.ngrok_domain
        await send_mcp_tutorial_ephemeral(
            interaction,
            fixed_url=format_mcp_url(f"https://{domain}" if domain else None),
        )

    async def _on_report_issue(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(IssueReportModal(supabase=self.supabase))

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時 /help 選單失敗", exc_info=True)


# ---------------------------------------------------------------------------
# 零斷點引導：設定學籍 Modal + 一鍵接續帶入必修
# ---------------------------------------------------------------------------


async def _save_and_import_edu_entry(
    interaction: discord.Interaction,
    entry: dict,
    *,
    semester: str,
    raw_class: str,
    raw_suffix: str,
    timetable_store=None,
    import_required: bool = True,
) -> None:
    from timetable_service import default_store, import_edu_required
    from user_settings import upsert_user_settings

    edu_code = str(entry["edu_code"])
    dept_label = str(entry.get("dept_label") or entry.get("label") or edu_code)
    grade = str(entry.get("grade") or "")
    user_id = str(interaction.user.id)

    try:
        saved = upsert_user_settings(
            user_id,
            edu_code=edu_code,
            dept_label=dept_label,
            open_class=raw_class,
            student_id_suffix=raw_suffix,
            grade=grade,
            semester=semester,
        )
    except ValueError as exc:
        await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
        return

    store = timetable_store if timetable_store is not None else default_store
    if saved.get("student_id_suffix"):
        store.set_student_id_suffix(user_id, saved["student_id_suffix"])

    if not import_required:
        await interaction.followup.send(
            f"✅ 已儲存學籍：**{dept_label}**（`{edu_code}`）"
            + (f"｜學年度：`{saved['semester']}`" if saved.get("semester") else "")
            + (f"｜班別：{saved['open_class']}" if saved.get("open_class") else "")
            + (f"｜學號後兩碼：`{saved['student_id_suffix']}`" if saved.get("student_id_suffix") else "")
            + "\n💡 接著可在 `/課表` 點擊「📥 帶入必修」一鍵匯入官方必修！",
            ephemeral=True,
        )
        return

    res = await import_edu_required(
        user_id,
        semester,
        edu_code,
        open_class=saved.get("open_class", ""),
        student_id_suffix=saved.get("student_id_suffix", ""),
        store=store,
    )
    lines = [
        f"✅ 已儲存學籍：**{dept_label}**"
        + (f"｜班別：{saved['open_class']}" if saved.get("open_class") else "")
        + (f"｜學號後兩碼：`{saved['student_id_suffix']}`" if saved.get("student_id_suffix") else ""),
        f"🎓 已自動帶入 **{len(res['added'])}** 門官方必修至你的個人課表！",
    ]
    if res["added"]:
        lines.append("• " + "、".join(f"`{c['course_no']}` {c['course_name']}" for c in res["added"][:10]))
    if res.get("filtered_out"):
        lines.append(f"🎫 已自動排除 {len(res['filtered_out'])} 門不符學號分流組別的必修課")
    if res.get("needs_student_id"):
        lines.append(
            f"⚠️ 另有 {len(res['needs_student_id'])} 門分流必修因未填學號後兩碼暫略過，可用 `/設定` 補填。"
        )
    if res.get("notices"):
        lines.append("📢 系統提醒：" + "；".join(res["notices"][:3]))
    lines.append("💡 立即使用 `/課表` 檢視視覺化週課表圖片與互動面板！")

    user_courses = store.get_courses(user_id, semester=semester)
    from timetable_renderer import PIL_AVAILABLE, load_background_image, render_weekly_timetable
    from user_settings import get_effective_timetable_theme

    if user_courses and PIL_AVAILABLE:
        buf = await asyncio.to_thread(
            render_weekly_timetable,
            user_courses,
            title=f"{interaction.user.display_name} 的個人課表（預帶必修預覽）",
            subtitle=f"共 {len(user_courses)} 門課",
            theme=get_effective_timetable_theme(saved),
            background_image=load_background_image(user_id),
        )
        await interaction.followup.send(
            content="\n".join(lines)[:1900],
            file=discord.File(buf, filename="required_timetable.png"),
            ephemeral=True,
        )
    else:
        await interaction.followup.send("\n".join(lines)[:1900], ephemeral=True)


class EduCodeSelectView(discord.ui.View):
    """口語系級比對出多個候選項目時，供使用者點選確認並完成必修匯入。"""

    def __init__(
        self,
        author_id: int,
        candidates: list[dict],
        *,
        semester: str,
        raw_class: str = "",
        raw_suffix: str = "",
        timetable_store=None,
        import_required: bool = True,
        timeout: float | None = 180.0,
    ):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.candidates = {str(c["edu_code"]): c for c in candidates[:25] if c.get("edu_code")}
        self.semester = semester
        self.raw_class = raw_class
        self.raw_suffix = raw_suffix
        self.timetable_store = timetable_store
        self.import_required = bool(import_required)
        self.message: discord.Message | None = None

        options = [
            discord.SelectOption(
                label=str(c.get("label") or c["edu_code"])[:100],
                value=str(c["edu_code"])[:100],
                description=f"代碼：{c['edu_code']}"[:100],
            )
            for c in self.candidates.values()
        ]
        select = discord.ui.Select(placeholder="請點選你要套用的系級…", options=options)
        select.callback = self._on_pick
        self._select = select
        self.add_item(select)

    async def _on_pick(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此選單。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        chosen_code = self._select.values[0]
        entry = self.candidates.get(chosen_code)
        if not entry:
            await interaction.followup.send("⚠️ 找不到對應系級，請重新嘗試。", ephemeral=True)
            return
        self._select.disabled = True
        try:
            await interaction.edit_original_response(view=self)
        except Exception:
            logger.debug("停用系級確認選單失敗", exc_info=True)
        await _save_and_import_edu_entry(
            interaction,
            entry,
            semester=self.semester,
            raw_class=self.raw_class,
            raw_suffix=self.raw_suffix,
            timetable_store=self.timetable_store,
            import_required=self.import_required,
        )

    async def on_timeout(self) -> None:
        self._select.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時系級確認選單失敗", exc_info=True)


class AcademicOnboardingModal(discord.ui.Modal, title="設定個人學籍"):
    def __init__(self, *, semester: str, timetable_store=None, import_required: bool = True):
        super().__init__()
        self.semester = semester
        self.timetable_store = timetable_store
        self.import_required = bool(import_required)

        self.dept_input = discord.ui.TextInput(
            label="系級（支援口語或代碼，如：資工三、電機一、2B0EE3）",
            placeholder="例如：資工三、電機一、化工二、電機碩 或 2B0EE3",
            required=True,
            max_length=40,
        )
        self.class_input = discord.ui.TextInput(
            label="班別（選填：甲、乙，不分班請留空）",
            placeholder="例如：甲、乙（若無分班可留空）",
            required=False,
            max_length=10,
        )
        self.suffix_input = discord.ui.TextInput(
            label="學號後兩碼（選填：2 位數字，如 08）",
            placeholder="例如：08（用於自動過濾分流必修）",
            required=False,
            max_length=4,
        )
        self.semester_input = discord.ui.TextInput(
            label="學年度／學期（選填：4 碼，如 1151、1142）",
            placeholder=f"留空預設 {self.semester}（115學年第2學期=1152）",
            default=self.semester,
            required=False,
            max_length=10,
        )
        self.add_item(self.dept_input)
        self.add_item(self.class_input)
        self.add_item(self.suffix_input)
        self.add_item(self.semester_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        from course_api import build_edu_tree, load_edu_tree, resolve_edu_input
        from user_settings import validate_semester

        raw_dept = str(self.dept_input.value or "").strip()
        raw_class = str(self.class_input.value or "").strip()
        raw_suffix = str(self.suffix_input.value or "").strip()
        try:
            validated_semester = validate_semester(self.semester_input.value)
        except ValueError as exc:
            await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
            return
        target_semester = validated_semester or self.semester

        if not load_edu_tree(target_semester):
            try:
                await build_edu_tree(target_semester)
            except Exception:
                logger.warning("即時建立 EduCode 字典樹失敗，將改用離線保底表解析。", exc_info=True)

        resolved = resolve_edu_input(raw_dept, semester=target_semester, limit=25)
        if resolved["status"] == "not_found":
            await interaction.followup.send(
                f"⚠️ 無法辨識系級「{raw_dept}」，請確認系所與年級（例如 `電機三`、`資工四`、`電機碩`）。",
                ephemeral=True,
            )
            return

        if resolved["status"] == "ambiguous":
            candidates = resolved["candidates"]
            select_view = EduCodeSelectView(
                interaction.user.id,
                candidates,
                semester=target_semester,
                raw_class=raw_class,
                raw_suffix=raw_suffix,
                timetable_store=self.timetable_store,
                import_required=self.import_required,
            )
            select_view.message = await interaction.followup.send(
                f"🔍 找到 **{len(candidates)}** 個與「**{raw_dept}**」相符的系級，請從下方選單點選確認：",
                view=select_view,
                ephemeral=True,
                wait=True,
            )
            return

        await _save_and_import_edu_entry(
            interaction,
            resolved["match"],
            semester=target_semester,
            raw_class=raw_class,
            raw_suffix=raw_suffix,
            timetable_store=self.timetable_store,
            import_required=self.import_required,
        )


class OnboardingPromptView(discord.ui.View):
    """未設定學籍時附上的零斷點引導按鈕（開啟 Modal 設定並接續帶入必修）。"""

    def __init__(
        self,
        author_id: int,
        *,
        semester: str,
        timetable_store=None,
        timeout: float | None = 180.0,
    ):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.semester = semester
        self.timetable_store = timetable_store
        self.message: discord.Message | None = None

        btn = discord.ui.Button(
            label="⚙️ 立即設定學籍並帶入必修",
            style=discord.ButtonStyle.primary,
        )
        btn.callback = self._open_modal
        self.add_item(btn)

    async def _open_modal(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此按鈕。", ephemeral=True)
            return
        await interaction.response.send_modal(
            AcademicOnboardingModal(semester=self.semester, timetable_store=self.timetable_store)
        )

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時引導按鈕失敗", exc_info=True)


# ---------------------------------------------------------------------------
# 進群歡迎卡片 & 30 秒快速上手引導（/start 與 on_guild_join）
# ---------------------------------------------------------------------------

QUICK_TRY_PRESETS: list[tuple[str, str, str]] = [
    ("🏃 有空位的興趣體育", "有空位的興趣體育", "興趣體育（有空位）"),
    ("🌐 英語授課通識", "英語授課通識", "英語授課通識"),
    ("💻 搜「計概」別名", "計概", "計概（自動對應計算機概論）"),
]


def build_onboarding_embed() -> discord.Embed:
    """建構進群歡迎與 /start 共用的 30 秒快速上手 Embed（手機版精簡排版）。"""
    embed = discord.Embed(
        title="🎉 選課就是要一起！",
        description=(
            "我是**臺科大選課小幫手**：查課、排課、搶名額，個人資料依帳號獨立保存。\n"
            "🌐 GPA 與評價：[myNTUST](https://myntust.com/)"
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="1️⃣ 設定學籍＆帶入必修",
        value="點藍鈕輸入系級（如 `電機三`），自動帶入必修。",
        inline=False,
    )
    embed.add_field(
        name="2️⃣ 一鍵試玩智慧查課",
        value="點綠鈕試空位篩選、加課表、追蹤。",
        inline=False,
    )
    embed.add_field(
        name="3️⃣ 完整指令指南",
        value="點灰鈕或輸入 `/help` 看全部指令教學。",
        inline=False,
    )
    embed.set_footer(text="個人設定與試玩僅本人可見")
    return embed


class QuickTrySearchView(discord.ui.View):
    """3 顆免打字範例查課按鈕，點擊後直接執行 run_search 並回覆完整 CourseSearchView。"""

    def __init__(
        self,
        *,
        supabase=None,
        author_id: int,
        semester: str = COURSE_SEMESTER,
        timetable_store=None,
        on_syllabus_click: SyllabusCallback | None = None,
        timeout: float | None = 180.0,
    ):
        super().__init__(timeout=timeout)
        self.supabase = supabase
        self.author_id = author_id
        self.semester = semester
        self.timetable_store = timetable_store
        self.on_syllabus_click = on_syllabus_click
        self.message: discord.Message | None = None

        for label, query_text, display_title in QUICK_TRY_PRESETS:
            btn = discord.ui.Button(label=label, style=discord.ButtonStyle.primary, row=0)
            btn.callback = self._make_preset_callback(query_text, display_title)
            self.add_item(btn)

    def _make_preset_callback(self, query_text: str, display_title: str):
        async def _callback(interaction: discord.Interaction) -> None:
            if interaction.user.id != self.author_id:
                await interaction.response.send_message("只有原始使用者可操作此試玩面板。", ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True, thinking=True)

            from course_search import parse_query_rules, query_from_parsed, run_search
            from timetable_service import default_store
            from user_settings import get_user_settings

            user_id = str(interaction.user.id)
            user_cfg = get_user_settings(user_id) or {}
            store = self.timetable_store if self.timetable_store is not None else default_store
            personal_courses = store.get_courses(user_id, semester=self.semester)

            parsed = parse_query_rules(query_text)
            want_only_available = bool(parsed.get("only_available", False))
            q = query_from_parsed(
                parsed,
                only_available=False,
                exclude_external=bool(user_cfg.get("exclude_external", False)),
                user_grade=str(user_cfg.get("grade") or ""),
            )
            outcome = await run_search(q)
            if not outcome.courses:
                await interaction.followup.send(
                    f"❌ 目前查無「{display_title}」的範例課程（可能課程目錄尚未刷新完成，請稍後再試）。",
                    ephemeral=True,
                )
                return

            result_view = CourseSearchView(
                self.supabase,
                outcome.courses,
                interaction.user.id,
                display_title,
                page=0,
                page_size=3,
                only_available=want_only_available,
                on_syllabus_click=self.on_syllabus_click,
                student_id_suffix=str(user_cfg.get("student_id_suffix") or ""),
                personal_courses=personal_courses,
                timetable_store=store,
                show_onboarding_nudge=(not user_cfg and not personal_courses),
                semester=self.semester,
            )
            result_view.message = await interaction.followup.send(
                content=result_view.build_content(),
                view=result_view,
                ephemeral=True,
                wait=True,
            )

        return _callback

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時試玩按鈕失敗", exc_info=True)


class OnboardingView(discord.ui.View):
    """公開共享的進群歡迎／/start 導覽面板（不限制點擊者身分，長逾時 24 小時）。"""

    def __init__(
        self,
        *,
        supabase=None,
        semester: str = COURSE_SEMESTER,
        timetable_store=None,
        on_syllabus_click: SyllabusCallback | None = None,
        timeout: float | None = 86400.0,
    ):
        super().__init__(timeout=timeout)
        self.supabase = supabase
        self.semester = semester
        self.timetable_store = timetable_store
        self.on_syllabus_click = on_syllabus_click
        self.message: discord.Message | None = None

        setup_btn = discord.ui.Button(
            label="⚙️ 30 秒設定學籍＆帶入必修",
            style=discord.ButtonStyle.primary,
            row=0,
        )
        try_btn = discord.ui.Button(
            label="🔍 一鍵試玩智慧查課",
            style=discord.ButtonStyle.success,
            row=0,
        )
        help_btn = discord.ui.Button(
            label="📖 完整指令指南",
            style=discord.ButtonStyle.secondary,
            row=0,
        )
        myntust_btn = discord.ui.Button(
            label="🌐 myNTUST 查 GPA",
            style=discord.ButtonStyle.link,
            url="https://myntust.com/",
            row=0,
        )
        setup_btn.callback = self._on_setup
        try_btn.callback = self._on_try_search
        help_btn.callback = self._on_help

        self.add_item(setup_btn)
        self.add_item(try_btn)
        self.add_item(help_btn)
        self.add_item(myntust_btn)

    async def _on_setup(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            AcademicOnboardingModal(semester=self.semester, timetable_store=self.timetable_store)
        )

    async def _on_try_search(self, interaction: discord.Interaction) -> None:
        try_view = QuickTrySearchView(
            supabase=self.supabase,
            author_id=interaction.user.id,
            semester=self.semester,
            timetable_store=self.timetable_store,
            on_syllabus_click=self.on_syllabus_click,
        )
        await interaction.response.send_message(
            "🔍 **免打字體驗智慧查課！** 請點選下方任一範例立即查看即時卡片：",
            view=try_view,
            ephemeral=True,
        )
        try:
            try_view.message = await interaction.original_response()
        except Exception:
            logger.debug("取得試玩面板訊息失敗", exc_info=True)

    async def _on_report_issue(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(IssueReportModal(supabase=self.supabase))

    async def _on_help(self, interaction: discord.Interaction) -> None:
        help_view = HelpView(initial_page="home")
        await interaction.response.send_message(
            embed=build_help_embed("home"),
            view=help_view,
            ephemeral=True,
        )
        try:
            help_view.message = await interaction.original_response()
        except Exception:
            logger.debug("取得指南面板訊息失敗", exc_info=True)

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時歡迎面板失敗", exc_info=True)


# ---------------------------------------------------------------------------
# Dashboard 面板化元件（/課表、/追蹤、/設定、/音樂、/語音）
# ---------------------------------------------------------------------------


class ImportCourseCodesModal(discord.ui.Modal, title="匯入課號至個人課表"):
    """讓使用者於彈窗輸入一或多個課號並批次匯入個人課表。"""

    def __init__(self, *, semester: str = COURSE_SEMESTER, timetable_store=None):
        super().__init__()
        self.semester = semester
        self.timetable_store = timetable_store
        self.courses_input = discord.ui.TextInput(
            label="請輸入課號（多門可用逗號、空白或換行分隔）",
            placeholder="例如：CS1001301, GE3910301",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=300,
        )
        self.add_item(self.courses_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        import re
        from course_api import build_course_payload, fetch_course_data
        from course_search import catalog
        from timetable_service import default_store, find_course_conflicts

        await interaction.response.defer(ephemeral=True, thinking=True)
        raw = str(self.courses_input.value or "").strip()
        tokens = [normalize_course_no(t) for t in re.split(r"[,、;\s]+", raw) if t.strip()]
        if not tokens:
            await interaction.followup.send("⚠️ 請輸入至少一個有效課號。", ephemeral=True)
            return

        async def _lookup(no: str) -> dict | None:
            cached = catalog.get_course(no)
            if cached:
                return cached
            res = await fetch_course_data(build_course_payload(course_no=no))
            return res[0] if res else None

        resolved_list = await asyncio.gather(*[_lookup(no) for no in tokens], return_exceptions=True)
        found: list[dict] = []
        missing: list[str] = []
        for no, item in zip(tokens, resolved_list):
            if isinstance(item, dict):
                found.append(item)
            else:
                missing.append(no)

        if not found:
            await interaction.followup.send(
                f"❌ 查無任何有效課號：{'、'.join(missing)}",
                ephemeral=True,
            )
            return

        store = self.timetable_store if self.timetable_store is not None else default_store
        user_id = str(interaction.user.id)
        existing = store.get_courses(user_id, semester=self.semester)

        conflict_lines: list[str] = []
        for candidate in found:
            conflicts = find_course_conflicts(existing, candidate)
            if conflicts:
                names = "、".join(f"{c['course_name']}({c['course_no']})" for c in conflicts)
                conflict_lines.append(
                    f"⚠️ `{candidate.get('CourseNo')}` {candidate.get('CourseName', '')} 與 {names} 衝堂"
                )

        result = store.import_courses(user_id, found, source="manual", semester=self.semester)
        lines = [f"✅ 已匯入 **{len(result['added'])}** 門課至個人課表。"]
        if result["skipped"]:
            lines.append(f"ℹ️ 已存在略過：{'、'.join(c['course_no'] for c in result['skipped'])}")
        if missing:
            lines.append(f"❓ 查無課號：{'、'.join(missing)}")
        if conflict_lines:
            lines.append("\n".join(conflict_lines))
        lines.append("💡 重新執行 `/課表` 即可查看更新後的週課表圖片。")
        await interaction.followup.send("\n".join(lines)[:1900], ephemeral=True)


class RemoveCourseSelectView(discord.ui.View):
    """從個人課表勾選移除課程或清空課表的私密互動面板。"""

    def __init__(
        self,
        author_id: int,
        courses: list[dict],
        *,
        semester: str = COURSE_SEMESTER,
        timetable_store=None,
        timeout: float | None = 180.0,
    ):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.semester = semester
        self.timetable_store = timetable_store
        self.courses: list[dict] = list(courses)
        self.message: discord.Message | None = None
        self._build_items()

    def _build_items(self) -> None:
        self.clear_items()
        if self.courses:
            options = [
                discord.SelectOption(
                    label=_truncate_label(
                        f"{c.get('course_name') or c.get('CourseName') or c.get('course_no')} ({c.get('course_no')})",
                        100,
                    ),
                    value=normalize_course_no(str(c.get("course_no") or c.get("CourseNo") or ""))[:100],
                    description=_truncate_label(
                        f"{'[必修] ' if c.get('source') == 'required' else ''}{c.get('node') or '時間未定'}",
                        100,
                    ),
                )
                for c in self.courses[:25]
                if str(c.get("course_no") or c.get("CourseNo") or "").strip()
            ]
            if options:
                select = discord.ui.Select(
                    placeholder="🗑️ 勾選要從課表移除的課程（可複選）…",
                    options=options,
                    min_values=1,
                    max_values=len(options),
                    row=0,
                )
                select.callback = self._on_remove_selected
                self._select = select
                self.add_item(select)

        clear_all_btn = discord.ui.Button(
            label="🧹 清空全部課表",
            style=discord.ButtonStyle.danger,
            row=1,
        )
        clear_req_btn = discord.ui.Button(
            label="🧹 僅清空預帶必修",
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        clear_all_btn.callback = self._on_clear_all
        clear_req_btn.callback = self._on_clear_required
        self.add_item(clear_all_btn)
        self.add_item(clear_req_btn)

    async def _ensure_author(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此面板。", ephemeral=True)
            return False
        return True

    async def _on_remove_selected(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from timetable_service import default_store

        store = self.timetable_store if self.timetable_store is not None else default_store
        user_id = str(interaction.user.id)
        chosen = list(self._select.values)
        removed = [no for no in chosen if store.remove_course(user_id, no, semester=self.semester)]
        removed_set = set(removed)
        self.courses = [
            c for c in self.courses
            if normalize_course_no(str(c.get("course_no") or c.get("CourseNo") or "")) not in removed_set
        ]
        self._build_items()
        msg = (
            f"🗑️ 已移除 **{len(removed)}** 門課：{'、'.join(f'`{no}`' for no in removed)}\n"
            f"目前課表剩餘 **{len(self.courses)}** 門課（重新執行 `/課表` 更新圖片）。"
        )
        await interaction.response.edit_message(content=msg, view=self if self.courses else None)

    async def _on_clear_all(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from timetable_service import default_store

        store = self.timetable_store if self.timetable_store is not None else default_store
        cleared = store.clear_timetable(str(interaction.user.id), semester=self.semester)
        self.courses = []
        await interaction.response.edit_message(
            content=f"🧹 已清空你的個人課表（共移除 **{cleared}** 門課）。",
            view=None,
        )

    async def _on_clear_required(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from timetable_service import default_store

        store = self.timetable_store if self.timetable_store is not None else default_store
        cleared = store.clear_timetable(str(interaction.user.id), semester=self.semester, source="required")
        self.courses = [c for c in self.courses if c.get("source") != "required"]
        self._build_items()
        await interaction.response.edit_message(
            content=f"🧹 已清空預帶必修（共移除 **{cleared}** 門課，保留手動課程 {len(self.courses)} 門）。",
            view=self if self.courses else None,
        )

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時移除課程面板失敗", exc_info=True)


class AddCandidateModal(discord.ui.Modal, title="➕ 加入候選排課清單"):
    """輸入課號（逗號／換行分隔）加入候選清單，供排課產生器自動組出不衝堂課表。"""

    def __init__(
        self,
        *,
        semester: str = COURSE_SEMESTER,
        candidate_store=None,
        parent_view: ScheduleCombinatorView | None = None,
    ) -> None:
        super().__init__()
        self.semester = semester
        self.candidate_store = candidate_store
        self.parent_view = parent_view
        self.codes_input = discord.ui.TextInput(
            label="課號（可多筆，用逗號或換行分隔，上限 15 門）",
            placeholder="例如：CS1010301, GE1234301, PE111A001",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=400,
        )
        self.priority_input = discord.ui.TextInput(
            label="優先度（輸入「必排」或留空為「彈性」）",
            placeholder="留空預設彈性，填「必排」會優先鎖定",
            required=False,
            max_length=10,
        )
        self.add_item(self.codes_input)
        self.add_item(self.priority_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        from candidate_planner import default_candidate_store
        from course_api import build_course_payload, fetch_course_data
        from course_search import catalog

        store = self.candidate_store or default_candidate_store
        raw_tokens = re.split(r"[\s,，;；、]+", str(self.codes_input.value or "").strip())
        codes = list(dict.fromkeys(normalize_course_no(t) for t in raw_tokens if t.strip()))
        prio = "required" if "必" in str(self.priority_input.value or "") else "flexible"

        added_msgs: list[str] = []
        failed_codes: list[str] = []
        for cno in codes[:15]:
            found = None
            if self.semester == COURSE_SEMESTER and catalog.ready:
                for c in catalog.courses:
                    if normalize_course_no(str(c.get("CourseNo") or "")) == cno:
                        found = dict(c)
                        break
            if found is None:
                try:
                    rows = await fetch_course_data(build_course_payload(course_no=cno, semester=self.semester))
                    if rows:
                        found = dict(rows[0])
                except Exception:
                    found = None
            if found is None:
                failed_codes.append(cno)
                continue
            ok, msg = store.add_candidate(interaction.user.id, found, semester=self.semester, priority=prio)
            added_msgs.append(("✅ " if ok else "⚠️ ") + msg)

        if self.parent_view is not None:
            self.parent_view.reload()
            if self.parent_view.message is not None:
                try:
                    await self.parent_view.message.edit(embed=self.parent_view.build_embed(), view=self.parent_view)
                except Exception:
                    pass

        lines = added_msgs or []
        if failed_codes:
            lines.append("⚠️ 查無課號：" + "、".join(f"`{c}`" for c in failed_codes))
        await interaction.followup.send("\n".join(lines) or "未加入任何課程。", ephemeral=True)


class ScheduleCombinatorView(discord.ui.View):
    """候選清單 → Top-3 不衝堂排課產生器輪播面板（每排 <= 3 顆按鈕）。"""

    def __init__(
        self,
        author_id: int,
        *,
        semester: str = COURSE_SEMESTER,
        timetable_store=None,
        candidate_store=None,
        timeout: float | None = 300.0,
    ) -> None:
        super().__init__(timeout=timeout)
        from candidate_planner import SchedulePrefs, default_candidate_store

        self.author_id = author_id
        self.semester = str(semester or COURSE_SEMESTER)
        self.timetable_store = timetable_store
        self.candidate_store = candidate_store or default_candidate_store
        self.prefs = SchedulePrefs()
        self.combos: list[dict] = []
        self.index: int = 0
        self.message: discord.Message | None = None
        self.reload()

    def reload(self) -> None:
        from candidate_planner import generate_top_combinations
        from timetable_service import default_store

        tt_store = self.timetable_store if self.timetable_store is not None else default_store
        base_courses = tt_store.get_courses(str(self.author_id), semester=self.semester)
        candidates = self.candidate_store.list_candidates(self.author_id, semester=self.semester)
        self.combos = generate_top_combinations(
            candidates,
            base_courses=base_courses,
            prefs=self.prefs,
            top_k=3,
        )
        self.index = min(self.index, max(0, len(self.combos) - 1))
        self._build_items()

    def _build_items(self) -> None:
        self.clear_items()
        has_combos = bool(self.combos)
        prev_btn = discord.ui.Button(label="◀ 上一組", style=discord.ButtonStyle.secondary, disabled=(not has_combos or self.index <= 0), row=0)
        apply_btn = discord.ui.Button(label="✅ 套用這組", style=discord.ButtonStyle.success, disabled=(not has_combos), row=0)
        next_btn = discord.ui.Button(label="下一組 ▶", style=discord.ButtonStyle.secondary, disabled=(not has_combos or self.index >= len(self.combos) - 1), row=0)
        prev_btn.callback = self._on_prev
        apply_btn.callback = self._on_apply
        next_btn.callback = self._on_next

        early_btn = discord.ui.Button(label="🌅 避開早八", style=discord.ButtonStyle.primary if self.prefs.avoid_early else discord.ButtonStyle.secondary, row=1)
        compact_btn = discord.ui.Button(label="📦 課程集中", style=discord.ButtonStyle.primary if self.prefs.compact else discord.ButtonStyle.secondary, row=1)
        lunch_btn = discord.ui.Button(label="🍱 保留午休", style=discord.ButtonStyle.primary if self.prefs.keep_lunch else discord.ButtonStyle.secondary, row=1)
        early_btn.callback = self._make_pref_toggle("avoid_early")
        compact_btn.callback = self._make_pref_toggle("compact")
        lunch_btn.callback = self._make_pref_toggle("keep_lunch")

        fri_btn = discord.ui.Button(label="🎉 週五盡量空", style=discord.ButtonStyle.primary if self.prefs.free_friday else discord.ButtonStyle.secondary, row=2)
        add_btn = discord.ui.Button(label="➕ 加入候選", style=discord.ButtonStyle.primary, row=2)
        clear_btn = discord.ui.Button(label="🗑️ 清空候選", style=discord.ButtonStyle.danger, row=2)
        fri_btn.callback = self._make_pref_toggle("free_friday")
        add_btn.callback = self._on_add_candidate
        clear_btn.callback = self._on_clear_candidates

        for item in (prev_btn, apply_btn, next_btn, early_btn, compact_btn, lunch_btn, fri_btn, add_btn, clear_btn):
            self.add_item(item)

    def build_embed(self) -> discord.Embed:
        candidates = self.candidate_store.list_candidates(self.author_id, semester=self.semester)
        pref_text = "、".join(self.prefs.active_labels()) or "無（預設最大課數）"
        embed = discord.Embed(
            title=f"🧩 候選排課（{self.semester}）",
            description=f"候選 **{len(candidates)}/15** 門｜偏好：{pref_text}",
            color=discord.Color.blurple(),
        )
        if not candidates:
            embed.add_field(
                name="📭 尚無候選課程",
                value="點「➕ 加入候選」輸入課號，產出 Top-3 不衝堂組合。",
                inline=False,
            )
            return embed
        if not self.combos:
            embed.add_field(
                name="⚠️ 找不到不衝堂組合",
                value="候選課程都與目前課表衝堂或已在課表中，換幾門再試。",
                inline=False,
            )
            return embed

        combo = self.combos[self.index]
        m = combo["metrics"]
        lines = [
            f"• `{c['course_no']}` **{c['course_name']}**（{c['node'] or '時間未定'}）"
            + (" `[必排]`" if c.get("priority") == "required" else "")
            for c in combo["courses"]
        ]
        embed.add_field(
            name=f"組合 {self.index + 1}/{len(self.combos)}（評分 {combo['score']:g}）",
            value="\n".join(lines)[:1024],
            inline=False,
        )
        embed.add_field(
            name="指標",
            value=f"{m['days']} 天上課｜空堂 {m['gaps']} 節｜早八 {m['early_slots']} 節｜週五 {m['friday_slots']} 節",
            inline=False,
        )
        embed.set_footer(text="偏好開關即時重算")
        return embed

    async def _ensure_author(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此排課產生器。", ephemeral=True)
            return False
        return True

    def _make_pref_toggle(self, attr: str):
        async def _cb(interaction: discord.Interaction) -> None:
            if not await self._ensure_author(interaction):
                return
            setattr(self.prefs, attr, not getattr(self.prefs, attr))
            self.index = 0
            self.reload()
            await interaction.response.edit_message(embed=self.build_embed(), view=self)

        return _cb

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        self.index = max(0, self.index - 1)
        self._build_items()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def _on_next(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        self.index = min(max(0, len(self.combos) - 1), self.index + 1)
        self._build_items()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def _on_apply(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        if not self.combos:
            await interaction.response.send_message("⚠️ 目前沒有可套用的組合。", ephemeral=True)
            return
        from timetable_service import default_store

        tt_store = self.timetable_store if self.timetable_store is not None else default_store
        combo = self.combos[self.index]
        res = tt_store.import_courses(str(interaction.user.id), combo["courses"], source="manual", semester=self.semester)
        await interaction.response.send_message(
            f"✅ 已套用組合 {self.index + 1}！新增 **{len(res['added'])}** 門課程至你的 {self.semester} 個人課表。\n💡 輸入 `/課表` 立即查看最新課表圖片！",
            ephemeral=True,
        )

    async def _on_add_candidate(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        await interaction.response.send_modal(
            AddCandidateModal(semester=self.semester, candidate_store=self.candidate_store, parent_view=self)
        )

    async def _on_clear_candidates(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        cleared = self.candidate_store.clear_candidates(self.author_id, semester=self.semester)
        self.reload()
        await interaction.response.edit_message(
            content=f"🧹 已清空候選清單（共 {cleared} 門）。",
            embed=self.build_embed(),
            view=self,
        )


async def show_class_timetable(
    interaction: discord.Interaction,
    *,
    semester: str,
    timetable_store=None,
    ephemeral: bool = True,
) -> None:
    """顯示自己班的班級課表（必修＋選修，只看不寫入）。/課表 類型選項入口。"""
    from timetable_renderer import PIL_AVAILABLE, render_weekly_timetable
    from timetable_service import fetch_class_timetable
    from user_settings import get_user_settings

    user_id = str(interaction.user.id)
    cfg = get_user_settings(user_id) or {}
    if not str(cfg.get("edu_code") or "").strip():
        await interaction.response.send_modal(
            AcademicOnboardingModal(
                semester=semester,
                timetable_store=timetable_store,
                import_required=False,
            )
        )
        return

    await interaction.response.defer(ephemeral=ephemeral, thinking=True)
    res = await fetch_class_timetable(
        user_id,
        semester,
        edu_code=str(cfg.get("edu_code") or ""),
        open_class=str(cfg.get("open_class") or ""),
    )
    courses = res.get("courses") or []
    if not courses:
        await interaction.followup.send(
            f"📭 {semester} 學期查不到你班上的課程（`{res.get('edu_code')}`），"
            "可能學校還沒公布，或學籍設定有誤，可用 `/設定` 確認。",
            ephemeral=ephemeral,
        )
        return

    dept_label = str(res.get("dept_label") or "").strip()
    open_class = str(res.get("open_class") or "").strip()
    class_label = f"{dept_label} {open_class}班".strip() if open_class else dept_label
    title = f"{class_label} 班級課表" if class_label else "班級課表"
    lines = [
        f"🏫 **{title}**（`{res.get('edu_code')}`）",
        f"必修 **{res.get('total_required', 0)}** 門 · 選修 **{res.get('total_elective', 0)}** 門"
        "（只看不寫入，你的個人課表不會被動到）",
    ]
    notices = res.get("notices") or []
    if notices:
        lines.append("📢 系統提醒：" + "；".join(notices[:3]))

    if PIL_AVAILABLE:
        buf = await asyncio.to_thread(
            render_weekly_timetable,
            courses,
            title=title,
            subtitle=(
                f"{semester} 學期 · 必修 {res.get('total_required', 0)} 門"
                f" · 選修 {res.get('total_elective', 0)} 門"
            ),
            class_schedule=True,
        )
        await interaction.followup.send(
            content="\n".join(lines)[:1900],
            file=discord.File(buf, filename="class_timetable.png"),
            ephemeral=ephemeral,
        )
    else:
        names = "、".join(
            f"{'【必】' if c.get('is_required') else '【選】'}{c.get('CourseName') or ''}"
            for c in courses[:30]
        )
        lines.append(names)
        await interaction.followup.send("\n".join(lines)[:1900], ephemeral=ephemeral)



class TimetableDashboardView(discord.ui.View):
    """/課表 互動主面板（手機友善雙排配置，每排最多 3 顆按鈕）。"""

    def __init__(
        self,
        author_id: int,
        *,
        semester: str = COURSE_SEMESTER,
        timetable_store=None,
        hydrate_courses_fn=None,
        timeout: float | None = 300.0,
    ):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.semester = semester
        self.timetable_store = timetable_store
        self.hydrate_courses_fn = hydrate_courses_fn
        self.message: discord.Message | None = None

        import_req_btn = discord.ui.Button(
            label="📥 帶入必修",
            style=discord.ButtonStyle.primary,
            row=0,
        )
        import_code_btn = discord.ui.Button(
            label="➕ 匯入課號",
            style=discord.ButtonStyle.success,
            row=0,
        )
        remove_btn = discord.ui.Button(
            label="🗑️ 移除課程",
            style=discord.ButtonStyle.danger,
            row=0,
        )
        from config import is_voice_enabled

        import_req_btn.callback = self._on_import_required
        import_code_btn.callback = self._on_import_codes
        remove_btn.callback = self._on_remove_courses

        self.add_item(import_req_btn)
        self.add_item(import_code_btn)
        self.add_item(remove_btn)

        planner_btn = discord.ui.Button(
            label="🧩 候選排課",
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        planner_btn.callback = self._on_open_planner
        self.add_item(planner_btn)


        from timetable_renderer import has_background_image

        bg_btn = discord.ui.Button(
            label="🖼️ 移除背景圖" if has_background_image(author_id) else "🖼️ 背景圖",
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        bg_btn.callback = self._on_background_image
        self.add_item(bg_btn)

        if is_voice_enabled():
            speak_btn = discord.ui.Button(
                label="🔊 念今日課表",
                style=discord.ButtonStyle.secondary,
                row=2,
            )
            speak_btn.callback = self._on_speak_today
            self.add_item(speak_btn)

    async def _ensure_author(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此課表面板。", ephemeral=True)
            return False
        return True

    async def _on_background_image(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from timetable_renderer import has_background_image, remove_background_image

        user_id = str(interaction.user.id)
        if has_background_image(user_id):
            remove_background_image(user_id)
            await interaction.response.send_message(
                "🖼️ 已移除課表背景圖，之後開 `/課表` 會回到主題背景。",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "🖼️ 想換課表背景？打 `/課表` 時在「背景圖」參數附上圖片"
                "（PNG/JPG/WebP，8MB 內），之後每次開課表會自動套用。",
                ephemeral=True,
            )

    async def _on_open_planner(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        planner_view = ScheduleCombinatorView(
            interaction.user.id,
            semester=self.semester,
            timetable_store=self.timetable_store,
        )
        await interaction.response.send_message(
            embed=planner_view.build_embed(),
            view=planner_view,
            ephemeral=True,
        )
        try:
            planner_view.message = await interaction.original_response()
        except Exception:
            logger.debug("取得排課產生器訊息失敗", exc_info=True)

    async def _on_import_required(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from timetable_renderer import PIL_AVAILABLE, render_weekly_timetable
        from timetable_service import default_store, import_edu_required
        from user_settings import get_user_settings

        user_id = str(interaction.user.id)
        cfg = get_user_settings(user_id) or {}
        edu_code = str(cfg.get("edu_code") or "").strip()
        if not edu_code:
            await interaction.response.send_modal(
                AcademicOnboardingModal(
                    semester=self.semester,
                    timetable_store=self.timetable_store,
                    import_required=True,
                )
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        store = self.timetable_store if self.timetable_store is not None else default_store
        res = await import_edu_required(
            user_id,
            self.semester,
            edu_code,
            open_class=str(cfg.get("open_class") or ""),
            student_id_suffix=str(cfg.get("student_id_suffix") or ""),
            store=store,
        )
        added = res.get("added") or []
        skipped = res.get("skipped") or []
        filtered_out = res.get("filtered_out") or []
        needs_sid = res.get("needs_student_id") or []
        notices = res.get("notices") or []

        lines = [
            f"🎓 **官方必修帶入完成**（`{edu_code}`）",
            f"✅ 新增 **{len(added)}** 門必修課（已存在略過 {len(skipped)} 門）",
        ]
        if added:
            lines.append("• " + "、".join(f"`{c['course_no']}` {c['course_name']}" for c in added[:10]))
        if filtered_out:
            lines.append(f"🎫 已依學號後兩碼自動排除 {len(filtered_out)} 門不符分流組別的必修課")
        if needs_sid:
            lines.append(f"⚠️ 另有 {len(needs_sid)} 門分流必修未填學號後兩碼暫略過，可用 `/設定` 補填。")
        if notices:
            lines.append("📢 系統提醒：" + "；".join(notices[:3]))

        courses = store.get_courses(user_id, semester=self.semester)
        if self.hydrate_courses_fn is not None and courses:
            courses = await self.hydrate_courses_fn(courses)

        if courses and PIL_AVAILABLE:
            from timetable_renderer import load_background_image
            from user_settings import get_effective_timetable_theme

            buf = await asyncio.to_thread(
                render_weekly_timetable,
                courses,
                title=f"{interaction.user.display_name} 的個人課表",
                subtitle=f"共 {len(courses)} 門課",
                theme=get_effective_timetable_theme(cfg),
                background_image=load_background_image(user_id),
            )
            await interaction.followup.send(
                content="\n".join(lines)[:1900],
                file=discord.File(buf, filename="required_timetable.png"),
                ephemeral=True,
            )
        else:
            await interaction.followup.send("\n".join(lines)[:1900], ephemeral=True)

    async def _on_import_codes(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        await interaction.response.send_modal(
            ImportCourseCodesModal(semester=self.semester, timetable_store=self.timetable_store)
        )

    async def _on_remove_courses(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from timetable_service import default_store

        store = self.timetable_store if self.timetable_store is not None else default_store
        courses = store.get_courses(str(interaction.user.id), semester=self.semester)
        if not courses:
            await interaction.response.send_message("📭 你的個人課表目前是空的。", ephemeral=True)
            return
        if self.hydrate_courses_fn is not None:
            await interaction.response.defer(ephemeral=True)
            courses = await self.hydrate_courses_fn(courses)
            remove_view = RemoveCourseSelectView(
                self.author_id,
                courses,
                semester=self.semester,
                timetable_store=store,
            )
            remove_view.message = await interaction.followup.send(
                "🗑️ 請從下方下拉選單勾選要移除的課程，或直接清空課表：",
                view=remove_view,
                ephemeral=True,
                wait=True,
            )
        else:
            remove_view = RemoveCourseSelectView(
                self.author_id,
                courses,
                semester=self.semester,
                timetable_store=store,
            )
            await interaction.response.send_message(
                "🗑️ 請從下方下拉選單勾選要移除的課程，或直接清空課表：",
                view=remove_view,
                ephemeral=True,
            )
            try:
                remove_view.message = await interaction.original_response()
            except Exception:
                logger.debug("取得移除課程面板訊息失敗", exc_info=True)

    async def _on_speak_today(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from config import is_voice_enabled

        if not is_voice_enabled():
            await interaction.response.send_message(
                "🔇 目前部署環境未開放語音連線（`ENABLE_VOICE=false`），文字查課與課表功能不受影響。",
                ephemeral=True,
            )
            return
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ 語音功能僅能在伺服器頻道使用。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)

        from timetable_service import default_store
        from tts_engine import format_timetable_speech
        from voice_service import FfmpegNotFoundError, VoiceServiceError, voice_manager

        store = self.timetable_store if self.timetable_store is not None else default_store
        courses = store.get_courses(str(interaction.user.id), semester=self.semester)
        if self.hydrate_courses_fn is not None and courses:
            courses = await self.hydrate_courses_fn(courses)
        speech = format_timetable_speech(courses, weekday="")
        try:
            if not voice_manager.has_active_connection(interaction.guild.id):
                await voice_manager.join(interaction.user)
            await voice_manager.enqueue_tts(interaction.guild.id, speech)
            await interaction.followup.send(f"🔊 **已排入今日課表語音播報**\n{speech}", ephemeral=True)
        except (FfmpegNotFoundError, VoiceServiceError) as exc:
            await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
        except Exception as exc:
            logger.exception("語音念課表失敗")
            await interaction.followup.send(f"⚠️ 語音念課表失敗：{exc}", ephemeral=True)

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時課表面板失敗", exc_info=True)


class TrackingDashboardView(discord.ui.View):
    """/追蹤 互動主面板：下拉選單取消追蹤 + 分頁 + 立即私訊摘要（每排最多 3 顆按鈕）。"""

    def __init__(
        self,
        supabase,
        records: list[dict],
        author_id: int,
        *,
        format_page_fn: Callable[[list[dict], int, dict[str, int]], Awaitable[str]],
        page: int = 0,
        page_size: int = 5,
        tracker_counts: dict[str, int] | None = None,
        timeout: float | None = 180.0,
    ):
        super().__init__(timeout=timeout)
        self.supabase = supabase
        self.records: list[dict] = list(records)
        self.author_id = author_id
        self.format_page_fn = format_page_fn
        self.page_size = max(1, int(page_size))
        self.tracker_counts = tracker_counts or {}
        self.total_pages = max(1, ceil(len(self.records) / self.page_size))
        self.page = min(max(page, 0), self.total_pages - 1)
        self.message: discord.Message | None = None
        self._build_items()

    def _build_items(self) -> None:
        self.clear_items()
        self.total_pages = max(1, ceil(len(self.records) / self.page_size))
        self.page = min(max(self.page, 0), self.total_pages - 1)

        if self.records:
            options = [
                discord.SelectOption(
                    label=_truncate_label(
                        f"{item.get('course_name', '未知課程')} ({normalize_course_no(item.get('course_no', ''))})",
                        100,
                    ),
                    value=normalize_course_no(item.get("course_no", ""))[:100],
                    description="點擊立即取消追蹤此課程",
                )
                for item in self.records[:25]
                if str(item.get("course_no", "")).strip()
            ]
            if options:
                select = discord.ui.Select(
                    placeholder="🔕 選擇要取消追蹤的課程…",
                    options=options,
                    min_values=1,
                    max_values=1,
                    row=0,
                )
                select.callback = self._on_untrack_select
                self._select = select
                self.add_item(select)

        if self.total_pages > 1:
            prev_btn = discord.ui.Button(
                label="◀ 上一頁",
                style=discord.ButtonStyle.secondary,
                disabled=self.page <= 0,
                row=1,
            )
            next_btn = discord.ui.Button(
                label="▶ 下一頁",
                style=discord.ButtonStyle.secondary,
                disabled=self.page >= self.total_pages - 1,
                row=1,
            )
            prev_btn.callback = self._on_prev
            next_btn.callback = self._on_next
            self.add_item(prev_btn)
            self.add_item(next_btn)

        summary_btn = discord.ui.Button(
            label="📋 立即摘要",
            style=discord.ButtonStyle.primary,
            row=1,
        )
        summary_btn.callback = self._on_daily_summary
        self.add_item(summary_btn)

    async def _ensure_author(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此追蹤面板。", ephemeral=True)
            return False
        return True

    async def _on_untrack_select(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        await interaction.response.defer()
        course_no = normalize_course_no(self._select.values[0])
        user_id = str(interaction.user.id)
        deleted_db = delete_tracking_record(self.supabase, user_id, course_no) if self.supabase is not None else False
        deleted_local = monitor.unregister_tracking_subscription(user_id, course_no)
        if not (deleted_db or deleted_local):
            await interaction.followup.send(f"❓ 移除 `{course_no}` 失敗或清單中已不存在。", ephemeral=True)
            return
        _clear_monitor_cache(user_id, course_no)
        self.records = [r for r in self.records if normalize_course_no(r.get("course_no", "")) != course_no]
        self._build_items()
        content = await self.format_page_fn(self.records, self.page, self.tracker_counts)
        await interaction.edit_original_response(content=content, view=self if self.records else None)
        await interaction.followup.send(f"🔕 已取消追蹤 **{course_no}**。", ephemeral=True)

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        await self._change_page(interaction, self.page - 1)

    async def _on_next(self, interaction: discord.Interaction) -> None:
        await self._change_page(interaction, self.page + 1)

    async def _change_page(self, interaction: discord.Interaction, page: int) -> None:
        if not await self._ensure_author(interaction):
            return
        await interaction.response.defer()
        self.page = min(max(page, 0), self.total_pages - 1)
        self._build_items()
        content = await self.format_page_fn(self.records, self.page, self.tracker_counts)
        await interaction.edit_original_response(content=content, view=self)

    async def _on_daily_summary(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not self.records:
            await interaction.followup.send("📭 你的追蹤清單目前是空的喔！", ephemeral=True)
            return
        content = await self.format_page_fn(self.records, 0, self.tracker_counts)
        try:
            await interaction.user.send("🌅 **今日追蹤課程摘要**\n" + content)
            await interaction.followup.send("✅ 已將今日追蹤摘要私訊給你。", ephemeral=True)
        except Exception:
            await interaction.followup.send(
                "⚠️ 無法傳送私訊給你（請確認已開啟伺服器私訊權限）。",
                ephemeral=True,
            )

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時追蹤面板失敗", exc_info=True)


def build_user_settings_embed(
    settings: dict | None,
    title: str = "⚙️ 個人設定",
) -> discord.Embed:
    """建構 /設定 互動面板的精簡 Embed。"""
    embed = discord.Embed(title=title, color=discord.Color.blurple())
    cfg = settings or {}
    edu_code = cfg.get("edu_code") or "（未設定）"
    dept_label = cfg.get("dept_label") or edu_code
    open_class = cfg.get("open_class") or "不分班"
    suffix = cfg.get("student_id_suffix") or "（未設定）"
    grade = cfg.get("grade") or "（未指定）"
    saved_semester = str(cfg.get("semester") or "").strip()
    semester_text = f"`{saved_semester}`" if saved_semester else f"`{COURSE_SEMESTER}`（預設）"
    theme_key = str(cfg.get("timetable_theme") or "dark").strip().lower()
    theme_text = {
        "dark": "🌙 深色",
        "light": "☀️ 奶油白",
        "mono": "⬛ 極簡黑白",
        "morandi": "🌿 莫蘭迪",
        "sakura": "🌸 櫻花粉",
    }.get(theme_key, "🌙 深色")
    push_time = str(cfg.get("daily_push_time") or "").strip()
    if cfg.get("dm_blocked"):
        push_text = "🚫 私訊被封鎖"
    elif push_time:
        push_text = f"⏰ 每日 {push_time}（週末／無課靜音）"
    else:
        push_text = "🔕 關閉"
    exclude_ext = "排除外校課" if cfg.get("exclude_external") else "包含外校課"

    embed.add_field(name="🎓 系級", value=f"{dept_label}（`{edu_code}`）" if edu_code != "（未設定）" else "（未設定）", inline=False)
    embed.add_field(name="年級／班別", value=f"{grade}｜{open_class}", inline=True)
    embed.add_field(name="學號後兩碼", value=f"`{suffix}`" if suffix != "（未設定）" else suffix, inline=True)
    embed.add_field(name="學期", value=semester_text, inline=True)
    embed.add_field(name="課表主題", value=theme_text, inline=True)
    embed.add_field(name="查課範圍", value=exclude_ext, inline=True)
    embed.add_field(name="早安推播", value=push_text, inline=True)
    try:
        from moodle_store import default_moodle_store
        from user_settings import (
            DEADLINE_REMINDER_THRESHOLD_LABELS,
            get_deadline_reminder_prefs,
        )

        uid = str(cfg.get("user_id") or "").strip()
        m_binding = default_moodle_store.get_binding(uid) if uid else None
        moodle_text = "✅ 已綁定" if m_binding is not None else "⚪ 未綁定（點下方按鈕綁定）"
        embed.add_field(name="Moodle", value=moodle_text, inline=True)
        prefs = get_deadline_reminder_prefs(cfg)
        if not prefs["enabled"] or (m_binding is not None and not m_binding.reminders_enabled):
            deadline_text = "🔕 關閉"
        elif prefs["thresholds"]:
            points = "、".join(
                DEADLINE_REMINDER_THRESHOLD_LABELS[h] for h in prefs["thresholds"]
            )
            deadline_text = f"🔔 {points}"
        else:
            deadline_text = "🔔 開（不提前）"
        embed.add_field(name="⏰ 死線提醒", value=deadline_text, inline=True)
    except Exception:
        pass
    footer = f"最後更新 {cfg['updated_at']}｜僅你本人可見" if cfg.get("updated_at") else "僅你本人可見"
    embed.set_footer(text=footer)
    return embed


class SettingsDashboardView(discord.ui.View):
    """/設定 互動主面板（設定學籍、切換課表主題、切換外校過濾、清除設定）。"""

    def __init__(
        self,
        author_id: int,
        *,
        semester: str = COURSE_SEMESTER,
        timetable_store=None,
        timeout: float | None = 300.0,
    ):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.semester = semester
        self.timetable_store = timetable_store
        self.message: discord.Message | None = None

        academic_btn = discord.ui.Button(
            label="🎓 設定學籍",
            style=discord.ButtonStyle.primary,
            row=0,
        )
        theme_btn = discord.ui.Button(
            label="🎨 切換課表主題",
            style=discord.ButtonStyle.secondary,
            row=0,
        )
        toggle_ext_btn = discord.ui.Button(
            label="🌐 切換外校過濾",
            style=discord.ButtonStyle.secondary,
            row=0,
        )
        push_btn = discord.ui.Button(
            label="⏰ 早安課表推播",
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        moodle_btn = discord.ui.Button(
            label="🔗 綁定 Moodle",
            style=discord.ButtonStyle.primary,
            row=1,
        )
        clear_btn = discord.ui.Button(
            label="🗑️ 清除設定",
            style=discord.ButtonStyle.danger,
            row=1,
        )
        deadline_btn = discord.ui.Button(
            label="⏰ 死線提醒",
            style=discord.ButtonStyle.secondary,
            row=2,
        )

        academic_btn.callback = self._on_set_academic
        theme_btn.callback = self._on_toggle_theme
        toggle_ext_btn.callback = self._on_toggle_external
        push_btn.callback = self._on_cycle_daily_push
        moodle_btn.callback = self._on_moodle_settings
        clear_btn.callback = self._on_clear_settings
        deadline_btn.callback = self._on_deadline_reminders

        self.add_item(academic_btn)
        self.add_item(theme_btn)
        self.add_item(toggle_ext_btn)
        self.add_item(push_btn)
        self.add_item(moodle_btn)
        self.add_item(clear_btn)
        self.add_item(deadline_btn)

    async def _ensure_author(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此設定面板。", ephemeral=True)
            return False
        return True

    async def _on_set_academic(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from user_settings import get_effective_semester, get_user_settings

        current = get_user_settings(str(interaction.user.id))
        effective_semester = get_effective_semester(current, self.semester)
        await interaction.response.send_modal(
            AcademicOnboardingModal(
                semester=effective_semester,
                timetable_store=self.timetable_store,
                import_required=False,
            )
        )

    async def _on_toggle_theme(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from user_settings import (
            TIMETABLE_THEMES,
            get_effective_timetable_theme,
            get_user_settings,
            upsert_user_settings,
        )

        user_id = str(interaction.user.id)
        current = get_user_settings(user_id) or {}
        cur_theme = get_effective_timetable_theme(current)
        try:
            next_idx = (TIMETABLE_THEMES.index(cur_theme) + 1) % len(TIMETABLE_THEMES)
        except ValueError:
            next_idx = 0
        new_theme = TIMETABLE_THEMES[next_idx]
        saved = upsert_user_settings(user_id, timetable_theme=new_theme)
        await interaction.response.edit_message(
            embed=build_user_settings_embed(saved, title="✅ 課表主題已切換"),
            view=self,
        )

    async def _on_toggle_external(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from user_settings import get_user_settings, upsert_user_settings

        user_id = str(interaction.user.id)
        current = get_user_settings(user_id) or {}
        new_val = not bool(current.get("exclude_external", False))
        saved = upsert_user_settings(user_id, exclude_external=new_val)
        await interaction.response.edit_message(
            embed=build_user_settings_embed(saved, title="✅ 查課偏好已更新"),
            view=self,
        )

    async def _on_cycle_daily_push(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from user_settings import VALID_DAILY_PUSH_TIMES, get_user_settings, upsert_user_settings

        user_id = str(interaction.user.id)
        current = get_user_settings(user_id) or {}
        cur_time = str(current.get("daily_push_time") or "")
        try:
            next_idx = (VALID_DAILY_PUSH_TIMES.index(cur_time) + 1) % len(VALID_DAILY_PUSH_TIMES)
        except ValueError:
            next_idx = 1
        next_time = VALID_DAILY_PUSH_TIMES[next_idx]
        saved = upsert_user_settings(user_id, daily_push_time=next_time, dm_blocked=False)
        title = f"✅ 早安課表推播已設為每日 {next_time}" if next_time else "🔕 已關閉早安課表推播"
        await interaction.response.edit_message(
            embed=build_user_settings_embed(saved, title=title),
            view=self,
        )

    async def _on_moodle_settings(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from moodle_store import default_moodle_store
        from moodle_views import MoodleSettingsView, build_moodle_settings_embed

        binding = default_moodle_store.get_binding(str(interaction.user.id))
        view = MoodleSettingsView(
            interaction.user.id,
            store=default_moodle_store,
            timetable_store=self.timetable_store,
            semester=self.semester,
        )
        await interaction.response.send_message(
            embed=build_moodle_settings_embed(binding),
            view=view,
            ephemeral=True,
        )

    async def _on_deadline_reminders(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from user_settings import get_deadline_reminder_prefs, get_user_settings

        prefs = get_deadline_reminder_prefs(get_user_settings(str(interaction.user.id)))
        view = DeadlineReminderSettingsView(
            interaction.user.id,
            semester=self.semester,
            timetable_store=self.timetable_store,
        )
        view.message = self.message
        await interaction.response.edit_message(
            embed=build_deadline_reminder_embed(prefs, user_id=str(interaction.user.id)),
            view=view,
        )

    async def _on_clear_settings(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from timetable_service import default_store
        from user_settings import delete_user_settings

        user_id = str(interaction.user.id)
        delete_user_settings(user_id)
        store = self.timetable_store if self.timetable_store is not None else default_store
        store.set_student_id_suffix(user_id, "")
        await interaction.response.edit_message(
            embed=build_user_settings_embed(None, title="🗑️ 已清除個人設定"),
            view=self,
        )

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時設定面板失敗", exc_info=True)


def build_deadline_reminder_embed(prefs: dict | None, *, user_id: str = "") -> discord.Embed:
    """死線提醒子面板 Embed：一眼看懂目前設定，操作都在下方選單／按鈕。"""
    from user_settings import (
        DEADLINE_QUIET_LABELS,
        DEADLINE_REMINDER_THRESHOLD_LABELS,
        get_deadline_reminder_prefs,
    )

    p = get_deadline_reminder_prefs({"deadline_reminder_prefs": prefs})
    bound = True
    binding_off = False
    try:
        from moodle_store import default_moodle_store

        binding = default_moodle_store.get_binding(user_id) if user_id else None
        bound = binding is not None
        binding_off = bool(binding is not None and not binding.reminders_enabled)
    except Exception:
        pass

    embed = discord.Embed(title="⏰ 死線提醒", color=discord.Color.blurple())
    if not bound:
        embed.description = "尚未綁定 Moodle：可先設定，綁定後自動生效。"
    elif binding_off or not p["enabled"]:
        embed.description = "🔕 目前關閉，不會私訊提醒。點下方按鈕開啟。"
    points = "、".join(DEADLINE_REMINDER_THRESHOLD_LABELS[h] for h in p["thresholds"])
    embed.add_field(name="提前提醒", value=points or "不提前提醒", inline=True)
    embed.add_field(name="安靜時段", value=DEADLINE_QUIET_LABELS[p["quiet"]], inline=True)
    embed.add_field(
        name="逾期彙整",
        value="開（每週一早上一次）" if p["overdue_digest"] else "關",
        inline=True,
    )
    embed.set_footer(text="安靜時段內不發，結束後合併補發一則｜僅你本人可見")
    return embed


class DeadlineReminderSettingsView(discord.ui.View):
    """/設定 →「⏰ 死線提醒」子面板：時間點複選、安靜時段、逾期彙整、總開關。"""

    def __init__(
        self,
        author_id: int,
        *,
        semester: str = COURSE_SEMESTER,
        timetable_store=None,
        timeout: float | None = 300.0,
    ):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.semester = semester
        self.timetable_store = timetable_store
        self.message: discord.Message | None = None
        self._rebuild_items()

    def _current_prefs(self) -> dict:
        from user_settings import get_deadline_reminder_prefs, get_user_settings

        return get_deadline_reminder_prefs(get_user_settings(str(self.author_id)))

    def _rebuild_items(self) -> None:
        from user_settings import (
            DEADLINE_QUIET_LABELS,
            DEADLINE_QUIET_PRESETS,
            DEADLINE_REMINDER_THRESHOLD_HOURS,
            DEADLINE_REMINDER_THRESHOLD_LABELS,
        )

        self.clear_items()
        prefs = self._current_prefs()
        binding_off = False
        try:
            from moodle_store import default_moodle_store

            binding = default_moodle_store.get_binding(str(self.author_id))
            binding_off = bool(binding is not None and not binding.reminders_enabled)
        except Exception:
            pass
        enabled = bool(prefs["enabled"]) and not binding_off

        threshold_select = discord.ui.Select(
            placeholder="提前提醒時間點（可複選）",
            min_values=0,
            max_values=len(DEADLINE_REMINDER_THRESHOLD_HOURS),
            options=[
                discord.SelectOption(
                    label=DEADLINE_REMINDER_THRESHOLD_LABELS[h],
                    value=str(h),
                    default=h in prefs["thresholds"],
                )
                for h in DEADLINE_REMINDER_THRESHOLD_HOURS
            ],
            row=0,
        )
        threshold_select.callback = self._on_thresholds
        self.add_item(threshold_select)

        quiet_select = discord.ui.Select(
            placeholder="安靜時段（不發提醒）",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=("安靜時段：" + DEADLINE_QUIET_LABELS[key]),
                    value=key,
                    default=prefs["quiet"] == key,
                )
                for key in DEADLINE_QUIET_PRESETS
            ],
            row=1,
        )
        quiet_select.callback = self._on_quiet
        self.add_item(quiet_select)

        toggle_btn = discord.ui.Button(
            label="🔔 提醒：開" if enabled else "🔕 提醒：關",
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
            row=2,
        )
        toggle_btn.callback = self._on_toggle_enabled
        self.add_item(toggle_btn)

        digest_btn = discord.ui.Button(
            label="📋 逾期彙整：開" if prefs["overdue_digest"] else "📋 逾期彙整：關",
            style=discord.ButtonStyle.success if prefs["overdue_digest"] else discord.ButtonStyle.secondary,
            row=2,
        )
        digest_btn.callback = self._on_toggle_digest
        self.add_item(digest_btn)

        back_btn = discord.ui.Button(label="↩️ 返回設定", style=discord.ButtonStyle.secondary, row=2)
        back_btn.callback = self._on_back
        self.add_item(back_btn)

    async def _ensure_author(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此設定面板。", ephemeral=True)
            return False
        return True

    async def _save_and_refresh(self, interaction: discord.Interaction, changes: dict) -> None:
        from user_settings import get_deadline_reminder_prefs, upsert_user_settings

        saved = upsert_user_settings(
            str(interaction.user.id), deadline_reminder_prefs=changes
        )
        self._rebuild_items()
        await interaction.response.edit_message(
            embed=build_deadline_reminder_embed(
                get_deadline_reminder_prefs(saved), user_id=str(interaction.user.id)
            ),
            view=self,
        )

    async def _on_thresholds(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        values = interaction.data.get("values") or []
        await self._save_and_refresh(
            interaction, {"thresholds": [int(v) for v in values]}
        )

    async def _on_quiet(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        values = interaction.data.get("values") or []
        if values:
            await self._save_and_refresh(interaction, {"quiet": str(values[0])})

    async def _on_toggle_enabled(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from moodle_store import default_moodle_store

        prefs = self._current_prefs()
        binding = default_moodle_store.get_binding(str(interaction.user.id))
        currently_on = bool(prefs["enabled"]) and not (
            binding is not None and not binding.reminders_enabled
        )
        new_value = not currently_on
        if binding is not None:
            # 與 /moodle 面板的提醒開關保持一致，兩邊看到同一個狀態
            default_moodle_store.set_reminders_enabled(str(interaction.user.id), new_value)
        await self._save_and_refresh(interaction, {"enabled": new_value})

    async def _on_toggle_digest(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        prefs = self._current_prefs()
        await self._save_and_refresh(
            interaction, {"overdue_digest": not bool(prefs["overdue_digest"])}
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from user_settings import get_user_settings

        view = SettingsDashboardView(
            interaction.user.id,
            semester=self.semester,
            timetable_store=self.timetable_store,
        )
        view.message = self.message
        await interaction.response.edit_message(
            embed=build_user_settings_embed(get_user_settings(str(interaction.user.id))),
            view=view,
        )

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時死線提醒面板失敗", exc_info=True)


def build_music_search_embed(query: str, tracks: list) -> discord.Embed:
    """建構 /音樂 搜尋前 5 筆結果的挑歌 Embed。"""
    lines = [
        f"`{idx}.` **{t.title[:70]}**（⏱️ {t.formatted_duration()}）"
        for idx, t in enumerate(tracks[:5], start=1)
    ]
    embed = discord.Embed(
        title=f"🔎 {query[:50]}",
        description="\n".join(lines),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="下拉選歌（60 秒內有效）")
    return embed


class MusicSearchPickerView(discord.ui.View):
    """/音樂 關鍵字搜尋後的 5 首歌曲下拉選單。"""

    def __init__(
        self,
        guild_id: int,
        requester_id: int,
        tracks: list,
        *,
        voice_manager_obj=None,
        timeout: float | None = 60.0,
    ):
        super().__init__(timeout=timeout)
        self.guild_id = guild_id
        self.requester_id = requester_id
        self.tracks = list(tracks[:5])
        self._vm = voice_manager_obj
        self.message: discord.Message | None = None

        options = [
            discord.SelectOption(
                label=f"{idx}. {t.title[:85]}",
                value=str(idx - 1),
                description=f"時長：{t.formatted_duration()}",
            )
            for idx, t in enumerate(self.tracks, start=1)
        ]
        select = discord.ui.Select(
            placeholder="請選擇要播放的歌曲...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )
        select.callback = self._on_select
        self.add_item(select)

        cancel_btn = discord.ui.Button(label="❌ 取消", style=discord.ButtonStyle.secondary, row=1)
        cancel_btn.callback = self._on_cancel
        self.add_item(cancel_btn)

    def _get_vm(self):
        if self._vm is not None:
            return self._vm
        from voice_service import voice_manager
        return voice_manager

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message("⚠️ 僅點歌本人可選擇這份搜尋清單喔！", ephemeral=True)
            return

        selected_idx = int(interaction.data["values"][0])
        track = self.tracks[selected_idx]
        vm = self._get_vm()

        await interaction.response.defer()
        try:
            if not vm.has_active_connection(self.guild_id):
                await vm.join(interaction.user)
            pos = await vm.enqueue_music(self.guild_id, track)
            status_banner = (
                f"✅ 開始播放 **{track.title}**"
                if pos == 0
                else f"✅ 已加入待播清單（第 {pos} 首）：**{track.title}**"
            )
        except Exception as exc:
            await interaction.followup.send(f"⚠️ 音樂播放失敗：{exc}", ephemeral=True)
            return

        snap = vm.get_queue_snapshot(self.guild_id)
        embed = build_music_dashboard_embed(snap, status_banner=status_banner)
        dashboard = MusicDashboardView(self.guild_id, voice_manager_obj=vm)
        self.stop()
        await interaction.edit_original_response(embed=embed, view=dashboard)
        dashboard.message = interaction.message

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message("⚠️ 僅點歌本人可取消這份搜尋清單。", ephemeral=True)
            return
        self.stop()
        await interaction.response.edit_message(content="已取消選歌。", embed=None, view=None)


def build_music_dashboard_embed(
    snapshot: dict,
    *,
    status_banner: str = "",
) -> discord.Embed:
    """建構 /音樂 播放器狀態面板 Embed（手機版精簡排版）。"""
    current = snapshot.get("current_track")
    upcoming = snapshot.get("music_queue") or []
    is_paused = bool(snapshot.get("is_paused"))
    vol_pct = int(round(float(snapshot.get("volume", 1.0)) * 100))

    if current is not None:
        state_title = "⏸️ 已暫停" if is_paused else "🎵 播放中"
        color = discord.Color.gold() if is_paused else discord.Color.green()
        desc = f"**{current.title}**\n⏱️ {current.formatted_duration()}｜🔊 {vol_pct}%"
        if getattr(current, "requester_id", None):
            desc += f"｜點播：<@{current.requester_id}>"
    else:
        state_title = "🎵 音樂待機"
        color = discord.Color.blurple()
        desc = f"沒有播放中的曲目（🔊 {vol_pct}%）。\n用 `/音樂` 點歌。"

    if status_banner:
        desc = f"{status_banner}\n\n{desc}"

    embed = discord.Embed(title=state_title, description=desc, color=color)
    if upcoming:
        preview = "\n".join(
            f"`{i}.` {t.title[:34]}（{t.formatted_duration()}）"
            for i, t in enumerate(upcoming[:3], start=1)
        )
        if len(upcoming) > 3:
            preview += f"\n…另有 {len(upcoming) - 3} 首"
        embed.add_field(name=f"待播（{len(upcoming)} 首）", value=preview, inline=False)
    embed.set_footer(text="名額釋出時自動暫停並插播提醒")
    return embed


class MusicDashboardView(discord.ui.View):
    """/音樂 互動控制面板（row=0：暫停/繼續、跳過、停止；row=1：待播清單、離開語音）。"""

    def __init__(self, guild_id: int, *, voice_manager_obj=None, timeout: float | None = 300.0):
        super().__init__(timeout=timeout)
        self.guild_id = guild_id
        self._vm = voice_manager_obj
        self.message: discord.Message | None = None

        play_pause_btn = discord.ui.Button(label="⏯️ 暫停／繼續", style=discord.ButtonStyle.primary, row=0)
        skip_btn = discord.ui.Button(label="⏭️ 跳過", style=discord.ButtonStyle.secondary, row=0)
        stop_btn = discord.ui.Button(label="⏹️ 停止", style=discord.ButtonStyle.danger, row=0)
        vol_down_btn = discord.ui.Button(label="🔉 音量 -", style=discord.ButtonStyle.secondary, row=1)
        vol_up_btn = discord.ui.Button(label="🔊 音量 +", style=discord.ButtonStyle.secondary, row=1)
        queue_btn = discord.ui.Button(label="📜 待播清單", style=discord.ButtonStyle.secondary, row=2)
        leave_btn = discord.ui.Button(label="👋 離開語音", style=discord.ButtonStyle.danger, row=2)

        play_pause_btn.callback = self._on_toggle_pause
        skip_btn.callback = self._on_skip
        stop_btn.callback = self._on_stop
        vol_down_btn.callback = self._on_volume_down
        vol_up_btn.callback = self._on_volume_up
        queue_btn.callback = self._on_queue
        leave_btn.callback = self._on_leave

        self.add_item(play_pause_btn)
        self.add_item(skip_btn)
        self.add_item(stop_btn)
        self.add_item(vol_down_btn)
        self.add_item(vol_up_btn)
        self.add_item(queue_btn)
        self.add_item(leave_btn)

    def _get_vm(self):
        if self._vm is not None:
            return self._vm
        from voice_service import voice_manager
        return voice_manager

    async def _on_toggle_pause(self, interaction: discord.Interaction) -> None:
        vm = self._get_vm()
        snap = vm.get_queue_snapshot(self.guild_id)
        if snap.get("is_paused"):
            ok = vm.resume(self.guild_id)
            banner = "▶️ 已恢復播放" if ok else "ℹ️ 目前沒有暫停中的音樂"
        else:
            ok = vm.pause(self.guild_id)
            banner = "⏸️ 已暫停播放" if ok else "ℹ️ 目前沒有播放中的音樂"
        new_snap = vm.get_queue_snapshot(self.guild_id)
        await interaction.response.edit_message(
            embed=build_music_dashboard_embed(new_snap, status_banner=banner),
            view=self,
        )

    async def _on_volume_down(self, interaction: discord.Interaction) -> None:
        vm = self._get_vm()
        new_vol = vm.adjust_volume(self.guild_id, -0.2)
        new_snap = vm.get_queue_snapshot(self.guild_id)
        await interaction.response.edit_message(
            embed=build_music_dashboard_embed(
                new_snap,
                status_banner=f"🔉 已調低音量至 **{int(round(new_vol * 100))}%**",
            ),
            view=self,
        )

    async def _on_volume_up(self, interaction: discord.Interaction) -> None:
        vm = self._get_vm()
        new_vol = vm.adjust_volume(self.guild_id, 0.2)
        new_snap = vm.get_queue_snapshot(self.guild_id)
        await interaction.response.edit_message(
            embed=build_music_dashboard_embed(
                new_snap,
                status_banner=f"🔊 已調高音量至 **{int(round(new_vol * 100))}%**",
            ),
            view=self,
        )

    async def _on_skip(self, interaction: discord.Interaction) -> None:
        vm = self._get_vm()
        ok = vm.skip(self.guild_id)
        banner = "⏭️ 已跳過目前曲目" if ok else "ℹ️ 目前沒有可跳過的曲目"
        new_snap = vm.get_queue_snapshot(self.guild_id)
        await interaction.response.edit_message(
            embed=build_music_dashboard_embed(new_snap, status_banner=banner),
            view=self,
        )

    async def _on_stop(self, interaction: discord.Interaction) -> None:
        vm = self._get_vm()
        ok = vm.stop(self.guild_id)
        banner = "⏹️ 已停止播放並清空待播清單" if ok else "ℹ️ 目前沒有使用中的播放佇列"
        new_snap = vm.get_queue_snapshot(self.guild_id)
        await interaction.response.edit_message(
            embed=build_music_dashboard_embed(new_snap, status_banner=banner),
            view=self,
        )

    async def _on_queue(self, interaction: discord.Interaction) -> None:
        vm = self._get_vm()
        snap = vm.get_queue_snapshot(self.guild_id)
        current = snap.get("current_track")
        upcoming = snap.get("music_queue") or []
        if not current and not upcoming:
            await interaction.response.send_message("📭 目前播放清單是空的。", ephemeral=True)
            return
        embed = discord.Embed(title="🎵 待播清單", color=discord.Color.blurple())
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
                name=f"待播（{len(upcoming)} 首）",
                value="\n".join(lines)[:1024],
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def _on_leave(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ 僅能在伺服器頻道使用。", ephemeral=True)
            return
        vm = self._get_vm()
        await vm.leave(interaction.guild)
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        embed = discord.Embed(
            title="👋 已離開語音頻道",
            description="已斷開連線並清空佇列。",
            color=discord.Color.light_grey(),
        )
        await interaction.response.edit_message(embed=embed, view=self)

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時音樂面板失敗", exc_info=True)


class VoiceStatusView(discord.ui.View):
    """/語音 連線狀態面板（附帶一鍵離開語音按鈕）。"""

    def __init__(self, *, voice_manager_obj=None, timeout: float | None = 300.0):
        super().__init__(timeout=timeout)
        self._vm = voice_manager_obj
        self.message: discord.Message | None = None

        leave_btn = discord.ui.Button(
            label="👋 離開語音",
            style=discord.ButtonStyle.danger,
            row=0,
        )
        leave_btn.callback = self._on_leave
        self.add_item(leave_btn)

    def _get_vm(self):
        if self._vm is not None:
            return self._vm
        from voice_service import voice_manager
        return voice_manager

    async def _on_leave(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ 僅能在伺服器頻道使用。", ephemeral=True)
            return
        vm = self._get_vm()
        left = await vm.leave(interaction.guild)
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        msg = "👋 已離開語音頻道並清空播放佇列。" if left else "ℹ️ 機器人目前未連線到任何語音頻道。"
        await interaction.response.edit_message(content=msg, view=self)

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時語音面板失敗", exc_info=True)
