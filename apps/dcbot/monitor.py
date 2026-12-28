import asyncio
import json
import logging
import os
import random
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord.ext import tasks

from config import ADMIN_NOTIFY_USER_ID, COURSE_SELECTION_URL, ROOT_DIR
from course_api import build_course_payload, fetch_course_data
from course_search import seat_info
from database import delete_tracking_record, get_tracking_records, record_course_snapshot
from formatters import create_course_embed

logger = logging.getLogger(__name__)
notified_records: set[tuple[str, str]] = set()
last_remaining: dict[tuple[str, str], int] = {}
failure_count = 0
consecutive_api_failures = 0
SUMMARY_TIMEZONE = timezone(timedelta(hours=8), "Asia/Taipei")
SUMMARY_HOUR = 8
LOCAL_TRACKING_FILE = ROOT_DIR / ".cache" / "tracking_subscriptions.json"
_LOCAL_TRACKING_LOCK = threading.Lock()

MONITOR_INTERVAL_MAP: dict[str, float] = {
    "peak": 45.0,
    "normal": 120.0,
    "offpeak": 600.0,
}
CIRCUIT_BREAKER_THRESHOLD = 3
MAX_BACKOFF_SECONDS = 900.0


def get_monitor_interval_seconds(
    mode: str | None = None,
    *,
    consecutive_failures: int = 0,
    jitter_ratio: float = 0.15,
) -> float:
    """依輪詢分級（peak/normal/offpeak）、指數退避與隨機抖動計算下次輪詢間隔（秒）。"""
    resolved_mode = str(mode or os.getenv("MONITOR_MODE", "normal")).strip().lower()
    base = MONITOR_INTERVAL_MAP.get(resolved_mode, MONITOR_INTERVAL_MAP["normal"])
    if consecutive_failures >= CIRCUIT_BREAKER_THRESHOLD:
        exponent = min(4, consecutive_failures - CIRCUIT_BREAKER_THRESHOLD + 1)
        base = min(MAX_BACKOFF_SECONDS, base * (2 ** exponent))
    if jitter_ratio > 0:
        factor = random.uniform(max(0.5, 1.0 - jitter_ratio), 1.0 + jitter_ratio)
        return round(max(15.0, base * factor), 2)
    return base


def _resolve_store_path(store_path: Path | None = None) -> Path:
    return Path(store_path) if store_path is not None else LOCAL_TRACKING_FILE


