import logging

from supabase import create_client
from postgrest.exceptions import APIError

from config import get_env_variable

logger = logging.getLogger(__name__)
COLUMN_EXISTENCE_CACHE: dict[str, bool] = {}
TABLE_EXISTENCE_CACHE: dict[str, bool] = {}


def create_supabase_client():
    url = get_env_variable("SUPABASE_URL")
    key = get_env_variable("SUPABASE_KEY")
    return create_client(url, key)


def _supabase_missing_column_error(error: Exception, column_name: str) -> bool:
    payload = error.args[0] if error.args else None
    message = ""
    code = None

    if isinstance(payload, dict):
        message = str(payload.get("message", ""))
        code = payload.get("code")
    else:
        message = str(payload)

    if code in {"PGRST204", "42703"}:
        return True
    if column_name in message and ("Could not find" in message or "does not exist" in message):
        return True
    return False


def _tracking_list_has_column(supabase, column_name: str) -> bool:
    if column_name in COLUMN_EXISTENCE_CACHE:
        return COLUMN_EXISTENCE_CACHE[column_name]

    try:
        supabase.table("tracking_list").select(column_name).limit(1).execute()
        exists = True
    except APIError as error:
        if _supabase_missing_column_error(error, column_name):
            exists = False
            logger.warning("tracking_list 欄位 %s 不存在或 schema cache 未更新。", column_name)
        else:
            raise
    except Exception:
        logger.exception("檢查 tracking_list 欄位 %s 是否存在時發生錯誤", column_name)
        exists = False

    COLUMN_EXISTENCE_CACHE[column_name] = exists
    return exists


has_tracking_list_column = _tracking_list_has_column


def get_tracking_records(supabase):
    try:
        response = supabase.table("tracking_list").select("*").execute()
        return response.data or []
    except Exception as error:
        logger.exception("讀取 Supabase 追蹤清單失敗：%s", error)
        return []


def get_user_tracking_records(supabase, user_id: str):
    try:
        response = supabase.table("tracking_list").select("*").eq("user_id", user_id).execute()
        return response.data or []
    except Exception as error:
        logger.exception("讀取 Supabase 使用者追蹤失敗：%s", error)
        return []


def get_user_chat_courses(supabase, user_id: str, limit: int = 20) -> list[dict]:
    try:
        response = (
            supabase.table("tracking_list")
            .select("*")
            .eq("user_id", user_id)
            .limit(limit + 1)
            .execute()
        )
        return response.data or []
    except Exception:
        logger.exception("讀取聊天用的使用者追蹤課程失敗")
        raise


def get_user_chat_history(supabase, user_id: str, limit: int = 5) -> list[dict]:
    try:
        response = (
            supabase.table("chat_history")
            .select("id,user_message,assistant_message,created_at")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .order("id", desc=True)
            .limit(limit)
            .execute()
        )
        return list(reversed(response.data or []))
    except Exception:
        logger.exception("讀取聊天歷史失敗")
        raise


def save_chat_turn(
    supabase,
    user_id: str,
    user_message: str,
    assistant_message: str,
    keep: int = 5,
) -> None:
    try:
        supabase.table("chat_history").insert(
            {
                "user_id": user_id,
                "user_message": user_message,
                "assistant_message": assistant_message,
            }
        ).execute()

        while True:
            old_turns = (
                supabase.table("chat_history")
                .select("id")
                .eq("user_id", user_id)
                .order("created_at", desc=True)
                .order("id", desc=True)
                .range(keep, keep + 499)
                .execute()
                .data
                or []
            )
            if not old_turns:
                break

            old_ids = [turn["id"] for turn in old_turns]
            supabase.table("chat_history").delete().in_("id", old_ids).execute()
            if len(old_turns) < 500:
                break
    except Exception:
        logger.exception("儲存聊天歷史失敗")
        raise


def delete_user_chat_history(supabase, user_id: str) -> None:
    try:
        supabase.table("chat_history").delete().eq("user_id", user_id).execute()
    except Exception:
        logger.exception("清除聊天歷史失敗")
        raise


