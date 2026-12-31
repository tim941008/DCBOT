"""Moodle 待辦整理、死線提醒（每人自訂時間點／安靜時段／逾期彙整，去重）與修課同步邏輯。"""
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
from user_settings import (
    DEADLINE_QUIET_PRESETS,
    DEADLINE_REMINDER_THRESHOLD_HOURS,
    get_deadline_reminder_prefs,
    get_user_settings,
    normalize_deadline_reminder_prefs,
)

logger = logging.getLogger(__name__)

MAX_DISCORD_MESSAGE_LEN = 1950
MAX_EMBED_FIELD_LEN = 1000
# 改版前寫死的安靜時段，保留為預設偏好（00:00–06:59 靜音，結束後合併補發）
QUIET_START_HOUR = 0   # 00:00
QUIET_END_HOUR = 7     # 07:00
REMINDER_POLL_MINUTES = 30
# 逾期彙整：每週一次（週一 08:00 後第一輪掃描；錯過週一則該週第一輪補發）。
# 理由：逾期清單變動慢，天天吵只會被關掉；週一早上彙整剛好排本週補救順序。
OVERDUE_DIGEST_WEEKDAY = 0  # 週一
OVERDUE_DIGEST_HOUR = 8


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
        lines.append(f"…另有 {len(upcoming) - 5} 項，輸入 `/moodle` 查看作業總覽")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 死線提醒（每人自訂提前時間點／安靜時段／逾期彙整；持久化去重）
# 預設偏好 = 改版前行為：24h+3h、安靜 00:00–07:00、逾期彙整關。
# ---------------------------------------------------------------------------

def _is_quiet_hour(dt: datetime, prefs: dict[str, Any] | None = None) -> bool:
    """是否落在該使用者的安靜時段（預設 00:00–06:59，同改版前）。"""
    preset = normalize_deadline_reminder_prefs(prefs)["quiet"] if prefs is not None else "00-07"
    window = DEADLINE_QUIET_PRESETS.get(preset)
    if window is None:
        return False
    start_hour, end_hour = window
    hour = dt.astimezone(TAIPEI_TZ).hour
    if start_hour <= end_hour:
        return start_hour <= hour < end_hour
    return hour >= start_hour or hour < end_hour  # 跨午夜，如 23:00–08:00


def collect_due_reminders(
    events: Iterable[MoodleEvent],
    *,
    user_id: str,
    now: datetime,
    store: MoodleStore,
    prefs: dict[str, Any] | None = None,
) -> list[tuple[MoodleEvent, str]]:
    """找出目前應發送的 (event, threshold) 清單，依該使用者的提醒偏好：

    - 每個事件只發「已進入範圍且最接近死線」的那個時間點
      （例：預設 24h+3h 時，剩 20h 發 24h、剩 2h 發 3h，同改版前）。
    - 去重鍵含時間點（f"{hours}h"）；已發過更接近死線的時間點就不再補發較遠的，
      改設定不會重複轟炸，也不會因為錯過遠時間點就漏掉近的。
    - 安靜時段內不發；時段結束後第一輪掃描會把累積的提醒合併成一則補發。
      若安靜時段蓋過死線本身，死線後不再補發提前提醒（逾期彙整另計）。
    """
    p = normalize_deadline_reminder_prefs(prefs)
    if not p["enabled"] or not p["thresholds"]:
        return []
    ref_now = now.astimezone(TAIPEI_TZ)
    if _is_quiet_hour(ref_now, p):
        return []

    pending: list[tuple[MoodleEvent, str]] = []
    for ev in sorted(events or [], key=lambda e: (e.due_at, e.title)):
        if ev.submitted is True:
            continue
        due = ev.due_at.astimezone(TAIPEI_TZ)
        remaining_sec = (due - ref_now).total_seconds()
        if remaining_sec <= 0:
            continue
        entered = [h for h in p["thresholds"] if remaining_sec <= h * 3600]
        if not entered:
            continue
        chosen = min(entered)  # 最接近死線、已進入範圍的時間點
        # 已提醒過同等或更接近死線的時間點（含改設定前發的）就不再發
        if any(
            store.is_reminder_sent(user_id, ev.event_id, f"{h}h")
            for h in DEADLINE_REMINDER_THRESHOLD_HOURS
            if h <= chosen
        ):
            continue
        pending.append((ev, f"{chosen}h"))
    return pending