def load_local_tracking_subscriptions(*, store_path: Path | None = None) -> list[dict]:
    """從本地 JSON 檔案讀取持久化的名額追蹤訂閱（機器人重啟後自動恢復）。"""
    path = _resolve_store_path(store_path)
    with _LOCAL_TRACKING_LOCK:
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            logger.exception("讀取本地追蹤訂閱檔失敗：%s", path)
            return []
    records = raw.get("subscriptions", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    return [dict(item) for item in records if isinstance(item, dict) and item.get("user_id") and item.get("course_no")]


def _save_local_tracking_subscriptions(records: list[dict], *, store_path: Path | None = None) -> None:
    path = _resolve_store_path(store_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"subscriptions": records}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(path)


def register_tracking_subscription(
    user_id: str,
    course_no: str,
    course_name: str,
    *,
    notify_enabled: bool = True,
    notify_threshold: int = 1,
    store_path: Path | None = None,
) -> bool:
    """將名額追蹤訂閱持久化寫入本地檔案，重啟後自動恢復監控。"""
    uid = str(user_id).strip()
    cno = str(course_no).strip().upper()
    if not uid or not cno:
        return False
    with _LOCAL_TRACKING_LOCK:
        path = _resolve_store_path(store_path)
        records: list[dict] = []
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                items = raw.get("subscriptions", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
                records = [dict(i) for i in items if isinstance(i, dict)]
            except Exception:
                logger.exception("讀取本地追蹤訂閱檔失敗，將重建檔案：%s", path)
                records = []

        updated = False
        for item in records:
            if str(item.get("user_id", "")).strip() == uid and str(item.get("course_no", "")).strip().upper() == cno:
                item["course_name"] = str(course_name or item.get("course_name") or "未知課程")
                item["notify_enabled"] = bool(notify_enabled)
                item["notify_threshold"] = _safe_threshold(notify_threshold)
                updated = True
                break
        if not updated:
            records.append(
                {
                    "user_id": uid,
                    "course_no": cno,
                    "course_name": str(course_name or "未知課程"),
                    "notify_enabled": bool(notify_enabled),
                    "notify_threshold": _safe_threshold(notify_threshold),
                }
            )
        _save_local_tracking_subscriptions(records, store_path=path)
    return True


def unregister_tracking_subscription(
    user_id: str,
    course_no: str,
    *,
    store_path: Path | None = None,
) -> bool:
    """從本地持久化檔案移除名額追蹤訂閱。"""
    uid = str(user_id).strip()
    cno = str(course_no).strip().upper()
    if not uid or not cno:
        return False
    with _LOCAL_TRACKING_LOCK:
        path = _resolve_store_path(store_path)
        if not path.exists():
            return False
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            items = raw.get("subscriptions", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        except Exception:
            logger.exception("讀取本地追蹤訂閱檔失敗：%s", path)
            return False
        remaining = [
            dict(item)
            for item in items
            if isinstance(item, dict)
            and not (
                str(item.get("user_id", "")).strip() == uid
                and str(item.get("course_no", "")).strip().upper() == cno
            )
        ]
        if len(remaining) == len(items):
            return False
        _save_local_tracking_subscriptions(remaining, store_path=path)
    return True


def get_all_tracking_records(supabase, *, store_path: Path | None = None) -> list[dict]:
    """合併 Supabase 與本地持久化檔案中的追蹤紀錄（同使用者＋同課號以 Supabase 優先）。"""
    merged: dict[tuple[str, str], dict] = {}
    for item in load_local_tracking_subscriptions(store_path=store_path):
        key = (str(item.get("user_id", "")).strip(), str(item.get("course_no", "")).strip().upper())
        if key[0] and key[1]:
            merged[key] = item
    if supabase is not None:
        for item in get_tracking_records(supabase):
            key = (str(item.get("user_id", "")).strip(), str(item.get("course_no", "")).strip().upper())
            if key[0] and key[1]:
                merged[key] = item
    return list(merged.values())


def _safe_threshold(value) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1


def _safe_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _truthy(value) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on", "開", "啟用", "是"}


def _seconds_until_next_summary() -> float:
    now = datetime.now(SUMMARY_TIMEZONE)
    target = now.replace(hour=SUMMARY_HOUR, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


async def _notify_admin(bot, message: str) -> None:
    if not ADMIN_NOTIFY_USER_ID:
        return
    try:
        user = await bot.fetch_user(int(ADMIN_NOTIFY_USER_ID))
        await user.send(message)
    except Exception:
        logger.exception("無法通知管理員")


async def _send_vacancy_notice(bot, item: dict, course: dict, remaining: int) -> bool:
    user_id = str(item.get("user_id", "")).strip()
    course_no = str(item.get("course_no", "")).strip().upper()
    course_name = item.get("course_name", "未知課程")
    notify_channel_id = str(item.get("notify_channel_id") or "").strip()
    message = f"🚨 **通知：你追蹤的課程「{course_name} ({course_no})」有名額了！剩餘 {remaining} 個！**"
    embed = create_course_embed(course, title="🔥 搶課警報！有名額了")
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="前往選課系統", style=discord.ButtonStyle.link, url=COURSE_SELECTION_URL))

    delivered = False
    if user_id:
        try:
            user = await bot.fetch_user(int(user_id))
            await user.send(message)
            await user.send(embed=embed, view=view)
            delivered = True
        except Exception as error:
            logger.warning("無法私訊使用者 %s: %s", user_id, error)

    if notify_channel_id:
        try:
            channel = bot.get_channel(int(notify_channel_id)) or await bot.fetch_channel(int(notify_channel_id))
            await channel.send(message, embed=embed, view=view)
            delivered = True
        except Exception as error:
            logger.warning("無法通知頻道 %s: %s", notify_channel_id, error)

    # 若訂閱者所在的伺服器目前有機器人連線中的語音頻道，同步排入高優先級 TTS 搶課廣播
    from config import is_voice_enabled

    if user_id and is_voice_enabled():
        try:
            from voice_service import voice_manager

            uid_int = int(user_id)
            announcement = f"注意！你追蹤的《{course_name}》釋出 {remaining} 個名額了，快去選課系統！"
            for guild in getattr(bot, "guilds", []) or []:
                if not voice_manager.has_active_connection(guild.id):
                    continue
                if guild.get_member(uid_int) is not None:
                    await voice_manager.enqueue_tts(guild.id, announcement)
        except Exception as error:
            logger.debug("略過搶課語音廣播（course_no=%s）：%s", course_no, error)

    return delivered


async def _send_remaining_change_notice(bot, item: dict, course: dict, previous: int, current: int) -> bool:
    user_id = str(item.get("user_id", "")).strip()
    course_no = str(item.get("course_no", "")).strip().upper()
    course_name = item.get("course_name", "未知課程")
    notify_channel_id = str(item.get("notify_channel_id") or "").strip()
    delta = current - previous
    direction = "增加" if delta > 0 else "減少"
    message = f"🔔 **通知：你追蹤的課程「{course_name} ({course_no})」剩餘人數變動了！目前剩餘 {current} 個，已{direction} {abs(delta)} 個。**"
    embed = create_course_embed(course, title="📣 剩餘人數變動通知")
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="前往選課系統", style=discord.ButtonStyle.link, url=COURSE_SELECTION_URL))

    delivered = False
    if user_id:
        try:
            user = await bot.fetch_user(int(user_id))
            await user.send(message)
            await user.send(embed=embed, view=view)
            delivered = True
        except Exception as error:
            logger.warning("無法私訊使用者 %s: %s", user_id, error)

    if notify_channel_id:
        try:
            channel = bot.get_channel(int(notify_channel_id)) or await bot.fetch_channel(int(notify_channel_id))
            await channel.send(message, embed=embed, view=view)
            delivered = True
        except Exception as error:
            logger.warning("無法通知頻道 %s: %s", notify_channel_id, error)

    return delivered