def get_tracking_record(supabase, user_id: str, course_no: str):
    try:
        response = (
            supabase.table("tracking_list")
            .select("*")
            .eq("user_id", user_id)
            .eq("course_no", course_no)
            .execute()
        )
        records = response.data or []
        return records[0] if records else None
    except Exception as error:
        logger.exception("讀取單筆追蹤紀錄失敗：%s", error)
        return None


def insert_tracking_record(
    supabase,
    user_id: str,
    course_no: str,
    course_name: str,
    *,
    is_wishlist: bool = False,
    notify_enabled: bool = True,
    note: str = "",
    notify_threshold: int | None = None,
    sync_timetable: bool = True,
) -> bool:
    """新增追蹤紀錄，會將必要欄位寫入 Supabase。

    sync_timetable=True（預設）時，追蹤成功（或紀錄已存在）會同步把課
    加入個人課表（source='tracking'），讓課表能直接用追蹤的課排課。
    """
    try:
        existing = (
            supabase.table("tracking_list")
            .select("user_id,course_no")
            .eq("user_id", user_id)
            .eq("course_no", course_no)
            .execute()
        )
        if existing.data:
            logger.info("追蹤紀錄已存在：user_id=%s course_no=%s", user_id, course_no)
            if sync_timetable:
                _sync_tracking_timetable(user_id, course_no, course_name, tracked=True)
            return False

        data = {
            "user_id": user_id,
            "course_no": course_no,
            "course_name": course_name,
        }

        if is_wishlist and _tracking_list_has_column(supabase, "is_wishlist"):
            data["is_wishlist"] = True
        if not notify_enabled and _tracking_list_has_column(supabase, "notify_enabled"):
            data["notify_enabled"] = False
        if note and _tracking_list_has_column(supabase, "note"):
            data["note"] = note
        if notify_threshold is not None and _tracking_list_has_column(supabase, "notify_threshold"):
            data["notify_threshold"] = max(1, int(notify_threshold))

        result = supabase.table("tracking_list").insert(data).execute()
        inserted = bool(result.data)
        if inserted and sync_timetable:
            _sync_tracking_timetable(user_id, course_no, course_name, tracked=True)
        return inserted
    except Exception as error:
        logger.exception("新增追蹤紀錄失敗：%s", error)
        return False


def _sync_tracking_timetable(user_id: str, course_no: str, course_name: str, *, tracked: bool) -> None:
    """把追蹤狀態同步到個人課表；失敗不影響追蹤操作本身。"""
    try:
        from timetable_service import sync_tracking_to_timetable

        sync_tracking_to_timetable(user_id, course_no, course_name, tracked=tracked)
    except Exception as error:
        logger.exception("追蹤同步課表失敗：%s", error)


def delete_tracking_record(supabase, user_id: str, course_no: str, *, sync_timetable: bool = True) -> bool:
    """刪除追蹤紀錄；sync_timetable=True（預設）時同步移出課表中追蹤來源的課。

    監控有名額自動取消追蹤（auto_remove）應傳 sync_timetable=False，
    避免使用者剛選到課、課表上的課卻被拿掉。
    """
    try:
        result = supabase.table("tracking_list").delete().eq("user_id", user_id).eq("course_no", course_no).execute()
        deleted = bool(result.data)
        if deleted and sync_timetable:
            _sync_tracking_timetable(user_id, course_no, "", tracked=False)
        return deleted
    except Exception as error:
        logger.exception("刪除追蹤紀錄失敗：%s", error)
        return False


def update_tracking_fields(supabase, user_id: str, course_no: str, fields: dict) -> bool:
    filtered_fields = {
        name: value
        for name, value in fields.items()
        if _tracking_list_has_column(supabase, name)
    }

    if not filtered_fields:
        logger.warning(
            "更新追蹤欄位失敗：提供的欄位 %s 在 tracking_list 中不存在。",
            list(fields),
        )
        return False

    try:
        result = (
            supabase.table("tracking_list")
            .update(filtered_fields)
            .eq("user_id", user_id)
            .eq("course_no", course_no)
            .execute()
        )
        return bool(result.data)
    except Exception as error:
        logger.exception("更新追蹤欄位失敗：%s", error)
        return False