_THRESHOLD_BADGES = {
    "72h": "🔔 3天內",
    "24h": "🔔 24小時內",
    "3h": "🚨 3小時內",
    "1h": "🚨 1小時內",
}


def format_batched_reminder_dm(
    items: list[tuple[MoodleEvent, str]],
    *,
    now: datetime,
) -> str:
    """將同一輪所有到期提醒合併成一則精簡私訊（嚴格控管於 Discord 2000 字上限內）。"""
    ref_now = now.astimezone(TAIPEI_TZ)
    header = f"⏰ **Moodle 死線提醒（{len(items)} 項）**\n"
    lines: list[str] = []
    for ev, threshold in items:
        badge = _THRESHOLD_BADGES.get(threshold, "🔔 提醒")
        rel = format_relative_time(ev.due_at, ref_now)
        due_str = ev.due_at.astimezone(TAIPEI_TZ).strftime("%m/%d %H:%M")
        course_short = ev.course_name[:20] + ("…" if len(ev.course_name) > 20 else "")
        title_short = ev.title[:34] + ("…" if len(ev.title) > 34 else "")
        url_part = f"\n   🔗 {ev.url}" if ev.url.startswith("https://") else ""
        lines.append(f"• {badge}｜**{course_short}**｜{title_short}（**{rel}** · `{due_str}`）{url_part}")

    footer = "\n\n輸入 `/moodle` 看作業總覽；提醒時間可在 `/設定` →「⏰ 死線提醒」調整。"
    body_budget = MAX_DISCORD_MESSAGE_LEN - len(header) - len(footer)
    body = _truncate_lines(lines, max(200, body_budget))
    return f"{header}{body}{footer}"


def collect_overdue_digest(
    events: Iterable[MoodleEvent],
    *,
    user_id: str,
    now: datetime,
    store: MoodleStore,
    prefs: dict[str, Any] | None = None,
) -> list[MoodleEvent]:
    """逾期未繳彙整：開啟者每週一次（週一 08:00 後第一輪非安靜掃描）。

    同一 ISO 週只發一次（去重鍵含週次）；沒有逾期項目就不發、也不佔用本週額度，
    之後該週若出現逾期仍會在下一輪掃描補發。週末不發（週六開啟不會週六＋週一連發）。
    事件來源涵蓋過去 30 天（見 moodle_store.get_user_events）。
    只列確定未繳（submitted is False）的作業；狀態不明（None，
    如非作業類事件）不列，避免把沒繳交概念的項目誤報成逾期未繳。
    """
    p = normalize_deadline_reminder_prefs(prefs)
    if not p["enabled"] or not p["overdue_digest"]:
        return []
    ref_now = now.astimezone(TAIPEI_TZ)
    week_start = (ref_now - timedelta(days=ref_now.weekday())).replace(
        hour=OVERDUE_DIGEST_HOUR, minute=0, second=0, microsecond=0
    )
    if ref_now.weekday() >= 5 or ref_now < week_start or _is_quiet_hour(ref_now, p):
        return []
    iso_year, iso_week, _ = ref_now.isocalendar()
    if store.is_reminder_sent(user_id, "overdue_digest", f"{iso_year}-W{iso_week:02d}"):
        return []
    return [
        ev
        for ev in sorted(events or [], key=lambda e: (e.due_at, e.title))
        if ev.submitted is False and ev.due_at.astimezone(TAIPEI_TZ) < ref_now
    ]


