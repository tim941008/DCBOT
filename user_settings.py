"""SQLite 使用者個人學籍與查課偏好設定模組（預設存於 data/bot.db）。"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
from typing import Any, Iterator
import unicodedata

from config import ROOT_DIR

DEFAULT_DB_PATH = ROOT_DIR / "data" / "bot.db"
_UNSET = object()
_TWO_DIGIT_RE = re.compile(r"^\d{2}$")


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


def _resolve_db_path(db_path: Path | str | None = None) -> Path:
    return Path(db_path) if db_path is not None else DEFAULT_DB_PATH


@contextmanager
def _connect(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    path = _resolve_db_path(db_path)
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
                exclude_external INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.commit()
        yield conn
    finally:
        conn.close()


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "user_id": str(row["user_id"]),
        "edu_code": str(row["edu_code"] or ""),
        "dept_label": str(row["dept_label"] or ""),
        "open_class": str(row["open_class"] or ""),
        "student_id_suffix": str(row["student_id_suffix"] or ""),
        "grade": str(row["grade"] or ""),
        "exclude_external": bool(row["exclude_external"]),
        "updated_at": str(row["updated_at"] or ""),
    }


def get_user_settings(
    user_id: int | str,
    *,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """讀取指定使用者的個人設定；若尚未設定則回傳 None。"""
    uid = str(user_id or "").strip()
    if not uid:
        return None
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM user_settings WHERE user_id = ?",
            (uid,),
        ).fetchone()
    return _row_to_dict(row) if row is not None else None


def upsert_user_settings(
    user_id: int | str,
    *,
    edu_code: Any = _UNSET,
    dept_label: Any = _UNSET,
    open_class: Any = _UNSET,
    student_id_suffix: Any = _UNSET,
    grade: Any = _UNSET,
    exclude_external: Any = _UNSET,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """新增或部分更新使用者的個人設定，並驗證 student_id_suffix 格式。"""
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id 不可為空。")

    existing = get_user_settings(uid, db_path=db_path) or {
        "user_id": uid,
        "edu_code": "",
        "dept_label": "",
        "open_class": "",
        "student_id_suffix": "",
        "grade": "",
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
    final_exclude_external = (
        existing["exclude_external"]
        if exclude_external is _UNSET
        else bool(exclude_external)
    )
    updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO user_settings (
                user_id, edu_code, dept_label, open_class,
                student_id_suffix, grade, exclude_external, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                edu_code = excluded.edu_code,
                dept_label = excluded.dept_label,
                open_class = excluded.open_class,
                student_id_suffix = excluded.student_id_suffix,
                grade = excluded.grade,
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
                1 if final_exclude_external else 0,
                updated_at,
            ),
        )
        conn.commit()

    return {
        "user_id": uid,
        "edu_code": final_edu_code,
        "dept_label": final_dept_label,
        "open_class": final_open_class,
        "student_id_suffix": final_suffix,
        "grade": final_grade,
        "exclude_external": final_exclude_external,
        "updated_at": updated_at,
    }


def delete_user_settings(
    user_id: int | str,
    *,
    db_path: Path | str | None = None,
) -> bool:
    """刪除指定使用者的個人設定，回傳是否有刪除到紀錄。"""
    uid = str(user_id or "").strip()
    if not uid:
        return False
    with _connect(db_path) as conn:
        cur = conn.execute("DELETE FROM user_settings WHERE user_id = ?", (uid,))
        conn.commit()
        return cur.rowcount > 0
