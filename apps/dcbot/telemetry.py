"""輕量級產品事件追蹤與問題回報模組（失敗不影響主流程）。"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

EVENTS_TABLE = "bot_events"
_LOCK = threading.RLock()
_RECENT_EVENTS: deque[dict[str, Any]] = deque(maxlen=200)
_SUPABASE_CLIENT = None


def configure_telemetry_supabase(supabase) -> None:
    global _SUPABASE_CLIENT
    with _LOCK:
        _SUPABASE_CLIENT = supabase


def get_recent_events(limit: int = 50) -> list[dict[str, Any]]:
    with _LOCK:
        items = list(_RECENT_EVENTS)
    return items[-max(1, int(limit)) :]


def clear_recent_events() -> None:
    with _LOCK:
        _RECENT_EVENTS.clear()


def record_event(
    user_id: int | str,
    event: str,
    metadata: dict[str, Any] | None = None,
    *,
    supabase=None,
) -> dict[str, Any]:
    """記錄產品關鍵漏斗事件（如 search_course、render_timetable、issue_report）。"""
    entry = {
        "user_id": str(user_id or "").strip(),
        "event": str(event or "").strip(),
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "metadata": dict(metadata or {}),
    }
    with _LOCK:
        _RECENT_EVENTS.append(entry)
        sb = supabase if supabase is not None else _SUPABASE_CLIENT

    logger.info(
        "[telemetry] event=%s user=%s meta=%s",
        entry["event"],
        entry["user_id"],
        entry["metadata"],
    )

    if sb is not None:
        try:
            sb.table(EVENTS_TABLE).insert(entry).execute()
        except Exception:
            logger.debug("寫入 Supabase %s 失敗（可忽略）", EVENTS_TABLE, exc_info=True)

    return entry


def submit_issue_report(
    user_id: int | str,
    user_name: str,
    category: str,
    detail: str,
    *,
    supabase=None,
) -> dict[str, Any]:
    """儲存使用者透過 /help 回報的問題或功能許願。"""
    return record_event(
        user_id,
        "issue_report",
        {
            "user_name": str(user_name or "").strip()[:64],
            "category": str(category or "其他").strip()[:32],
            "detail": str(detail or "").strip()[:1000],
        },
        supabase=supabase,
    )
