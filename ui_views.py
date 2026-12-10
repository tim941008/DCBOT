"""互動式 Discord UI 元件（課程搜尋分頁、空位篩選、即時追蹤切換）。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from math import ceil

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


class CourseTimetableToggleButton(discord.ui.Button["CourseSearchView"]):
    """單一課程的加入／移出個人課表切換按鈕。"""

    def __init__(
        self,
        course: dict,
        course_no: str,
        *,
        in_timetable: bool,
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
        super().__init__(label=label, style=style, row=row)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        await view._handle_timetable_toggle(interaction, self.course, self.course_no)


class CourseSyllabusButton(discord.ui.Button["CourseSearchView"]):
    """單一課程的大綱與配分查詢按鈕（由外部提供 async callback）。"""

    def __init__(self, course: dict, course_no: str, *, row: int = 2):
        self.course = course
        self.course_no = course_no
        super().__init__(
            label=_truncate_label(f"📖 大綱與配分 {course_no}"),
            style=discord.ButtonStyle.secondary,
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
        self.timetable_course_nos: set[str] = {
            normalize_course_no(str(c.get("course_no") or c.get("CourseNo") or ""))
            for c in self.personal_courses
            if str(c.get("course_no") or c.get("CourseNo") or "").strip()
        }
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
                        row=1,
                    )
                )
                self.add_item(
                    CourseTrackToggleButton(
                        course,
                        course_no,
                        is_tracked=(course_no in self.tracked_course_nos),
                        row=1,
                    )
                )
                if self.on_syllabus_click is not None:
                    self.add_item(CourseSyllabusButton(course, course_no, row=1))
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
                    row=2,
                )
            )

        if self.on_syllabus_click is not None:
            for course in page_courses:
                course_no = normalize_course_no(str(course.get("CourseNo") or ""))
                if not course_no:
                    continue
                self.add_item(CourseSyllabusButton(course, course_no, row=3))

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
        lines.append("💡 使用 `/課表 查看` 產生視覺化週課表圖片。")
        await interaction.followup.send("\n".join(lines), ephemeral=True)


# ---------------------------------------------------------------------------
# 公開共享 /help 互動教學面板（5 分頁 Embed + 下拉選單）
# ---------------------------------------------------------------------------

HELP_PAGE_META: list[tuple[str, str, str, str]] = [
    ("home", "🏠", "總覽首頁", "群組共享歡迎頁與快速上手總覽"),
    ("search", "🔍", "智慧查課與大綱解析", "自然語言、體育／外語分類、通識領域與大綱重點"),
    ("monitor", "🔔", "即時名額追蹤通知", "一鍵追蹤名額、自動盯盤與熱度指標"),
    ("timetable", "📅", "個人課表與跨校衝堂", "匯入課號、台大／師大節次換算與週課表圖"),
    ("chat_file", "📎", "/聊 AI 讀檔與截圖分析", "PDF／DOCX／文字／截圖問答與一鍵匯入課表"),
]


def _build_help_home_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🏠 臺科大選課小幫手｜群組共享使用指南",
        description=(
            "歡迎大家一起查課、揪團搶課！🎉\n"
            "這個選課機器人專為同學群組打造，支援**自然語言查課、即時名額盯盤、跨校衝堂檢查、視覺化課表與 AI 讀檔分析**。\n\n"
            "👇 **點擊下方下拉選單**即可切換各功能教學（頻道內所有同學皆可自由翻閱），"
            "每個人的追蹤清單、個人課表與 `/聊` 對話記憶都會依 Discord 帳號獨立保存，互不干擾！"
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="✨ 五大核心功能速覽",
        value=(
            "🔍 **`/查課` & `/大綱`** — 自然語言找課、即時空位篩選、自動萃取評分比例\n"
            "🔔 **`/追蹤`（清單／加入／移除／摘要）** — 24 小時背景盯盤，一有空位立刻通知\n"
            "📅 **`/課表`（查看／帶入必修／匯入／移除／清空／排課／衝堂）** — 跨校衝堂檢測與週課表圖\n"
            "📎 **`/聊`** — 上傳 PDF／DOCX／文字檔或課表截圖問 AI，還能一鍵匯入課表\n"
            "⚙️ **`/設定` & `/系統`** — 個人學籍／偏好雲端同步與系統狀態檢查"
        ),
        inline=False,
    )
    embed.add_field(
        name="🚀 新手 3 步快速開始",
        value=(
            "1️⃣ 輸入 `/查課`（支援課名／教師自動補全）找想修的課\n"
            "2️⃣ 直接點結果下方的 **🔔 追蹤**、**➕ 加入課表** 或 **📖 大綱與配分** 按鈕\n"
            "3️⃣ 用 `/課表 帶入必修` 或 `/課表 查看` 畫出你的專屬週課表"
        ),
        inline=False,
    )
    embed.set_footer(text="頁面 1/5｜任何成員皆可使用下方選單切換教學分頁")
    return embed


def _build_help_search_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🔍 智慧查課與大綱解析",
        description=(
            "結合本地全學期課程目錄快取與學校即時 API，支援**自動補全、模糊比對、縮寫別名與條件篩選**。"
        ),
        color=discord.Color.blue(),
    )
    embed.add_field(
        name="💬 自然語言查課範例（`/查課`）",
        value=(
            "• `/查課 query:週四下午不衝堂的人文通識`（自動對應通識向度 C、D）\n"
            "• `/查課 query:有空位的自然科學`（自動篩選通識向度 F）\n"
            "• `/查課 query:大一體育` / `興趣體育`（精準對應 `PE111` / `PE112`、`PE113`）\n"
            "• `/查課 query:大一英文` / `外語課`（自動對應 `CC` 英文 / `FE`、`FL`）\n"
            "• 支援常見簡稱：`計概`、`普物`、`資結`、`工數`、`os`、`ai`、`ml`"
        ),
        inline=False,
    )
    embed.add_field(
        name="🎛️ 互動按鈕操作",
        value=(
            "• **上一頁／下一頁**：瀏覽多頁結果並顯示目前頁碼\n"
            "• **⚪ 只看有空位**：即時過濾出尚有名額的班別，無須重新查詢\n"
            "• **📖 大綱 `<課號>`** 或 **`/大綱`**：規則式＋Gemini 萃取評分比例、期中／期末考與分組報告重點（含 `.cache/` 快取）"
        ),
        inline=False,
    )
    embed.set_footer(text="頁面 2/5｜輸入 /查課 或 /大綱 時可直接點選自動補全建議")
    return embed


def _build_help_monitor_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🔔 即時名額追蹤通知",
        description=(
            "搶課不用一直手動重整！註冊追蹤後，背景監控任務會定期向學校即時 API 確認剩餘名額。"
        ),
        color=discord.Color.gold(),
    )
    embed.add_field(
        name="📌 如何開始與取消追蹤",
        value=(
            "• **查課卡片一鍵追蹤**：在 `/查課` 結果直接點 **🔔 追蹤 `<課號>`**，再點一次即可 **🔕 取消追蹤**（含連點防呆）\n"
            "• **指令操作**：`/追蹤 加入`、`/追蹤 移除`、`/追蹤 清單`"
        ),
        inline=False,
    )
    embed.add_field(
        name="⚙️ 背景盯盤與持久化機制",
        value=(
            "• 每 **2 分鐘**自動輪詢追蹤清單並呼叫即時 API 比對本校剩餘名額\n"
            "• 偵測到釋出名額或名額變動時，立即私訊（DM）附上「前往選課系統」連結\n"
            "• 訂閱資料同步保存於 Supabase 與本地持久化檔案，機器人重啟後自動恢復監控\n"
            "• 支援 `/追蹤 清單` 進階面板：自訂通知門檻（剩餘 ≥ N）、通知後自動移除、備註與每日 08:00 `/追蹤 摘要`"
        ),
        inline=False,
    )
    embed.set_footer(text="頁面 3/5｜查課卡片會顯示 🔥 N 人追蹤 作為熱門競爭度參考")
    return embed


def _build_help_timetable_embed() -> discord.Embed:
    embed = discord.Embed(
        title="📅 個人課表與跨校衝堂",
        description=(
            "支援臺科大本校、**台大（`3T`）**與**師大（`3N`）**跨校精準分鐘區間衝堂檢查，並能直接繪製週課表圖片。"
        ),
        color=discord.Color.green(),
    )
    embed.add_field(
        name="🗂️ 個人課表管理（`/課表` 群組）",
        value=(
            "• `/課表 帶入必修` — 依 `/設定 學籍` 一鍵帶入官方必修並過濾學號分流\n"
            "• `/課表 匯入 courses:CS3001301, 3N2231701` — 批次匯入多門課並提示跨校衝堂\n"
            "• `/課表 查看` — 生成視覺化週課表 PNG（可切換「個人課表／追蹤清單」）\n"
            "• `/課表 移除` / `/課表 清空` — 隨時移除單科、僅清空預帶必修或重設課表"
        ),
        inline=False,
    )
    embed.add_field(
        name="⏱️ 跨校衝堂換算與智慧排課",
        value=(
            "• 自動依課號前綴辨識學校，將節次轉為**實際分鐘區間**（精準抓出臺科大夜間 B 節與師大夜間 A 節重疊）\n"
            "• `/查課 exclude_conflicts:True` 會同時避開追蹤清單與個人課表的衝堂時段\n"
            "• `/課表 排課` 自動窮舉多門課的所有不衝堂組合；`/課表 衝堂` 一鍵檢查衝堂"
        ),
        inline=False,
    )
    embed.set_footer(text="頁面 4/5｜衝堂格會在課表圖片中以醒目紅框標示")
    return embed


def _build_help_chat_file_embed() -> discord.Embed:
    embed = discord.Embed(
        title="📎 /聊 AI 讀檔與截圖分析",
        description=(
            "使用 `/聊` 不只能自由發問與詢問個人追蹤課程，還能直接上傳課綱檔案或課表截圖讓 Gemini 幫你讀！（回覆皆為私密訊息，保護個人隱私）"
        ),
        color=discord.Color.purple(),
    )
    embed.add_field(
        name="📂 支援的上傳格式與上限",
        value=(
            "• **PDF**（15 MB 內）：直接以多模態讀取課綱、簡章或講義\n"
            "• **DOCX**（15 MB 內）：保留段落與表格結構（` | ` 分隔配分表／時間表）\n"
            "• **純文字與程式碼**（15 MB 內）：`.txt`、`.md`、`.csv`、`.json`、`.py`、`.c`、`.cpp` 等（支援 UTF-8／Big5）\n"
            "• **圖片截圖**（8 MB 內）：PNG／JPG／WebP／GIF（課表截圖、選課畫面皆可）"
        ),
        inline=False,
    )
    embed.add_field(
        name="🔗 延續追問與一鍵匯入課表",
        value=(
            "• **同頻道檔案脈絡延續**：上傳檔案後會保留最近一次萃取摘要（上限 8,000 字），下一輪不需重新附檔就能繼續追問\n"
            "• **📥 一鍵匯入我的課表**：若檔案或截圖辨識出 **2 門以上**目錄內的有效課號，回覆下方會自動出現一鍵匯入按鈕！\n"
            "• 使用 `/聊 清除記憶:True` 可一併清除近期聊天記憶與檔案脈絡"
        ),
        inline=False,
    )
    embed.set_footer(text="頁面 5/5｜/聊 的回覆與檔案上下文皆僅限本人可見")
    return embed


HELP_EMBED_BUILDERS: dict[str, Callable[[], discord.Embed]] = {
    "home": _build_help_home_embed,
    "search": _build_help_search_embed,
    "monitor": _build_help_monitor_embed,
    "timetable": _build_help_timetable_embed,
    "chat_file": _build_help_chat_file_embed,
}


def build_help_embed(page: str = "home") -> discord.Embed:
    """依分頁鍵值建構 /help 對應的 Discord Embed。"""
    builder = HELP_EMBED_BUILDERS.get(page, _build_help_home_embed)
    return builder()


class HelpView(discord.ui.View):
    """公開共享的 /help 互動下拉選單（不限制互動者身分，任何成員皆可切換分頁）。"""

    def __init__(self, *, initial_page: str = "home", timeout: float | None = 300.0):
        super().__init__(timeout=timeout)
        self.current_page: str = initial_page if initial_page in HELP_EMBED_BUILDERS else "home"
        self.message: discord.Message | None = None
        self._select = self._create_select()
        self.add_item(self._select)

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
        )
        select.callback = self._on_select
        return select

    async def _on_select(self, interaction: discord.Interaction) -> None:
        selected = self._select.values[0] if self._select.values else "home"
        if selected not in HELP_EMBED_BUILDERS:
            selected = "home"
        self.current_page = selected
        self._select.options = self._build_options()
        await interaction.response.edit_message(
            embed=build_help_embed(self.current_page),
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
) -> None:
    from timetable_service import default_store, import_edu_required
    from user_settings import upsert_user_settings

    edu_code = str(entry["edu_code"])
    dept_label = str(entry.get("label") or edu_code)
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
        )
    except ValueError as exc:
        await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
        return

    store = timetable_store if timetable_store is not None else default_store
    if saved.get("student_id_suffix"):
        store.set_student_id_suffix(user_id, saved["student_id_suffix"])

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
            f"⚠️ 另有 {len(res['needs_student_id'])} 門分流必修因未填學號後兩碼暫略過，可用 `/設定 學籍` 補填。"
        )
    if res.get("notices"):
        lines.append("📢 系統提醒：" + "；".join(res["notices"][:3]))
    lines.append("💡 立即使用 `/課表 查看` 檢視視覺化週課表圖片！")

    user_courses = store.get_courses(user_id, semester=semester)
    from timetable_renderer import PIL_AVAILABLE, render_weekly_timetable

    if user_courses and PIL_AVAILABLE:
        buf = await asyncio.to_thread(
            render_weekly_timetable,
            user_courses,
            title=f"{interaction.user.display_name} 的個人課表（預帶必修預覽）",
            subtitle=f"共 {len(user_courses)} 門課",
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
        timeout: float | None = 180.0,
    ):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.candidates = {str(c["edu_code"]): c for c in candidates[:25] if c.get("edu_code")}
        self.semester = semester
        self.raw_class = raw_class
        self.raw_suffix = raw_suffix
        self.timetable_store = timetable_store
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
        )

    async def on_timeout(self) -> None:
        self._select.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.debug("更新逾時系級確認選單失敗", exc_info=True)


class AcademicOnboardingModal(discord.ui.Modal, title="設定個人學籍並帶入必修"):
    def __init__(self, *, semester: str, timetable_store=None):
        super().__init__()
        self.semester = semester
        self.timetable_store = timetable_store

        self.dept_input = discord.ui.TextInput(
            label="系級（支援口語或代碼，如：資工三、電機一、2BBCS1）",
            placeholder="例如：資工三、電機一、化工二、資工碩 或 2BBCS1",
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
        self.add_item(self.dept_input)
        self.add_item(self.class_input)
        self.add_item(self.suffix_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        from course_api import resolve_edu_code_candidates

        raw_dept = str(self.dept_input.value or "").strip()
        raw_class = str(self.class_input.value or "").strip()
        raw_suffix = str(self.suffix_input.value or "").strip()

        candidates = resolve_edu_code_candidates(raw_dept, semester=self.semester, limit=10)
        if not candidates:
            await interaction.followup.send(
                f"⚠️ 無法辨識系級「{raw_dept}」，請確認系所與年級（例如 `資工三`、`電機一` 或使用 `/設定 學籍` 下拉選單）。",
                ephemeral=True,
            )
            return

        if len(candidates) > 1:
            select_view = EduCodeSelectView(
                interaction.user.id,
                candidates,
                semester=self.semester,
                raw_class=raw_class,
                raw_suffix=raw_suffix,
                timetable_store=self.timetable_store,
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
            candidates[0],
            semester=self.semester,
            raw_class=raw_class,
            raw_suffix=raw_suffix,
            timetable_store=self.timetable_store,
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
    """建構進群歡迎與 /start 共用的 30 秒快速上手 Embed。"""
    embed = discord.Embed(
        title="🎉 選課就是要一起！臺科大選課小幫手報到",
        description=(
            "大家好！我是大家的**臺科大選課小幫手**，陪整個群組一起查課、比課表、搶名額。\n"
            "每個人的**學籍、個人課表、名額追蹤與 `/聊` 記憶**皆依帳號獨立雲端保存，互不干擾！\n\n"
            "👇 **免打字，30 秒零門檻上手：**"
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="1️⃣ 30 秒設定學籍＆帶入必修",
        value="點下方藍色按鈕，輸入如「`資工三`」「`電機一`」與學號後兩碼，系統直接從官方課表帶入你的必修並畫出週課表！",
        inline=False,
    )
    embed.add_field(
        name="2️⃣ 一鍵試玩智慧查課",
        value="點綠色按鈕免打字體驗「有空位興趣體育」、「英語授課通識」、「計概縮寫別名」等智慧查課與一鍵加課表／追蹤。",
        inline=False,
    )
    embed.add_field(
        name="3️⃣ 隨時查看完整指令指南",
        value="點灰色按鈕或輸入 `/help`、`/start`，即可開啟公開共享的功能選單與詳細範例。",
        inline=False,
    )
    embed.set_footer(text="頻道內所有同學皆可直接點擊下方按鈕｜個人設定與試玩結果僅本人可見")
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
                page_size=5,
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
        setup_btn.callback = self._on_setup
        try_btn.callback = self._on_try_search
        help_btn.callback = self._on_help

        self.add_item(setup_btn)
        self.add_item(try_btn)
        self.add_item(help_btn)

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