def format_overdue_digest_dm(events: list[MoodleEvent], *, now: datetime) -> str:
    """逾期彙整私訊（每週一次；控管於 Discord 2000 字上限內）。"""
    ref_now = now.astimezone(TAIPEI_TZ)
    header = f"📋 **逾期未繳彙整（{len(events)} 項）**\n"
    lines: list[str] = []
    for ev in events:
        rel = format_relative_time(ev.due_at, ref_now)
        due_str = ev.due_at.astimezone(TAIPEI_TZ).strftime("%m/%d %H:%M")
        course_short = ev.course_name[:20] + ("…" if len(ev.course_name) > 20 else "")
        title_short = ev.title[:34] + ("…" if len(ev.title) > 34 else "")
        url_part = f"\n   🔗 {ev.url}" if ev.url.startswith("https://") else ""
        lines.append(f"• **{course_short}**｜{title_short}（**{rel}** · `{due_str}`）{url_part}")
    footer = "\n\n每週彙整一次（週一早上）；可在 `/設定` →「⏰ 死線提醒」關閉。"
    body_budget = MAX_DISCORD_MESSAGE_LEN - len(header) - len(footer)
    body = _truncate_lines(lines, max(200, body_budget))
    return f"{header}{body}{footer}"


async def dispatch_moodle_reminders_tick(
    bot,
    *,
    store: MoodleStore = default_moodle_store,
    now_dt: datetime | None = None,
    session=None,
    settings_loader=None,
) -> int:
    """執行一次死線提醒掃描（依每位使用者的偏好），回傳實際送出私訊的使用者數。

    settings_loader(user_id) -> settings dict | None，預設讀 user_settings；
    讀不到設定時用預設偏好（24h+3h、安靜 00–07），同改版前行為。
    """
    now = (now_dt or datetime.now(TAIPEI_TZ)).astimezone(TAIPEI_TZ)
    load_settings = settings_loader or (lambda uid: get_user_settings(uid))

    sent_users = 0
    for binding in store.list_bindings():
        if not binding.reminders_enabled:
            continue
        try:
            prefs = get_deadline_reminder_prefs(load_settings(binding.user_id))
        except Exception:
            logger.exception("讀取死線提醒偏好失敗（user_id=%s），改用預設", binding.user_id)
            prefs = normalize_deadline_reminder_prefs(None)
        if not prefs["enabled"]:
            continue
        if _is_quiet_hour(now, prefs):
            continue  # 安靜時段不發，結束後第一輪合併補發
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

        pending = collect_due_reminders(
            events, user_id=binding.user_id, now=now, store=store, prefs=prefs
        )
        overdue = collect_overdue_digest(
            events, user_id=binding.user_id, now=now, store=store, prefs=prefs
        )
        if not pending and not overdue:
            continue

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
            if pending:
                await user.send(format_batched_reminder_dm(pending, now=now), view=view)
                for ev, threshold in pending:
                    store.mark_reminder_sent(binding.user_id, ev.event_id, threshold)
            if overdue:
                await user.send(format_overdue_digest_dm(overdue, now=now), view=view)
                iso_year, iso_week, _ = now.isocalendar()
                store.mark_reminder_sent(
                    binding.user_id, "overdue_digest", f"{iso_year}-W{iso_week:02d}"
                )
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
        title="📥 修課同步預覽",
        description="確認後點「✅ 確認同步」。只更新 Moodle 來源課程，不動手動／必修課。",
        color=discord.Color.blurple() if matched else discord.Color.gold(),
    )
    if matched:
        matched_lines = [
            f"• `{c.get('CourseNo') or c.get('course_no')}` **{c.get('CourseName') or c.get('course_name')}**（{c.get('Node') or c.get('node') or '無節次'}）"
            for c in matched
        ]
        embed.add_field(
            name=f"✅ 將同步（{len(matched)} 門）",
            value=_truncate_lines(matched_lines, MAX_EMBED_FIELD_LEN),
            inline=False,
        )
    else:
        embed.add_field(
            name="✅ 將同步（0 門）",
            value="沒有可對齊到本學期目錄的課程。",
            inline=False,
        )

    if unmatched:
        unmatched_lines = [
            f"• {mc.fullname or mc.shortname}" + (f"（`{mc.shortname}`）" if mc.shortname and mc.shortname != mc.fullname else "")
            for mc in unmatched
        ]
        embed.add_field(
            name=f"⚠️ 未對齊（{len(unmatched)} 門，不寫入）",
            value=_truncate_lines(unmatched_lines, MAX_EMBED_FIELD_LEN),
            inline=False,
        )

    embed.set_footer(text="僅依課號或唯一課名配對")
    return embed
