"""每日早安課表私訊推播（Opt-in 預設關閉、週末與無課日靜音、一鍵暫停與 50007 封鎖保護）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Any

import discord
from discord.ext import tasks

from config import COURSE_SEMESTER
from filter_utils import parse_time_slots
from timetable_renderer import DAY_SHORT_ZH, PERIOD_ORDER, PERIOD_TIMES
from user_settings import (
    get_effective_semester,
    list_morning_push_subscribers,
    upsert_user_settings,
)

logger = logging.getLogger(__name__)
TAIPEI_TZ = timezone(timedelta(hours=8), "Asia/Taipei")
_WEEKDAY_TO_CODE = {0: "M", 1: "T", 2: "W", 3: "R", 4: "F", 5: "S", 6: "U"}
_PERIOD_RANK = {p: idx for idx, p in enumerate(PERIOD_ORDER)}
_SENT_TODAY: set[tuple[str, str]] = set()


class PersistentPausePushButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"v1:push:pause",
):
    """每則早安課表私訊附帶的一鍵「暫停推播」持久化按鈕（重啟後亦有效）。"""

    def __init__(self, item: discord.ui.Button | None = None) -> None:
        btn = item or discord.ui.Button(
            label="🔕 暫停推播",
            style=discord.ButtonStyle.secondary,
            custom_id="v1:push:pause",
        )
        super().__init__(btn)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> PersistentPausePushButton:
        return cls(item=item)

    async def callback(self, interaction: discord.Interaction) -> None:
        upsert_user_settings(str(interaction.user.id), daily_push_time="")
        await interaction.response.send_message(
            "🔕 已暫停每日早安課表推播，隨時可在 `/設定` 重新開啟。",
            ephemeral=True,
        )


def build_morning_push_view() -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(PersistentPausePushButton())
    return view


def format_morning_timetable_dm(
    courses: list[dict[str, Any]],
    weekday_code: str,
    *,
    moodle_deadlines_section: str | None = None,
) -> str | None:
    """組合當日純文字課表私訊；週末或今日無課時回傳 None（靜音不打擾）。
    若 moodle_deadlines_section 非空（48 小時內有死線），附加於課表下方；無死線時完全不提。
    """
    if weekday_code in {"S", "U"}:
        return None

    grouped: dict[str, dict[str, Any]] = {}
    for raw in courses or []:
        node = str(raw.get("node") or raw.get("Node") or raw.get("time_str") or "")
        day_periods = [p for d, p in parse_time_slots(node) if d == weekday_code and p in _PERIOD_RANK]
        if not day_periods:
            continue
        cno = str(raw.get("course_no") or raw.get("CourseNo") or "").strip().upper()
        name = str(raw.get("course_name") or raw.get("CourseName") or cno or "未知課程").strip()
        room = str(raw.get("room") or raw.get("ClassRoomNo") or raw.get("Room") or "").strip()
        key = cno or name
        entry = grouped.setdefault(key, {"name": name, "room": room, "periods": set()})
        entry["periods"].update(day_periods)

    if not grouped:
        return None

    sorted_items = sorted(
        grouped.values(),
        key=lambda e: min(_PERIOD_RANK[p] for p in e["periods"]),
    )
    day_label = DAY_SHORT_ZH.get(weekday_code, weekday_code)
    lines = [f"☀️ **早安！你今天（{day_label}）共有 {len(sorted_items)} 門課：**\n"]
    for item in sorted_items:
        ps = sorted(item["periods"], key=lambda p: _PERIOD_RANK[p])
        p_range = f"第 {ps[0]} 節" if len(ps) == 1 else f"第 {ps[0]}–{ps[-1]} 節"
        start_time = PERIOD_TIMES.get(ps[0], "")
        room_str = f"｜📍 {item['room']}" if item["room"] else ""
        lines.append(f"• `{start_time}` {p_range}｜**{item['name']}**{room_str}")
    if moodle_deadlines_section:
        lines.append(f"\n{moodle_deadlines_section}")
    lines.append("\n💡 *不想每天收到提醒可點下方「🔕 暫停推播」。*")
    full_text = "\n".join(lines)
    if len(full_text) > 1950:
        full_text = full_text[:1940] + "\n…（訊息已截斷）"
    return full_text


async def dispatch_morning_push_tick(
    bot,
    *,
    timetable_store,
    moodle_store=None,
    now_dt: datetime | None = None,
    supabase=None,
    db_path=None,
) -> int:
    """檢查當前台北時間（HH:MM）並發送符合條件的早安課表私訊，回傳實際送出筆數。"""
    now = (now_dt or datetime.now(TAIPEI_TZ)).astimezone(TAIPEI_TZ)
    weekday_code = _WEEKDAY_TO_CODE.get(now.weekday(), "M")
    if weekday_code in {"S", "U"}:
        return 0

    date_key = now.strftime("%Y-%m-%d")
    hhmm = now.strftime("%H:%M")

    # 跨日清理去重集合
    if _SENT_TODAY and all(d != date_key for _, d in _SENT_TODAY):
        _SENT_TODAY.clear()

    subscribers = list_morning_push_subscribers(db_path=db_path, supabase=supabase)
    sent_count = 0
    for cfg in subscribers:
        uid = str(cfg.get("user_id") or "").strip()
        if not uid or cfg.get("daily_push_time") != hhmm:
            continue
        if (uid, date_key) in _SENT_TODAY:
            continue

        sem = get_effective_semester(cfg, COURSE_SEMESTER)
        courses = timetable_store.get_courses(uid, semester=sem)

        deadlines_section: str | None = None
        try:
            from moodle_service import format_morning_deadlines_section
            from moodle_store import default_moodle_store

            m_store = moodle_store if moodle_store is not None else default_moodle_store
            if m_store.get_binding(uid) is not None:
                _, m_events = await m_store.get_user_events(uid, force_refresh=False, now=now)
                deadlines_section = format_morning_deadlines_section(m_events, now=now, hours=48)
        except Exception as exc:
            logger.debug("早安推播略過 Moodle 死線區塊（user_id=%s）：%s", uid, exc)

        text = format_morning_timetable_dm(
            courses,
            weekday_code,
            moodle_deadlines_section=deadlines_section,
        )
        if not text:
            _SENT_TODAY.add((uid, date_key))
            continue

        try:
            user = bot.get_user(int(uid)) or await bot.fetch_user(int(uid))
            await user.send(text, view=build_morning_push_view())
            _SENT_TODAY.add((uid, date_key))
            sent_count += 1
        except discord.Forbidden as exc:
            if getattr(exc, "code", None) == 50007 or True:
                logger.info("使用者 %s 封鎖私訊（Forbidden），自動標記 dm_blocked=True。", uid)
                upsert_user_settings(uid, dm_blocked=True, db_path=db_path, supabase=supabase)
        except Exception as exc:
            logger.warning("發送早安課表私訊失敗（user_id=%s）：%s", uid, exc)

    return sent_count


def setup_morning_push(bot, supabase, timetable_store):
    """建立每分鐘檢查一次的早安課表私訊背景任務。"""

    @tasks.loop(minutes=1)
    async def morning_push_loop():
        await dispatch_morning_push_tick(
            bot,
            timetable_store=timetable_store,
            supabase=supabase,
        )

    @morning_push_loop.before_loop
    async def before_morning_push():
        await bot.wait_until_ready()

    return morning_push_loop
