import asyncio
import logging
from datetime import datetime, timezone
from math import ceil

import discord
from discord.ext import commands
from discord import app_commands 

from chat_context import build_chat_prompt, format_chat_sources
from config import COURSE_QUERY_URL, COURSE_SELECTION_URL, COURSE_SEMESTER
from course_api import build_course_payload,  fetch_course_data, normalize_course_no, get_course_api_session, close_course_api_session
from gemini_client import generate_text, parse_course_query
from database import (
    delete_user_chat_history,
    delete_tracking_record,
    get_tracking_record,
    get_tracking_records,
    get_tracking_stats,
    get_user_chat_courses,
    get_user_chat_history,
    get_user_tracking_records,
    insert_tracking_record,
    check_supabase_connection,
    save_chat_turn,
    update_tracking_fields,
)
from formatters import create_course_embed, format_course_status, format_search_results

from filter_utils import get_target_periods, is_course_match

logger = logging.getLogger(__name__)

PAGE_SIZE = 5
CHAT_HISTORY_TURNS = 5
CHAT_COURSE_LIMIT = 20
CHAT_MESSAGE_LIMIT = 1900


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


def _truthy(value) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on", "開", "啟用", "是"}


def _course_remaining(course: dict) -> tuple[int, int, int]:
    current = _safe_int(course.get("AllStudent", 0))
    maximum = _safe_int(course.get("Restrict2", 0))
    return current, maximum, max(0, maximum - current)


def _course_time(course: dict) -> str:
    return str(course.get("Node") or course.get("CourseTimes") or course.get("Time") or "未定")