def get_tracking_stats(supabase) -> dict:
    records = get_tracking_records(supabase)
    return {
        "records": len(records),
        "users": len({item.get("user_id") for item in records if item.get("user_id")}),
        "courses": len({item.get("course_no") for item in records if item.get("course_no")}),
    }


def get_course_tracker_counts(supabase, course_nos: list[str] | None = None) -> dict[str, int]:
    """統計各課號目前有多少不重複使用者追蹤（競爭熱度指標）。"""
    try:
        query = supabase.table("tracking_list").select("user_id,course_no")
        if course_nos:
            normalized = sorted({str(c).strip().upper() for c in course_nos if str(c).strip()})
            if not normalized:
                return {}
            query = query.in_("course_no", normalized)
        response = query.execute()
        rows = response.data or []
    except Exception as error:
        logger.warning("統計課程追蹤人數失敗：%s", error)
        return {}

    users_by_course: dict[str, set[str]] = {}
    for row in rows:
        course_no = str(row.get("course_no") or "").strip().upper()
        user_id = str(row.get("user_id") or "").strip()
        if course_no and user_id:
            users_by_course.setdefault(course_no, set()).add(user_id)
    return {course_no: len(users) for course_no, users in users_by_course.items()}


def _has_table(supabase, table_name: str) -> bool:
    if table_name in TABLE_EXISTENCE_CACHE:
        return TABLE_EXISTENCE_CACHE[table_name]
    try:
        supabase.table(table_name).select("*").limit(1).execute()
        exists = True
    except APIError as error:
        message = str(error)
        if "PGRST205" in message or "42P01" in message or "Could not find the table" in message or "does not exist" in message:
            exists = False
            logger.info("可選資料表 %s 尚未建立，略過相關紀錄功能。", table_name)
        else:
            logger.warning("檢查資料表 %s 失敗：%s", table_name, error)
            exists = False
    except Exception:
        exists = False
    TABLE_EXISTENCE_CACHE[table_name] = exists
    return exists


def record_course_snapshot(
    supabase,
    course_no: str,
    enrolled: int,
    capacity: int,
    remaining: int,
) -> bool:
    """若已建立可選資料表 course_snapshots，寫入一筆名額變動紀錄。"""
    if not _has_table(supabase, "course_snapshots"):
        return False
    try:
        result = (
            supabase.table("course_snapshots")
            .insert(
                {
                    "course_no": str(course_no).strip().upper(),
                    "enrolled": int(enrolled),
                    "capacity": int(capacity),
                    "remaining": int(remaining),
                }
            )
            .execute()
        )
        return bool(result.data)
    except Exception as error:
        logger.warning("寫入 course_snapshots 失敗：%s", error)
        return False


def get_recent_course_snapshots(supabase, course_no: str, limit: int = 8) -> list[dict]:
    """讀取某門課近期的名額變動紀錄（若資料表未建立則回傳空清單）。"""
    if not _has_table(supabase, "course_snapshots"):
        return []
    try:
        response = (
            supabase.table("course_snapshots")
            .select("course_no,enrolled,capacity,remaining,recorded_at")
            .eq("course_no", str(course_no).strip().upper())
            .order("recorded_at", desc=True)
            .limit(limit)
            .execute()
        )
        return response.data or []
    except Exception as error:
        logger.warning("讀取 course_snapshots 失敗：%s", error)
        return []


def check_supabase_connection(supabase) -> bool:
    try:
        supabase.table("tracking_list").select("user_id").limit(1).execute()
        return True
    except Exception as error:
        logger.exception("Supabase 健康檢查失敗：%s", error)
        return False
