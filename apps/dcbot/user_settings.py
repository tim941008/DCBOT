"""使用者個人學籍與查課偏好設定模組（Supabase public.user_settings 雲端同步 + In-Memory / SQLite 保底）。"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Iterator
import unicodedata

from config import COURSE_SEMESTER, ROOT_DIR

logger = logging.getLogger(__name__)

USER_SETTINGS_TABLE = "user_settings"
DEFAULT_DB_PATH = ROOT_DIR / "data" / "bot.db"
_UNSET = object()
_TWO_DIGIT_RE = re.compile(r"^\d{2}$")
_SEMESTER_RE = re.compile(r"^\d{3}[12]$")

_LOCK = threading.RLock()
_SUPABASE_CLIENT = None
_SUPABASE_CHECKED = False
_IN_MEMORY_STORE: dict[str, dict[str, Any]] = {}


def configure_supabase(supabase) -> None:
    """設定全域共用的 Supabase Client（與 bot.py / database.py 複用同一個連線）。"""
    global _SUPABASE_CLIENT, _SUPABASE_CHECKED
    with _LOCK:
        _SUPABASE_CLIENT = supabase
        _SUPABASE_CHECKED = True


def reset_in_memory_store() -> None:
    """清除離線 In-Memory Store（主要供單元測試使用）。"""
    with _LOCK:
        _IN_MEMORY_STORE.clear()


def _try_create_supabase_client():
    if not (os.getenv("SUPABASE_URL") and os.getenv("SUPABASE_KEY")):
        return None
    try:
        from database import create_supabase_client

        return create_supabase_client()
    except Exception as exc:
        logger.warning("初始化 Supabase 客戶端失敗，user_settings 將回退為記憶體內儲存：%s", exc)
        return None


def _get_supabase(supabase=None):
    global _SUPABASE_CLIENT, _SUPABASE_CHECKED
    if supabase is not None:
        return supabase
    with _LOCK:
        if _SUPABASE_CLIENT is None and not _SUPABASE_CHECKED:
            _SUPABASE_CLIENT = _try_create_supabase_client()
            _SUPABASE_CHECKED = True
        return _SUPABASE_CLIENT


def validate_student_id_suffix(value: str | None) -> str:
    """驗證學號後兩碼：允許空字串（未設定），若有填寫必須為 2 位數字字串（如 '08'）。"""
    if value is None:
        return ""
    norm = unicodedata.normalize("NFKC", str(value)).strip()
    if not norm:
        return ""
    if not _TWO_DIGIT_RE.fullmatch(norm):
        raise ValueError("學號後兩碼必須為 2 位數字（例如 08）。")
    return norm


def validate_semester(value: str | None) -> str:
    """驗證學年度／學期代碼：允許空字串（使用系統預設），若有填寫必須為 4 碼（如 '1151'、'1142'）。"""
    if value is None:
        return ""
    norm = unicodedata.normalize("NFKC", str(value)).strip()
    if not norm:
        return ""
    compact = re.sub(r"[\s\-_/]+", "", norm)
    if not _SEMESTER_RE.fullmatch(compact):
        raise ValueError("學年度／學期必須為 4 碼數字，前 3 碼為學年度、第 4 碼為 1 或 2（例如 1151、1142）。")
    return compact


def get_effective_semester(settings: dict[str, Any] | None, fallback: str = COURSE_SEMESTER) -> str:
    """取得使用者設定的有效學年度／學期，未設定時回退至系統預設。"""
    saved = str((settings or {}).get("semester") or "").strip()
    return saved or str(fallback or COURSE_SEMESTER).strip()


TIMETABLE_THEMES: tuple[str, ...] = ("dark", "light", "mono", "morandi", "sakura")
_THEME_ALIASES = {
    "dark": "dark", "midnight": "dark", "深色": "dark", "暗色": "dark",
    "light": "light", "cream": "light", "淺色": "light", "亮色": "light",
    "奶油白": "light", "米白": "light",
    "mono": "mono", "minimal": "mono", "極簡": "mono", "黑白": "mono",
    "morandi": "morandi", "莫蘭迪": "morandi",
    "sakura": "sakura", "櫻花": "sakura", "櫻花粉": "sakura", "粉色": "sakura",
}


def validate_timetable_theme(value: str | None) -> str:
    """驗證課表主題設定：正規化為 dark/light/mono/morandi/sakura 之一。"""
    if value is None:
        return "dark"
    norm = unicodedata.normalize("NFKC", str(value)).strip().lower()
    if not norm:
        return "dark"
    theme = _THEME_ALIASES.get(norm)
    if theme is None:
        raise ValueError(
            "課表主題僅支援 dark（深色）、light（奶油白）、mono（極簡黑白）、"
            "morandi（莫蘭迪）或 sakura（櫻花粉）。"
        )
    return theme


def get_effective_timetable_theme(settings: dict[str, Any] | None, fallback: str = "dark") -> str:
    """取得使用者設定的有效課表主題，未設定或無法辨識時回退。"""
    raw = str((settings or {}).get("timetable_theme") or "").strip().lower()
    theme = _THEME_ALIASES.get(raw)
    if theme is not None:
        return theme
    return _THEME_ALIASES.get(str(fallback).strip().lower(), "dark")


VALID_DAILY_PUSH_TIMES = ("", "07:00", "07:30", "08:00")


def validate_daily_push_time(value: str | None) -> str:
    """驗證早安課表私訊時間：允許空字串（關閉）或 07:00 / 07:30 / 08:00。"""
    if value is None:
        return ""
    norm = unicodedata.normalize("NFKC", str(value)).strip()
    if not norm or norm in {"關閉", "off", "none", "0"}:
        return ""
    if norm not in VALID_DAILY_PUSH_TIMES:
        raise ValueError("早安課表推播時間僅支援 07:00、07:30、08:00 或留空關閉。")
    return norm


@contextmanager
def _connect_sqlite(db_path: Path | str) -> Iterator[sqlite3.Connection]:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id TEXT PRIMARY KEY,
                edu_code TEXT NOT NULL DEFAULT '',
                dept_label TEXT NOT NULL DEFAULT '',
                open_class TEXT NOT NULL DEFAULT '',
                student_id_suffix TEXT NOT NULL DEFAULT '',
                grade TEXT NOT NULL DEFAULT '',
                semester TEXT NOT NULL DEFAULT '',
                timetable_theme TEXT NOT NULL DEFAULT 'dark',
                daily_push_time TEXT NOT NULL DEFAULT '',
                dm_blocked INTEGER NOT NULL DEFAULT 0,
                exclude_external INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        cols = {r[1] for r in conn.execute("PRAGMA table_info(user_settings)").fetchall()}
        if "semester" not in cols:
            conn.execute("ALTER TABLE user_settings ADD COLUMN semester TEXT NOT NULL DEFAULT ''")
        if "timetable_theme" not in cols:
            conn.execute("ALTER TABLE user_settings ADD COLUMN timetable_theme TEXT NOT NULL DEFAULT 'dark'")
        if "daily_push_time" not in cols:
            conn.execute("ALTER TABLE user_settings ADD COLUMN daily_push_time TEXT NOT NULL DEFAULT ''")
        if "dm_blocked" not in cols:
            conn.execute("ALTER TABLE user_settings ADD COLUMN dm_blocked INTEGER NOT NULL DEFAULT 0")
        conn.commit()
        yield conn
    finally:
        conn.close()


def _normalize_record(row: Any) -> dict[str, Any]:
    keys = row.keys()
    semester_val = row["semester"] if "semester" in keys else ""
    theme_raw = row["timetable_theme"] if "timetable_theme" in keys else "dark"
    theme_val = "light" if str(theme_raw or "").strip().lower() == "light" else "dark"
    push_val = str(row["daily_push_time"] or "") if "daily_push_time" in keys else ""
    dm_blocked_val = bool(row["dm_blocked"]) if "dm_blocked" in keys else False
    return {
        "user_id": str(row["user_id"]),
        "edu_code": str(row["edu_code"] or ""),
        "dept_label": str(row["dept_label"] or ""),
        "open_class": str(row["open_class"] or ""),
        "student_id_suffix": str(row["student_id_suffix"] or ""),
        "grade": str(row["grade"] or ""),
        "semester": str(semester_val or ""),
        "timetable_theme": theme_val,
        "daily_push_time": push_val,
        "dm_blocked": dm_blocked_val,
        "exclude_external": bool(row["exclude_external"]),
        "updated_at": str(row["updated_at"] or ""),
    }


def get_user_settings(
    user_id: int | str,
    *,
    db_path: Path | str | None = None,
    supabase=None,
) -> dict[str, Any] | None:
    """讀取指定使用者的個人設定；若尚未設定則回傳 None。

    儲存模式優先序：
    1. 明確傳入 `db_path`：使用本機 SQLite（向下相容離線檔案測試）。
    2. 傳入 `supabase` 或已設定 Supabase 環境變數：讀取 Supabase `public.user_settings`。
    3. 其餘情況：讀取 In-Memory Store。
    """
    uid = str(user_id or "").strip()
    if not uid:
        return None

    if db_path is not None:
        with _connect_sqlite(db_path) as conn:
            row = conn.execute(
                "SELECT * FROM user_settings WHERE user_id = ?",
                (uid,),
            ).fetchone()
        return _normalize_record(row) if row is not None else None

    sb = _get_supabase(supabase)
    if sb is not None:
        try:
            resp = sb.table(USER_SETTINGS_TABLE).select("*").eq("user_id", uid).execute()
            rows = resp.data or []
            return _normalize_record(rows[0]) if rows else None
        except Exception:
            logger.exception("讀取 Supabase user_settings 失敗（user_id=%s）", uid)
            return None

    with _LOCK:
        entry = _IN_MEMORY_STORE.get(uid)
        return dict(entry) if entry is not None else None


def upsert_user_settings(
    user_id: int | str,
    *,
    edu_code: Any = _UNSET,
    dept_label: Any = _UNSET,
    open_class: Any = _UNSET,
    student_id_suffix: Any = _UNSET,
    grade: Any = _UNSET,
    semester: Any = _UNSET,
    timetable_theme: Any = _UNSET,
    daily_push_time: Any = _UNSET,
    dm_blocked: Any = _UNSET,
    exclude_external: Any = _UNSET,
    db_path: Path | str | None = None,
    supabase=None,
) -> dict[str, Any]:
    """新增或部分合併更新使用者的個人設定，並驗證 student_id_suffix 格式。"""
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id 不可為空。")

    existing = get_user_settings(uid, db_path=db_path, supabase=supabase) or {
        "user_id": uid,
        "edu_code": "",
        "dept_label": "",
        "open_class": "",
        "student_id_suffix": "",
        "grade": "",
        "semester": "",
        "timetable_theme": "dark",
        "daily_push_time": "",
        "dm_blocked": False,
        "exclude_external": False,
        "updated_at": "",
    }

    final_edu_code = existing["edu_code"] if edu_code is _UNSET else str(edu_code or "").strip()
    final_dept_label = existing["dept_label"] if dept_label is _UNSET else str(dept_label or "").strip()
    if open_class is _UNSET:
        final_open_class = existing["open_class"]
    else:
        raw_class = str(open_class or "").strip()
        final_open_class = "" if raw_class in {"不分班", "無", "none", "None"} else raw_class

    if student_id_suffix is _UNSET:
        final_suffix = existing["student_id_suffix"]
    else:
        final_suffix = validate_student_id_suffix(student_id_suffix)

    final_grade = existing["grade"] if grade is _UNSET else unicodedata.normalize("NFKC", str(grade or "")).strip()
    if semester is _UNSET:
        final_semester = existing.get("semester", "")
    else:
        final_semester = validate_semester(semester)
    if timetable_theme is _UNSET:
        final_theme = get_effective_timetable_theme(existing)
    else:
        final_theme = validate_timetable_theme(timetable_theme)
    if daily_push_time is _UNSET:
        final_push_time = str(existing.get("daily_push_time") or "")
    else:
        final_push_time = validate_daily_push_time(daily_push_time)
    final_dm_blocked = (
        bool(existing.get("dm_blocked", False))
        if dm_blocked is _UNSET
        else bool(dm_blocked)
    )
    final_exclude_external = (
        existing["exclude_external"]
        if exclude_external is _UNSET
        else bool(exclude_external)
    )
    updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    record = {
        "user_id": uid,
        "edu_code": final_edu_code,
        "dept_label": final_dept_label,
        "open_class": final_open_class,
        "student_id_suffix": final_suffix,
        "grade": final_grade,
        "semester": final_semester,
        "timetable_theme": final_theme,
        "daily_push_time": final_push_time,
        "dm_blocked": final_dm_blocked,
        "exclude_external": final_exclude_external,
        "updated_at": updated_at,
    }

    if db_path is not None:
        with _connect_sqlite(db_path) as conn:
            conn.execute(
                """
                INSERT INTO user_settings (
                    user_id, edu_code, dept_label, open_class,
                    student_id_suffix, grade, semester, timetable_theme,
                    daily_push_time, dm_blocked, exclude_external, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    edu_code = excluded.edu_code,
                    dept_label = excluded.dept_label,
                    open_class = excluded.open_class,
                    student_id_suffix = excluded.student_id_suffix,
                    grade = excluded.grade,
                    semester = excluded.semester,
                    timetable_theme = excluded.timetable_theme,
                    daily_push_time = excluded.daily_push_time,
                    dm_blocked = excluded.dm_blocked,
                    exclude_external = excluded.exclude_external,
                    updated_at = excluded.updated_at
                """,
                (
                    uid,
                    final_edu_code,
                    final_dept_label,
                    final_open_class,
                    final_suffix,
                    final_grade,
                    final_semester,
                    final_theme,
                    final_push_time,
                    1 if final_dm_blocked else 0,
                    1 if final_exclude_external else 0,
                    updated_at,
                ),
            )
            conn.commit()
        return record

    sb = _get_supabase(supabase)
    if sb is not None:
        sb.table(USER_SETTINGS_TABLE).upsert(record, on_conflict="user_id").execute()
        return record

    with _LOCK:
        _IN_MEMORY_STORE[uid] = dict(record)
    return record


def delete_user_settings(
    user_id: int | str,
    *,
    db_path: Path | str | None = None,
    supabase=None,
) -> bool:
    """刪除指定使用者的個人設定，回傳是否有刪除到紀錄。"""
    uid = str(user_id or "").strip()
    if not uid:
        return False

    if db_path is not None:
        with _connect_sqlite(db_path) as conn:
            cur = conn.execute("DELETE FROM user_settings WHERE user_id = ?", (uid,))
            conn.commit()
            return cur.rowcount > 0

    sb = _get_supabase(supabase)
    if sb is not None:
        try:
            resp = sb.table(USER_SETTINGS_TABLE).delete().eq("user_id", uid).execute()
            return bool(resp.data)
        except Exception:
            logger.exception("刪除 Supabase user_settings 失敗（user_id=%s）", uid)
            return False

    with _LOCK:
        return _IN_MEMORY_STORE.pop(uid, None) is not None


def list_morning_push_subscribers(
    *,
    db_path: Path | str | None = None,
    supabase=None,
) -> list[dict[str, Any]]:
    """列出所有已開啟早安課表推播且未被標記封鎖私訊的使用者設定。"""
    if db_path is not None:
        with _connect_sqlite(db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM user_settings WHERE daily_push_time != '' AND dm_blocked = 0"
            ).fetchall()
        return [_normalize_record(r) for r in rows]

    sb = _get_supabase(supabase)
    if sb is not None:
        try:
            resp = sb.table(USER_SETTINGS_TABLE).select("*").neq("daily_push_time", "").eq("dm_blocked", False).execute()
            return [_normalize_record(r) for r in (resp.data or [])]
        except Exception:
            logger.debug("讀取 Supabase 早安課表推播名單失敗", exc_info=True)
            return []

    with _LOCK:
        return [
            dict(entry)
            for entry in _IN_MEMORY_STORE.values()
            if entry.get("daily_push_time") and not entry.get("dm_blocked")
        ]