def _record_note(record: dict) -> str:
    note = str(record.get("note") or "").strip()
    return f" | 備註：{note}" if note else ""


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
            live_data = {
                "course_no": live_course.get("CourseNo"),
                "course_name": live_course.get("CourseName"),
                "teacher": live_course.get("CourseTeacher"),
                "time": _course_time(live_course),
                "enrolled": live_course.get("AllStudent"),
                "capacity": live_course.get("Restrict2"),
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


async def _send_chat_reply(interaction: discord.Interaction, message: str) -> None:
    remaining = message
    while remaining:
        chunk = remaining[:CHAT_MESSAGE_LIMIT]
        if len(remaining) > CHAT_MESSAGE_LIMIT:
            split_at = chunk.rfind("\n")
            if split_at > 0:
                chunk = chunk[:split_at]
        await interaction.followup.send(
            chunk,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        remaining = remaining[len(chunk):].lstrip("\n")


async def _fetch_first_course(course_no: str) -> dict | None:
    courses = await fetch_course_data(build_course_payload(course_no=course_no))
    return courses[0] if courses else None


async def _format_tracking_page(records: list[dict], page: int) -> str:
    total_pages = max(1, ceil(len(records) / PAGE_SIZE))
    page = min(max(page, 0), total_pages - 1)
    start = page * PAGE_SIZE
    page_records = records[start:start + PAGE_SIZE]

    tasks = [
        fetch_course_data(build_course_payload(course_no=normalize_course_no(item.get("course_no", ""))))
        for item in page_records
    ]
    course_results = await asyncio.gather(*tasks, return_exceptions=True)

    lines = [f"📋 **你的追蹤清單** 第 {page + 1}/{total_pages} 頁\n"]
    for item, courses in zip(page_records, course_results):
        course_no = normalize_course_no(item.get("course_no", ""))
        course_name = item.get("course_name", "未知課程")
        auto_remove = " | 通知後自動移除" if _truthy(item.get("auto_remove", False)) else ""
        wishlist = " | 收藏" if _truthy(item.get("is_wishlist", False)) else ""
        notify_disabled = " | 不通知" if str(item.get("notify_enabled", "true")).lower() in {"false", "0"} else ""

        if isinstance(courses, Exception) or not courses:
            lines.append(f"🔹 **{course_name}** ({course_no}) | 查詢失敗{auto_remove}{wishlist}{notify_disabled}{_record_note(item)}\n")
            continue

        course = courses[0]
        current, maximum, _ = _course_remaining(course)
        status = format_course_status(current, maximum)
        lines.append(
            f"🔹 **{course_name}** ({course_no}) | 👥 {current}/{maximum} ➡️ {status}{auto_remove}{wishlist}{notify_disabled}{_record_note(item)}\n"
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
        course_name = self.course.get("CourseName", "未知課程")
        success = insert_tracking_record(self.supabase, str(interaction.user.id), self.course_no, course_name, 1)
        if success:
            await interaction.response.send_message(f"📌 已將 **{course_name} ({self.course_no})** 加入你的追蹤清單。", ephemeral=True)
        else:
            await interaction.response.send_message("⚠️ 加入失敗或已存在於追蹤清單。", ephemeral=True)

    @discord.ui.button(label="刪追蹤", style=discord.ButtonStyle.red)
    async def remove_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        deleted = delete_tracking_record(self.supabase, str(interaction.user.id), self.course_no)
        if deleted:
            await interaction.response.send_message(f"🗑️ 已將課號 **{self.course_no}** 從你的追蹤清單移除。", ephemeral=True)
        else:
            await interaction.response.send_message("❓ 移除失敗或清單中不存在該課程。", ephemeral=True)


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

        course_name = self.course.get("CourseName", "未知課程")
        success = insert_tracking_record(self.supabase, str(interaction.user.id), self.course_no, course_name)
        if success:
            await interaction.response.send_message(f"📌 已將 **{course_name} ({self.course_no})** 加入你的追蹤清單。", ephemeral=True)
        else:
            await interaction.response.send_message("⚠️ 加入失敗或已存在於追蹤清單。", ephemeral=True)


class SearchTrackingView(discord.ui.View):
    def __init__(self, supabase, courses: list[dict], author_id: int, keyword: str, page: int = 0):
        super().__init__(timeout=180.0)
        self.supabase = supabase
        self.courses = courses
        self.author_id = author_id
        self.keyword = keyword
        self.page = page
        self.total_pages = max(1, ceil(len(courses) / PAGE_SIZE))
        self.page = min(max(self.page, 0), self.total_pages - 1)
        self._build_items()

    def _build_items(self) -> None:
        self.clear_items()
        start = self.page * PAGE_SIZE
        for course in self.courses[start:start + PAGE_SIZE]:
            course_no = normalize_course_no(course.get("CourseNo", ""))
            button = AddTrackingButton(self.supabase, course, course_no, self.author_id)
            self.add_item(button)

        prev_button = discord.ui.Button(label="上一頁", style=discord.ButtonStyle.gray, disabled=self.page <= 0, row=1)
        next_button = discord.ui.Button(label="下一頁", style=discord.ButtonStyle.gray, disabled=self.page >= self.total_pages - 1, row=1)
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
        content = format_search_results(self.courses, self.keyword, self.page, PAGE_SIZE)
        await interaction.response.edit_message(content=content, view=self)


class TrackingListView(discord.ui.View):
    def __init__(self, supabase, records: list[dict], author_id: int, page: int = 0):
        super().__init__(timeout=180.0)
        self.supabase = supabase
        self.records = records
        self.author_id = author_id
        self.page = page
        self.total_pages = max(1, ceil(len(records) / PAGE_SIZE))
        self._build_items()

    def _build_items(self) -> None:
        self.clear_items()
        start = self.page * PAGE_SIZE
        for item in self.records[start:start + PAGE_SIZE]:
            course_no = normalize_course_no(item.get("course_no", ""))
            button = discord.ui.Button(label=f"刪追蹤 {course_no}", style=discord.ButtonStyle.red)

            async def callback(interaction: discord.Interaction, course_no=course_no):
                if interaction.user.id != self.author_id:
                    await interaction.response.send_message("只有原始使用者可操作此按鈕。", ephemeral=True)
                    return

                deleted = delete_tracking_record(self.supabase, str(interaction.user.id), course_no)
                if deleted:
                    await interaction.response.send_message(f"🗑️ 已將課號 **{course_no}** 從你的追蹤清單移除。", ephemeral=True)
                else:
                    await interaction.response.send_message("❓ 移除失敗或清單中不存在該課程。", ephemeral=True)

            button.callback = callback
            self.add_item(button)

        prev_button = discord.ui.Button(label="上一頁", style=discord.ButtonStyle.gray, disabled=self.page <= 0, row=1)
        next_button = discord.ui.Button(label="下一頁", style=discord.ButtonStyle.gray, disabled=self.page >= self.total_pages - 1, row=1)

        async def prev_callback(interaction: discord.Interaction):
            await self._change_page(interaction, self.page - 1)

        async def next_callback(interaction: discord.Interaction):
            await self._change_page(interaction, self.page + 1)

        prev_button.callback = prev_callback
        next_button.callback = next_callback
        self.add_item(prev_button)
        self.add_item(next_button)

    async def _change_page(self, interaction: discord.Interaction, page: int) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此按鈕。", ephemeral=True)
            return
        self.page = min(max(page, 0), self.total_pages - 1)
        self._build_items()
        content = await _format_tracking_page(self.records, self.page)
        await interaction.response.edit_message(content=content, view=self)


class CourseTrackingCog(commands.Cog):
    def __init__(self, bot: commands.Bot, supabase):
        self.bot = bot
        self.supabase = supabase

    @app_commands.command(name="hello")
    async def hello(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message("Hello！")

    @app_commands.command(name="聊")
    async def chat_with_model(self, interaction: discord.Interaction, *, message: str) -> None:
        """以近期對話與個人追蹤課程作為上下文向 Gemini 發問。"""
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            user_id = str(interaction.user.id)
            history = get_user_chat_history(self.supabase, user_id, CHAT_HISTORY_TURNS)
            courses, omitted_course_count = await _build_chat_courses(self.supabase, user_id)
        except Exception:
            logger.exception("準備聊天上下文失敗")
            await interaction.followup.send(
                "⚠️ 無法讀取聊天上下文，請確認 Supabase 的 `chat_history` 資料表、"
                "`tracking_list` 權限及連線設定。"
            )
            return

        prompt = build_chat_prompt(message, history, courses, omitted_course_count)
        try:
            reply = await generate_text(prompt)
        except Exception:
            logger.exception("Gemini 聊天回覆失敗")
            reply = ""

        if not reply:
            await interaction.followup.send("⚠️ 無法取得模型回覆，請確認 GEMINI_API_KEY 是否設定，或稍後再試。")
            return

        retrieved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        sources = format_chat_sources(
            courses,
            COURSE_QUERY_URL,
            COURSE_SEMESTER,
            retrieved_at,
            omitted_course_count,
        )
        response = f"{reply}\n\n{sources}" if sources else reply
        try:
            save_chat_turn(
                self.supabase,
                str(interaction.user.id),
                message,
                reply,
                CHAT_HISTORY_TURNS,
            )
        except Exception:
            response += "\n\n⚠️ 本次回覆成功，但對話記憶未能儲存。"
        await _send_chat_reply(interaction, response)

    @app_commands.command(name="清除對話", description="清除你最近的聊天記憶")
    async def clear_chat_history(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            delete_user_chat_history(self.supabase, str(interaction.user.id))
        except Exception:
            logger.exception("清除使用者聊天記憶失敗")
            await interaction.followup.send("⚠️ 清除聊天記憶失敗，請稍後再試。")
            return
        await interaction.followup.send("🗑️ 已清除你的近期聊天記憶。")
        
        
    @app_commands.command(name="查課", description="查詢課程")
    @app_commands.describe(query="輸入你想查詢的課程條件，例如：週三下午的作業系統")
    async def nlp_search_course(self, interaction: discord.Interaction, query: str) -> None:
        """使用自然語言查詢課程，透過模型解析查詢內容後呼叫查課 API。"""
        # 1. 告訴 Discord Bot 正在處理中 (Thinking...)
        await interaction.response.defer(thinking=True)
        
        # 解析指令
        parsed = await parse_course_query(query)
        
        course_no = parsed.get("course_no", "")
        course_name = parsed.get("course_name", "")
        course_teacher = parsed.get("course_teacher", "")
        target_day = parsed.get("day", "")
        period_type = parsed.get("period_type", "none")
        explicit_periods = parsed.get("periods", [])
        
        target_periods = get_target_periods(period_type, explicit_periods)
        
        
        # 查詢 API
        if course_no:
            course_no = normalize_course_no(course_no)
            courses = await fetch_course_data(build_course_payload(course_no=course_no))
            display_keyword = course_no
        else:
            courses = await fetch_course_data(build_course_payload(course_name=course_name, course_teacher=course_teacher))
            display_keyword = course_name or course_teacher or query
        
           
            
        # 時間篩選邏輯
        
        if (target_day or period_type != "none") and courses:
            filtered_courses = [
                c for c in courses 
                # 在 bot.py 的 nlp_search_course 函式中
                if is_course_match(_course_time(c), target_day, target_periods)
            ]
            
            if filtered_courses:
                courses = filtered_courses
                display_keyword = f"{display_keyword} (時間: {target_day}{period_type})"
            else:
                await interaction.followup.send(f"⚠️ 找不到符合「{display_keyword}」且時間為「{target_day} {period_type}」的課程。")
                return

        # 結果檢查
        if not courses:
            await interaction.followup.send(f"❌ 找不到符合「{display_keyword}」的課程。")
            return

        # 發送最終結果
        await interaction.followup.send(
            content=format_search_results(courses, display_keyword, page=0, limit=PAGE_SIZE),
            view=SearchTrackingView(self.supabase, courses, interaction.user.id, display_keyword, page=0),
        )


    @app_commands.command(name="指令", description="顯示可用指令列表")
    async def list_commands(self, interaction: discord.Interaction) -> None:
        help_text = (
            "**可用指令列表**\n"
            "/hello - 測試機器人是否在線\n"
            "/聊 [訊息] - 向模型提問並獲得回覆\n"
            "/查課 [查詢] - 使用自然語言查詢課程，例如：週三下午的作業系統\n"
            "/指令 - 顯示此指令列表\n"
            "/加追蹤 [課號] - 將指定課程加入追蹤清單並開啟通知\n"
            "/我的追蹤 - 查看你的追蹤清單\n"
            "/刪追蹤 [課號] - 從追蹤清單中移除指定課程\n"
            "/衝堂 - 檢查追蹤課程是否有衝堂\n"
            "/每日摘要 - 查看每日追蹤課程摘要\n"
            "/狀態 - 檢查系統狀態\n"
            
        )
        await interaction.response.send_message(help_text)
    @app_commands.command(name="加追蹤", description="將指定課程加入追蹤清單並開啟通知")
    @app_commands.describe(course_no="請輸入要追蹤的課號")
    async def add_tracking(self, interaction: discord.Interaction, course_no: str) -> None:
        course_no = normalize_course_no(course_no)
        course = await _fetch_first_course(course_no)
        
        if not course:
            # 加上 ephemeral=True 讓錯誤訊息只有觸發指令的使用者看得到，避免洗版
            await interaction.response.send_message(f"❌ 查無此課號 ({course_no})", ephemeral=True)
            return

        course_name = course.get("CourseName", "未知課程")
        existing = get_tracking_record(self.supabase, str(interaction.user.id), course_no)
        
        # 情況 1：資料庫已有紀錄，只需更新通知狀態
        if existing:
            updated = update_tracking_fields(
                self.supabase,
                str(interaction.user.id),
                course_no,
                {"notify_enabled": True},
            )
            if updated:
                await interaction.response.send_message(f"📌 已將 **{course_name} ({course_no})** 轉為追蹤通知。")
            else:
                await interaction.response.send_message("⚠️ 你已收藏或追蹤這門課，但更新通知設定失敗。", ephemeral=True)
            return

        # 情況 2：資料庫無紀錄，新增一筆追蹤
        success = insert_tracking_record(self.supabase, str(interaction.user.id), course_no, course_name)
        if success:
            await interaction.response.send_message(f"📌 成功將 **{course_name} ({course_no})** 加入你的追蹤清單！")
        else:
            await interaction.response.send_message("⚠️ 你可能已經追蹤過這門課了，或資料庫寫入失敗。", ephemeral=True)

    @app_commands.command(name="我的追蹤", description="查看你的追蹤清單")
    async def view_tracking(self, interaction: discord.Interaction) -> None:
        records = get_user_tracking_records(self.supabase, str(interaction.user.id))
        if not records:
            # 加上 ephemeral=True 可以讓「清單為空」的提示只有使用者自己看得到，畫面更乾淨
            await interaction.response.send_message("📭 你的追蹤清單目前是空的喔！", ephemeral=True)
            return

        content = await _format_tracking_page(records, 0)
        await interaction.response.send_message(
            content, 
            view=TrackingListView(self.supabase, records, interaction.user.id)
        )

    @app_commands.command(name="刪追蹤", description="從追蹤清單中移除指定課程")
    @app_commands.describe(course_no="請輸入要取消追蹤的課號")
    async def remove_tracking(self, interaction: discord.Interaction, course_no: str) -> None:
        course_no = normalize_course_no(course_no)
        # ctx.author.id 改為 interaction.user.id
        deleted = delete_tracking_record(self.supabase, str(interaction.user.id), course_no)
        
        if deleted:
            await interaction.response.send_message(f"🗑️ 已將課號 **{course_no}** 從你的清單中移除。")
        else:
            # 沒找到課程時，可以用 ephemeral=True 發送隱藏訊息
            await interaction.response.send_message(f"❓ 清單裡好像沒有課號為 **{course_no}** 的課喔！", ephemeral=True)

    

    @app_commands.command(name="衝堂", description="檢查追蹤課程是否有衝堂")
    async def check_conflicts(self, interaction: discord.Interaction) -> None:
        records = get_user_tracking_records(self.supabase, str(interaction.user.id))
        if len(records) < 2:
            await interaction.response.send_message("目前追蹤少於兩門課，沒有可檢查的衝堂組合。", ephemeral=True)
            return

        tasks = [_fetch_first_course(normalize_course_no(item.get("course_no", ""))) for item in records]
        courses = await asyncio.gather(*tasks)
        by_time: dict[str, list[str]] = {}
        for record, course in zip(records, courses):
            if not course:
                continue
            time_text = _course_time(course)
            if not time_text or time_text == "未定":
                continue
            by_time.setdefault(time_text, []).append(f"{record.get('course_name', '未知課程')} ({record.get('course_no')})")

        conflicts = {time_text: names for time_text, names in by_time.items() if len(names) > 1}
        if not conflicts:
            await interaction.response.send_message("✅ 目前沒有發現明顯衝堂。", ephemeral=True)
            return

        lines = ["⚠️ **可能衝堂：**\n"]
        for time_text, names in conflicts.items():
            lines.append(f"`{time_text}`：{', '.join(names)}\n")
        await interaction.response.send_message("".join(lines))

    @app_commands.command(name="每日摘要", description="查看每日追蹤課程摘要")
    async def daily_summary(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        records = get_user_tracking_records(self.supabase, str(interaction.user.id))
        if not records:
            await interaction.response.send_message("📭 你的追蹤清單目前是空的喔！", ephemeral=True)
            return
        content = await _format_tracking_page(records, 0)
        await interaction.user.send("🌅 **今日追蹤課程摘要**\n" + content)
        await interaction.response.send_message("✅ 已將今日摘要私訊給你。")

    @app_commands.command(name="狀態", description="檢查系統狀態")
    async def health_check(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        supabase_ok = check_supabase_connection(self.supabase)
        api_ok = bool(await fetch_course_data(build_course_payload(course_name="")))
        monitor_running = bool(getattr(self.bot, "_monitor_task", None) and self.bot._monitor_task.is_running())
        daily_running = bool(getattr(self.bot, "_daily_summary_task", None) and self.bot._daily_summary_task.is_running())
        await interaction.followup.send(
            "**系統狀態**\n"
            f"Discord：✅ 已連線\n"
            f"Supabase：{'✅' if supabase_ok else '❌'}\n"
            f"查課 API：{'✅' if api_ok else '❌'}\n"
            f"監控任務：{'✅ 執行中' if monitor_running else '❌ 未執行'}\n"
            f"每日摘要：{'✅ 執行中' if daily_running else '❌ 未執行'}"
        )

    @app_commands.command(name="管理", description="查看管理統計")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def admin_stats(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        stats = get_tracking_stats(self.supabase)
        monitor_running = bool(getattr(self.bot, "_monitor_task", None) and self.bot._monitor_task.is_running())
        daily_running = bool(getattr(self.bot, "_daily_summary_task", None) and self.bot._daily_summary_task.is_running())
        await interaction.response.send_message(
            "**管理統計**\n"
            f"追蹤筆數：{stats['records']}\n"
            f"使用者數：{stats['users']}\n"
            f"課程數：{stats['courses']}\n"
            f"監控任務：{'執行中' if monitor_running else '未執行'}\n"
            f"每日摘要：{'執行中' if daily_running else '未執行'}"
        )


def create_bot(supabase):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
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
        # 1. 先確保 Cog 已經加入 (這會自動註冊斜線指令到 tree)
        if not getattr(bot, "_initialized", False):
            try:
                await bot.add_cog(CourseTrackingCog(bot, supabase))
                bot._initialized = True
                logger.info("✅ Cog 已註冊")
            except Exception:
                logger.exception("無法註冊 Cog")

        # 2. 最後才進行同步
        try:
            synced = await bot.tree.sync()
            logger.info(f"✅ 已同步 {len(synced)} 個斜線指令")
        except Exception:
            logger.exception("同步指令失敗")

        try:
            from monitor import setup_daily_summary, setup_monitor

            monitor_task = setup_monitor(bot, supabase)
            monitor_task.start()
            bot._monitor_task = monitor_task
            daily_summary_task = setup_daily_summary(bot, supabase)
            daily_summary_task.start()
            bot._daily_summary_task = daily_summary_task
            logger.info("✅ 自動監聽系統 (monitor.py) 已啟動！")
        except Exception:
            logger.exception("無法啟動監控任務")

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
            await ctx.send("⚠️ 參數格式不正確，請用 `$指令` 查看用法。")
            return

        logger.exception("指令執行錯誤：%s", original)
        try:
            await ctx.send(f"⚠️ 指令執行發生錯誤：{original.__class__.__name__}: {original}")
        except Exception:
            pass

    return bot