async def _build_summary(records: list[dict]) -> str:
    lines = ["🌅 **今日追蹤課程摘要**\n"]
    course_cache: dict[str, list[dict]] = {}
    for item in records:
        course_no = str(item.get("course_no", "")).strip().upper()
        if not course_no:
            continue
        if course_no not in course_cache:
            course_cache[course_no] = await fetch_course_data(build_course_payload(course_no=course_no))
        courses = course_cache[course_no]
        course_name = item.get("course_name", "未知課程")
        if not courses:
            lines.append(f"🔹 **{course_name}** ({course_no}) | 查詢失敗\n")
            continue
        seats = seat_info(courses[0])
        cap_str = "不限" if seats.unlimited else str(seats.capacity)
        rem_str = "不限" if seats.unlimited else str(seats.remaining)
        lines.append(f"🔹 **{course_name}** ({course_no}) | {seats.enrolled}/{cap_str} | 剩餘 {rem_str}\n")
    return "".join(lines)


def setup_monitor(bot, supabase):
    """建立並回傳自動監控任務（支援分級輪詢、全域課號去重、抖動與熔斷退避）。"""

    @tasks.loop(seconds=get_monitor_interval_seconds(jitter_ratio=0.0))
    async def monitor_courses():
        global failure_count, consecutive_api_failures
        logger.info("正在自動掃描追蹤清單...")

        records = get_all_tracking_records(supabase)
        if not records:
            monitor_courses.change_interval(seconds=get_monitor_interval_seconds(jitter_ratio=0.1))
            return

        course_cache: dict[str, list[dict]] = {}
        cycle_api_failures = 0
        fetched_count = 0
        for item in records:
            course_no = str(item.get("course_no", "")).strip().upper()
            user_id = str(item.get("user_id", "")).strip()
            if not course_no or not user_id:
                continue
            if str(item.get("notify_enabled", "true")).strip().lower() in {"false", "0", "no", "off"}:
                continue

            if course_no not in course_cache:
                if cycle_api_failures >= CIRCUIT_BREAKER_THRESHOLD:
                    logger.warning("查課 API 單輪連續失敗達 %d 次，觸發熔斷跳過剩餘查詢。", cycle_api_failures)
                    break
                if fetched_count > 0:
                    await asyncio.sleep(random.uniform(0.15, 0.35))
                course_cache[course_no] = await fetch_course_data(build_course_payload(course_no=course_no))
                fetched_count += 1
            courses = course_cache[course_no]
            if not courses:
                failure_count += 1
                cycle_api_failures += 1
                consecutive_api_failures += 1
                if failure_count in {3, 10, 30}:
                    await _notify_admin(bot, f"⚠️ 查課 API 已連續出現查無資料或失敗，累計 {failure_count} 次。")
                continue

            consecutive_api_failures = 0
            cycle_api_failures = 0

            seats = seat_info(courses[0])
            current = seats.enrolled
            maximum = seats.capacity
            remaining = seats.remaining
            threshold = _safe_threshold(item.get("notify_threshold", 1))
            notification_key = (user_id, course_no)

            previous_remaining = last_remaining.get(notification_key)
            if previous_remaining is None:
                last_remaining[notification_key] = remaining
                record_course_snapshot(supabase, course_no, current, maximum, remaining)
            elif remaining != previous_remaining:
                record_course_snapshot(supabase, course_no, current, maximum, remaining)
                delivered = await _send_remaining_change_notice(bot, item, courses[0], previous_remaining, remaining)
                if delivered:
                    last_remaining[notification_key] = remaining

            if remaining >= threshold and notification_key not in notified_records:
                delivered = await _send_vacancy_notice(bot, item, courses[0], remaining)
                if delivered:
                    notified_records.add(notification_key)
                    last_remaining[notification_key] = remaining
                    failure_count = 0
                    if _truthy(item.get("auto_remove", False)):
                        if supabase is not None:
                            # 有名額自動取消追蹤：保留課表上的課（使用者可能正要選它）
                            delete_tracking_record(supabase, user_id, course_no, sync_timetable=False)
                        unregister_tracking_subscription(user_id, course_no)
                        notified_records.discard(notification_key)
                else:
                    failure_count += 1
                    if failure_count in {3, 10, 30}:
                        await _notify_admin(bot, f"⚠️ 課程 {course_no} 有名額，但通知送出失敗，累計 {failure_count} 次。")
            elif remaining < threshold and notification_key in notified_records:
                notified_records.remove(notification_key)
                last_remaining[notification_key] = remaining

        next_interval = get_monitor_interval_seconds(
            consecutive_failures=consecutive_api_failures,
            jitter_ratio=0.15,
        )
        monitor_courses.change_interval(seconds=next_interval)

    @monitor_courses.before_loop
    async def before_monitor():
        await bot.wait_until_ready()

    return monitor_courses


def setup_daily_summary(bot, supabase):
    """建立並回傳每日 08:00 私訊摘要任務。"""

    @tasks.loop(hours=24)
    async def daily_summary():
        records = get_all_tracking_records(supabase)
        by_user: dict[str, list[dict]] = {}
        for item in records:
            user_id = str(item.get("user_id", "")).strip()
            if user_id:
                by_user.setdefault(user_id, []).append(item)

        for user_id, user_records in by_user.items():
            try:
                user = await bot.fetch_user(int(user_id))
                await user.send(await _build_summary(user_records))
            except Exception as error:
                logger.warning("無法傳送每日摘要給使用者 %s: %s", user_id, error)

    @daily_summary.before_loop
    async def before_daily_summary():
        await bot.wait_until_ready()
        await asyncio.sleep(_seconds_until_next_summary())

    return daily_summary
