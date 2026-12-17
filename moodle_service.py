"""Moodle 待辦整理、死線提醒（24h/3h 去重與凌晨靜音合併）與修課同步邏輯。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import re
from typing import Any, Iterable

import discord
from discord.ext import tasks

from config import MOODLE_BASE_URL
from course_search import COURSE_NO_RE, normalize_text
from moodle_client import MoodleCourse, MoodleEvent, TAIPEI_TZ
from moodle_security import MoodleError
from moodle_store import MoodleStore, default_moodle_store

logger = logging.getLogger(__name__)

MAX_DISCORD_MESSAGE_LEN = 1950
MAX_EMBED_FIELD_LEN = 1000
QUIET_START_HOUR = 0   # 00:00
QUIET_END_HOUR = 7     # 07:00（凌晨 00:00–06:59 靜音，3h 提醒會 clamp 至 07:00 合併發送）
REMINDER_POLL_MINUTES = 30


def format_relative_time(due_at: datetime, now: datetime) -> str:
    """將截止時間轉為直覺的相對時間（例如「剩 5 小時」、「已逾期 2 小時」）。"""
    ref_now = now.astimezone(TAIPEI_TZ)
    target = due_at.astimezone(TAIPEI_TZ)
    delta_seconds = int((target - ref_now).total_seconds())
    abs_sec = abs(delta_seconds)

    days, rem = divmod(abs_sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60

    if days >= 1:
        span = f"{days} 天 {hours} 小時" if hours else f"{days} 天"
    elif hours >= 1:
        span = f"{hours} 小時 {minutes} 分" if (hours < 3 and minutes) else f"{hours} 小時"
    elif minutes >= 1:
        span = f"{minutes} 分鐘"
    else:
        span = "不到 1 分鐘"

    return f"已逾期 {span}" if delta_seconds < 0 else f"剩 {span}"


def group_todo_events(
    events: Iterable[MoodleEvent],
    *,
    now: datetime,
    days: int = 7,
    include_submitted: bool = False,
    max_overdue_days: int = 7,
) -> dict[str, list[MoodleEvent]]:
    """將事件分為：已逾期／今天／明天／3 天內／之後。"""
    ref_now = now.astimezone(TAIPEI_TZ)
    today_date = ref_now.date()
    tomorrow_date = today_date + timedelta(days=1)
    three_day_date = today_date + timedelta(days=3)
    min_cutoff = ref_now - timedelta(days=max_overdue_days)
    max_cutoff = ref_now + timedelta(days=max(1, int(days)))

    groups: dict[str, list[MoodleEvent]] = {
        "overdue": [],
        "today": [],
        "tomorrow": [],
        "within_3_days": [],
        "later": [],
    }

    for ev in sorted(events or [], key=lambda e: (e.due_at, e.title)):
        if not include_submitted and ev.submitted is True:
            continue
        due = ev.due_at.astimezone(TAIPEI_TZ)
        if due < min_cutoff or due > max_cutoff:
            continue
        if due < ref_now:
            groups["overdue"].append(ev)
        elif due.date() == today_date:
            groups["today"].append(ev)
        elif due.date() == tomorrow_date:
            groups["tomorrow"].append(ev)
        elif due.date() <= three_day_date:
            groups["within_3_days"].append(ev)
        else:
            groups["later"].append(ev)

    return groups


def _truncate_lines(lines: list[str], max_chars: int = MAX_EMBED_FIELD_LEN) -> str:
    """將多行文字安全截斷於 max_chars 內，並標示剩餘筆數。"""
    output: list[str] = []
    used = 0
    for idx, line in enumerate(lines):
        remaining = len(lines) - idx
        suffix = f"\n…另有 {remaining} 項" if remaining > 0 else ""
        addition = (1 if output else 0) + len(line)
        if used + addition + len(suffix) > max_chars:
            if not output:
                output.append(line[: max(1, max_chars - 3)] + "…")
            else:
                output.append(f"…另有 {remaining} 項")
            break
        output.append(line)
        used += addition
    return "\n".join(output)


def _format_todo_line(ev: MoodleEvent, now: datetime) -> str:
    rel = format_relative_time(ev.due_at, now)
    due_str = ev.due_at.astimezone(TAIPEI_TZ).strftime("%m/%d %H:%M")
    status_tag = ""
    if ev.submitted is True:
        status_tag = " ✅已繳"
    elif ev.submitted is False:
        status_tag = " ⏳未繳"
    course_short = ev.course_name[:22] + ("…" if len(ev.course_name) > 22 else "")
    title_short = ev.title[:36] + ("…" if len(ev.title) > 36 else "")
    link_part = f"[{title_short}]({ev.url})" if ev.url.startswith("https://") else title_short
    return f"• **{course_short}**｜{link_part}（**{rel}** · `{due_str}`）{status_tag}"


def build_todo_embed(
    events: Iterable[MoodleEvent],
    *,
    now: datetime,
    mode: str,
    days: int = 7,
) -> discord.Embed:
    """建構 /待辦 分組 Embed（嚴格控管字數上限，並清楚標示 ICS vs Token 模式差異）。"""
    groups = group_todo_events(events, now=now, days=days, include_submitted=False)
    total_count = sum(len(v) for v in groups.values())

    if groups["overdue"]:
        color = discord.Color.red()
    elif groups["today"]:
        color = discord.Color.orange()
    else:
        color = discord.Color.teal()

    embed = discord.Embed(
        title=f"📋 Moodle 待辦清單（未來 {days} 天）",
        color=color,
    )

    if total_count == 0:
        embed.description = f"🎉 未來 {days} 天內沒有未完成的待辦或截止事件！"
    else:
        embed.description = f"共 **{total_count}** 項待辦（依緊急程度分組）："
        section_meta = (
            ("overdue", "🚨 已逾期"),
            ("today", "🔥 今天截止"),
            ("tomorrow", "⏰ 明天截止"),
            ("within_3_days", "📌 3 天內"),
            ("later", "🗓️ 之後"),
        )
        for key, label in section_meta:
            items = groups[key]
            if not items:
                continue
            lines = [_format_todo_line(ev, now) for ev in items]
            embed.add_field(
                name=f"{label}（{len(items)}）",
                value=_truncate_lines(lines, MAX_EMBED_FIELD_LEN),
                inline=False,
            )

    if mode == "token":
        footer = "Token 模式｜已自動過濾已繳交作業｜僅你本人可見"
    else:
        footer = "ICS 模式｜無法判斷是否已繳交、範圍依匯出設定（過期需重綁）｜僅你本人可見"
    embed.set_footer(text=footer)
    return embed


def format_morning_deadlines_section(
    events: Iterable[MoodleEvent],
    *,
    now: datetime,
    hours: int = 48,
) -> str | None:
    """組合早安推播附帶的「48 小時內待辦」段落；無符合事件時回傳 None（零噪音）。"""
    ref_now = now.astimezone(TAIPEI_TZ)
    cutoff = ref_now + timedelta(hours=hours)
    upcoming = [
        ev
        for ev in sorted(events or [], key=lambda e: (e.due_at, e.title))
        if ev.submitted is not True and ref_now <= ev.due_at.astimezone(TAIPEI_TZ) <= cutoff
    ]
    if not upcoming:
        return None

    lines = [f"📌 **未來 {hours} 小時內 Moodle 死線（{len(upcoming)} 項）：**"]
    for ev in upcoming[:5]:
        rel = format_relative_time(ev.due_at, ref_now)
        due_str = ev.due_at.astimezone(TAIPEI_TZ).strftime("%m/%d %H:%M")
        course_short = ev.course_name[:18] + ("…" if len(ev.course_name) > 18 else "")
        title_short = ev.title[:30] + ("…" if len(ev.title) > 30 else "")
        lines.append(f"• **{course_short}**｜{title_short}（**{rel}** · `{due_str}`）")
    if len(upcoming) > 5:
        lines.append(f"…另有 {len(upcoming) - 5} 項，輸入 `/待辦` 查看全部")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 24h / 3h 死線提醒（持久化去重 ＋ 凌晨 3h 提醒 clamp 合併）
# ---------------------------------------------------------------------------

def _is_quiet_hour(dt: datetime) -> bool:
    hour = dt.astimezone(TAIPEI_TZ).hour
    return QUIET_START_HOUR <= hour < QUIET_END_HOUR


def collect_due_reminders(
    events: Iterable[MoodleEvent],
    *,
    user_id: str,
    now: datetime,
    store: MoodleStore,
) -> list[tuple[MoodleEvent, str]]:
    """找出目前應發送的 (event, threshold) 清單：
    - 24h 提醒：剩餘 3h < remaining <= 24h（且不在凌晨靜音時段）
    - 3h 提醒：剩餘 0 < remaining <= 3h；若原 3h 觸發點落在凌晨 00:00–06:59，
      會在 07:00 後（非靜音時段）補發並合併成一則 DM，不在凌晨打擾。
    """
    ref_now = now.astimezone(TAIPEI_TZ)
    if _is_quiet_hour(ref_now):
        # 凌晨 00:00–06:59 全面靜音，等 07:00 再統一發送並合併
        return []

    pending: list[tuple[MoodleEvent, str]] = []
    for ev in sorted(events or [], key=lambda e: (e.due_at, e.title)):
        if ev.submitted is True:
            continue
        due = ev.due_at.astimezone(TAIPEI_TZ)
        remaining_sec = (due - ref_now).total_seconds()
        if remaining_sec <= 0:
            continue

        # 3 小時內提醒（包含凌晨被 clamp 到 07:00 的事件）；發過 3h 就不應再補發 24h
        if remaining_sec <= 3 * 3600:
            if not store.is_reminder_sent(user_id, ev.event_id, "3h"):
                pending.append((ev, "3h"))
        elif remaining_sec <= 24 * 3600:
            if not store.is_reminder_sent(user_id, ev.event_id, "24h"):
                pending.append((ev, "24h"))

    return pending


def format_batched_reminder_dm(
    items: list[tuple[MoodleEvent, str]],
    *,
    now: datetime,
    mode: str,
) -> str:
    """將同一輪所有到期提醒合併成一則精簡私訊（嚴格控管於 Discord 2000 字上限內）。"""
    ref_now = now.astimezone(TAIPEI_TZ)
    header = f"⏰ **Moodle 死線提醒（共 {len(items)} 項即將截止）**\n"
    lines: list[str] = []
    for ev, threshold in items:
        badge = "🚨 3小時內" if threshold == "3h" else "🔔 24小時內"
        rel = format_relative_time(ev.due_at, ref_now)
        due_str = ev.due_at.astimezone(TAIPEI_TZ).strftime("%m/%d %H:%M")
        course_short = ev.course_name[:20] + ("…" if len(ev.course_name) > 20 else "")
        title_short = ev.title[:34] + ("…" if len(ev.title) > 34 else "")
        url_part = f"\n   🔗 {ev.url}" if ev.url.startswith("https://") else ""
        lines.append(f"• {badge}｜**{course_short}**｜{title_short}（**{rel}** · `{due_str}`）{url_part}")

    footer = (
        "\n\n💡 *輸入 `/待辦` 查看完整清單，或在 `/設定` 關閉 Moodle 提醒。*"
        if mode == "token"
        else "\n\n💡 *目前為 ICS 模式（無法判斷是否已繳交）；輸入 `/待辦` 查看全部或於 `/設定` 調整。*"
    )
    body_budget = MAX_DISCORD_MESSAGE_LEN - len(header) - len(footer)
    body = _truncate_lines(lines, max(200, body_budget))
    return f"{header}{body}{footer}"


async def dispatch_moodle_reminders_tick(
    bot,
    *,
    store: MoodleStore = default_moodle_store,
    now_dt: datetime | None = None,
    session=None,
) -> int:
    """執行一次 Moodle 24h/3h 死線提醒掃描，回傳實際送出私訊的使用者數。"""
    now = (now_dt or datetime.now(TAIPEI_TZ)).astimezone(TAIPEI_TZ)
    if _is_quiet_hour(now):
        return 0

    sent_users = 0
    for binding in store.list_bindings():
        if not binding.reminders_enabled:
            continue
        try:
            _, events = await store.get_user_events(
                binding.user_id,
                force_refresh=False,
                now=now,
                session=session,
            )
        except MoodleError as exc:
            logger.warning("輪詢 Moodle 事件失敗（user_id=%s）：%s", binding.user_id, exc)
            continue
        except Exception:
            logger.exception("輪詢 Moodle 事件發生未預期錯誤（user_id=%s）", binding.user_id)
            continue

        pending = collect_due_reminders(events, user_id=binding.user_id, now=now, store=store)
        if not pending:
            continue

        text = format_batched_reminder_dm(pending, now=now, mode=binding.mode)
        view = discord.ui.View()
        view.add_item(
            discord.ui.Button(
                label="開啟 Moodle 行事曆",
                style=discord.ButtonStyle.link,
                url=f"{binding.base_url}/calendar/view.php",
            )
        )
        try:
            user = bot.get_user(int(binding.user_id)) or await bot.fetch_user(int(binding.user_id))
            await user.send(text, view=view)
            for ev, threshold in pending:
                store.mark_reminder_sent(binding.user_id, ev.event_id, threshold)
            sent_users += 1
        except discord.Forbidden:
            logger.info("使用者 %s 封鎖私訊，自動關閉其 Moodle 死線提醒。", binding.user_id)
            store.set_reminders_enabled(binding.user_id, False)
        except Exception as exc:
            logger.warning("發送 Moodle 提醒私訊失敗（user_id=%s）：%s", binding.user_id, exc)

    return sent_users


def setup_moodle_monitor(bot, store: MoodleStore = default_moodle_store):
    """建立每 30 分鐘檢查一次的 Moodle 死線提醒背景任務（不拖慢 Bot 啟動）。"""

    @tasks.loop(minutes=REMINDER_POLL_MINUTES)
    async def moodle_reminder_loop():
        await dispatch_moodle_reminders_tick(bot, store=store)

    @moodle_reminder_loop.before_loop
    async def before_moodle_reminder():
        await bot.wait_until_ready()

    return moodle_reminder_loop


# ---------------------------------------------------------------------------
# Moodle 修課同步（課號優先、課名精確唯一備援；嚴格只動 source="moodle"）
# ---------------------------------------------------------------------------

_ALT_COURSE_NO_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z]{2,3}\d{6,7})(?![A-Za-z0-9])")


def _extract_course_codes(course: MoodleCourse) -> list[str]:
    """從 Moodle 課程的 shortname / idnumber / fullname 擷取臺科大課號。"""
    found: list[str] = []
    for field in (course.shortname, course.idnumber, course.fullname):
        upper = str(field or "").upper()
        for pattern in (COURSE_NO_RE, _ALT_COURSE_NO_RE):
            for match in pattern.findall(upper):
                code = str(match).strip().upper()
                if code and code not in found:
                    found.append(code)
    return found


def match_moodle_courses_to_catalog(
    moodle_courses: Iterable[MoodleCourse],
    catalog_courses: Iterable[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[MoodleCourse]]:
    """將 Moodle 修課清單對齊臺科大課程目錄：
    1. 優先以課號 pattern 精確比對 CourseNo。
    2. 課號對不到時，僅在目錄中「正規化課名完全一致且唯一」時才配對；
       同名多班或查無者一律誠實列入 unmatched，絕不模糊猜測。
    """
    by_no: dict[str, dict[str, Any]] = {}
    by_name: dict[str, list[dict[str, Any]]] = {}
    for c in catalog_courses or []:
        cno = str(c.get("CourseNo") or c.get("course_no") or "").strip().upper()
        if cno:
            by_no[cno] = c
        name = normalize_text(c.get("CourseName") or c.get("course_name") or "")
        if name:
            by_name.setdefault(name, []).append(c)

    matched: list[dict[str, Any]] = []
    seen_nos: set[str] = set()
    unmatched: list[MoodleCourse] = []

    for mc in moodle_courses or []:
        hit: dict[str, Any] | None = None
        for code in _extract_course_codes(mc):
            if code in by_no:
                hit = by_no[code]
                break

        if hit is None:
            for candidate_name in (mc.fullname, mc.shortname):
                norm = normalize_text(candidate_name)
                if norm and len(by_name.get(norm, [])) == 1:
                    hit = by_name[norm][0]
                    break

        if hit is not None:
            cno = str(hit.get("CourseNo") or hit.get("course_no") or "").strip().upper()
            if cno and cno not in seen_nos:
                seen_nos.add(cno)
                matched.append(hit)
        else:
            unmatched.append(mc)

    return matched, unmatched


def apply_moodle_course_sync(
    timetable_store,
    user_id: int | str,
    matched_courses: Iterable[dict[str, Any]],
    *,
    semester: str | None = None,
) -> dict[str, Any]:
    """將預覽確認後的 Moodle 課程寫入個人課表（僅新增／更新 source='moodle'，不動手動與必修課）。"""
    removed_old = timetable_store.clear_timetable(user_id, semester=semester, source="moodle")
    result = timetable_store.import_courses(
        user_id,
        list(matched_courses or []),
        source="moodle",
        semester=semester,
    )
    return {
        "removed_old_moodle": removed_old,
        "added": result.get("added", []),
        "skipped": result.get("skipped", []),
    }


def build_course_sync_preview_embed(
    matched: list[dict[str, Any]],
    unmatched: list[MoodleCourse],
) -> discord.Embed:
    """建構 Moodle 修課同步預覽 Embed（明確列出對齊成功與對不上的課，且嚴格控制字數）。"""
    embed = discord.Embed(
        title="📥 Moodle 修課同步預覽",
        description=(
            "請確認以下對齊結果後點擊 **「✅ 確認同步」**。\n"
            "同步只會新增／更新來源為 `moodle` 的課程，**絕不會動到你手動加入或帶入必修的課**。"
        ),
        color=discord.Color.blurple() if matched else discord.Color.orange(),
    )
    if matched:
        matched_lines = [
            f"• `{c.get('CourseNo') or c.get('course_no')}` **{c.get('CourseName') or c.get('course_name')}**（{c.get('Node') or c.get('node') or '無節次'}）"
            for c in matched
        ]
        embed.add_field(
            name=f"✅ 對齊成功（{len(matched)} 門）",
            value=_truncate_lines(matched_lines, MAX_EMBED_FIELD_LEN),
            inline=False,
        )
    else:
        embed.add_field(
            name="✅ 對齊成功（0 門）",
            value="目前沒有可直接對齊到本學期課程目錄的 Moodle 課程。",
            inline=False,
        )

    if unmatched:
        unmatched_lines = [
            f"• {mc.fullname or mc.shortname}" + (f"（`{mc.shortname}`）" if mc.shortname and mc.shortname != mc.fullname else "")
            for mc in unmatched
        ]
        embed.add_field(
            name=f"⚠️ 未對齊（{len(unmatched)} 門，不會寫入）",
            value=_truncate_lines(unmatched_lines, MAX_EMBED_FIELD_LEN),
            inline=False,
        )

    embed.set_footer(text="僅依課號或唯一課名精確配對，不會模糊猜測")
    return embed
