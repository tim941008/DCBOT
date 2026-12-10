"""互動式 Discord UI 元件（課程搜尋分頁、空位篩選、即時追蹤切換）。"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from math import ceil

import discord

import monitor
from course_api import normalize_course_no
from course_search import seat_info
from database import (
    delete_tracking_record,
    get_tracking_record,
    insert_tracking_record,
)
from formatters import format_search_results

logger = logging.getLogger(__name__)

SyllabusCallback = Callable[[discord.Interaction, dict], Awaitable[None]]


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
        super().__init__(label=label, style=style, row=row)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        await view._handle_track_toggle(interaction, self.course, self.course_no)


class CourseSyllabusButton(discord.ui.Button["CourseSearchView"]):
    """單一課程的大綱查詢按鈕（由外部提供 async callback）。"""

    def __init__(self, course: dict, course_no: str, *, row: int = 1):
        self.course = course
        self.course_no = course_no
        super().__init__(
            label=_truncate_label(f"📖 大綱 {course_no}"),
            style=discord.ButtonStyle.primary,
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
        self._pending_tracks: set[str] = set()
        self.message: discord.Message | None = None
        self._timed_out: bool = False

        self.filtered_courses: list[dict] = []
        self._apply_filters()
        self.page = min(max(int(page), 0), self.total_pages - 1)
        self._build_items()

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

        for course in page_courses:
            course_no = normalize_course_no(str(course.get("CourseNo") or ""))
            if not course_no:
                continue
            is_tracked = course_no in self.tracked_course_nos
            self.add_item(
                CourseTrackToggleButton(
                    course,
                    course_no,
                    is_tracked=is_tracked,
                    row=0,
                )
            )

        control_row = 1
        if self.on_syllabus_click is not None:
            for course in page_courses:
                course_no = normalize_course_no(str(course.get("CourseNo") or ""))
                if not course_no:
                    continue
                self.add_item(CourseSyllabusButton(course, course_no, row=1))
            control_row = 2

        prev_button = discord.ui.Button(
            label="上一頁",
            style=discord.ButtonStyle.secondary,
            disabled=self.page <= 0,
            row=control_row,
        )
        page_indicator = discord.ui.Button(
            label=f"第 {self.page + 1} / {self.total_pages} 頁",
            style=discord.ButtonStyle.secondary,
            disabled=True,
            row=control_row,
        )
        next_button = discord.ui.Button(
            label="下一頁",
            style=discord.ButtonStyle.secondary,
            disabled=self.page >= self.total_pages - 1,
            row=control_row,
        )
        available_button = discord.ui.Button(
            label="🟢 只看有空位：開" if self.only_available else "⚪ 只看有空位：關",
            style=(
                discord.ButtonStyle.success
                if self.only_available
                else discord.ButtonStyle.secondary
            ),
            row=control_row,
        )

        prev_button.callback = self._prev_page_callback
        next_button.callback = self._next_page_callback
        available_button.callback = self._toggle_available_callback

        self.add_item(prev_button)
        self.add_item(page_indicator)
        self.add_item(next_button)
        self.add_item(available_button)

    def build_content(self) -> str:
        """產生目前分頁與篩選狀態的顯示文字。"""
        if not self.filtered_courses:
            if self.only_available and self.all_courses:
                return (
                    f"🔍 關鍵字 **{self.keyword}** 目前已開啟「只看有空位」篩選，"
                    f"尚無有空位的課程（原搜尋結果共 {len(self.all_courses)} 筆）。\n"
                    "可點擊下方「🟢 只看有空位：開」按鈕切回全部結果。"
                )
            return format_search_results(
                [],
                self.keyword,
                page=0,
                limit=self.page_size,
                tracker_counts=self.tracker_counts,
            )

        body = format_search_results(
            self.filtered_courses,
            self.keyword,
            page=self.page,
            limit=self.page_size,
            tracker_counts=self.tracker_counts,
        )
        if self.only_available:
            header = (
                f"🟢 **篩選條件：只看有空位**（符合 {len(self.filtered_courses)} / "
                f"共 {len(self.all_courses)} 筆）\n"
            )
            return header + body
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

        result = target_store.import_courses(user_id, self.courses)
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
        lines.append("💡 使用 `/個人課表 action:查看` 產生視覺化週課表圖片。")
        await interaction.followup.send("\n".join(lines), ephemeral=True)
