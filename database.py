import logging

from supabase import create_client
from postgrest.exceptions import APIError

from config import get_env_variable

logger = logging.getLogger(__name__)
COLUMN_EXISTENCE_CACHE: dict[str, bool] = {}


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
) -> bool:
    """新增追蹤紀錄，會將必要欄位寫入 Supabase。"""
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

        result = supabase.table("tracking_list").insert(data).execute()
        return bool(result.data)
    except Exception as error:
        logger.exception("新增追蹤紀錄失敗：%s", error)
        return False


def delete_tracking_record(supabase, user_id: str, course_no: str) -> bool:
    try:
        result = supabase.table("tracking_list").delete().eq("user_id", user_id).eq("course_no", course_no).execute()
        return bool(result.data)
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


def check_supabase_connection(supabase) -> bool:
    try:
        supabase.table("tracking_list").select("user_id").limit(1).execute()
        return True
    except Exception as error:
        logger.exception("Supabase 健康檢查失敗：%s", error)
        return False
