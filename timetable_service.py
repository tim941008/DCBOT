"""個人課表持久化存取與跨校（臺科大 / 台大 / 師大）實際分鐘區間衝堂引擎。"""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from config import ROOT_DIR
from filter_utils import parse_time_slots, slot_code

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 本校與外校節次對照表（分鐘數：小時 * 60 + 分鐘）
# ---------------------------------------------------------------------------

_COMMON_DAYTIME_MINUTES: dict[str, tuple[int, int]] = {
    "1": (8 * 60 + 10, 9 * 60 + 0),     # 08:10-09:00
    "2": (9 * 60 + 10, 10 * 60 + 0),    # 09:10-10:00
    "3": (10 * 60 + 20, 11 * 60 + 10),  # 10:20-11:10
    "4": (11 * 60 + 20, 12 * 60 + 10),  # 11:20-12:10
    "5": (12 * 60 + 20, 13 * 60 + 10),  # 12:20-13:10
    "6": (13 * 60 + 20, 14 * 60 + 10),  # 13:20-14:10
    "7": (14 * 60 + 20, 15 * 60 + 10),  # 14:20-15:10
    "8": (15 * 60 + 30, 16 * 60 + 20),  # 15:30-16:20
    "9": (16 * 60 + 30, 17 * 60 + 20),  # 16:30-17:20
    "10": (17 * 60 + 30, 18 * 60 + 20), # 17:30-18:20
}

_NTUST_EVENING_MINUTES: dict[str, tuple[int, int]] = {
    "A": (18 * 60 + 25, 19 * 60 + 15),  # 18:25-19:15
    "B": (19 * 60 + 20, 20 * 60 + 10),  # 19:20-20:10
    "C": (20 * 60 + 15, 21 * 60 + 5),   # 20:15-21:05
    "D": (21 * 60 + 10, 22 * 60 + 0),   # 21:10-22:00
}

_NTNU_EVENING_MINUTES: dict[str, tuple[int, int]] = {
    "A": (18 * 60 + 40, 19 * 60 + 30),  # 18:40-19:30
    "B": (19 * 60 + 35, 20 * 60 + 25),  # 19:35-20:25
    "C": (20 * 60 + 30, 21 * 60 + 20),  # 20:30-21:20
    "D": (21 * 60 + 25, 22 * 60 + 15),  # 21:25-22:15
}

_PERIOD_ZERO: dict[str, tuple[int, int]] = {
    "0": (7 * 60 + 10, 8 * 60 + 0),     # 07:10-08:00
}

SCHOOL_PERIOD_MINUTES: dict[str, dict[str, tuple[int, int]]] = {
    "NTUST": {**_COMMON_DAYTIME_MINUTES, **_NTUST_EVENING_MINUTES},
    "NTU": {**_PERIOD_ZERO, **_COMMON_DAYTIME_MINUTES, **_NTUST_EVENING_MINUTES},
    "NTNU": {**_PERIOD_ZERO, **_COMMON_DAYTIME_MINUTES, **_NTNU_EVENING_MINUTES},
}


def detect_school(course_no: str) -> str:
    """依課號前綴辨識開課學校：3T 為台大、3N 為師大、其餘為臺科大。"""
    normalized = str(course_no or "").strip().upper()
    if normalized.startswith("3T"):
        return "NTU"
    if normalized.startswith("3N"):
        return "NTNU"
    return "NTUST"


def format_minutes(minutes: int) -> str:
    """將分鐘數轉為 HH:MM 字串（例如 490 -> '08:10'）。"""
    hours, mins = divmod(int(minutes), 60)
    return f"{hours:02d}:{mins:02d}"


@dataclass(frozen=True)
class TimeInterval:
    day: str
    start_min: int
    end_min: int
    slot: str
    school: str


def _resolve_school(school: str | None, course_no: str = "") -> str:
    if school:
        candidate = str(school).strip().upper()
        if candidate in SCHOOL_PERIOD_MINUTES:
            return candidate
    return detect_school(course_no)


def node_to_intervals(
    node: str,
    school: str | None = None,
    course_no: str = "",
) -> list[TimeInterval]:
    """將節次字串（如 'M3,M4'、'W10,WA'）依學校節次表轉為實際分鐘區間清單。"""
    if not node:
        return []
    resolved_school = _resolve_school(school, course_no)
    period_table = SCHOOL_PERIOD_MINUTES[resolved_school]

    intervals: list[TimeInterval] = []
    for day, period in parse_time_slots(str(node)):
        span = period_table.get(period)
        if span is None:
            continue
        start_min, end_min = span
        intervals.append(
            TimeInterval(
                day=day,
                start_min=start_min,
                end_min=end_min,
                slot=slot_code(day, period),
                school=resolved_school,
            )
        )
    return intervals


def intervals_overlap(
    a: TimeInterval,
    b: TimeInterval,
    buffer_minutes: int = 0,
) -> bool:
    """判斷兩個時間區間是否重疊（或間隔小於 buffer_minutes 分鐘）。"""
    if a.day != b.day:
        return False
    buf = max(0, int(buffer_minutes))
    return a.start_min < b.end_min + buf and b.start_min < a.end_min + buf


# ---------------------------------------------------------------------------
# 課程資料標準化與跨校衝堂偵測
# ---------------------------------------------------------------------------

def _pick_first_str(course: dict, keys: tuple[str, ...]) -> str:
    for key in keys:
        value = course.get(key)
        if value is not None and str(value).strip() != "":
            return str(value).strip()
    return ""


def normalize_course(course: dict) -> dict:
    """將 API 課程資料或已儲存課程標準化為統一欄位格式。"""
    if not isinstance(course, dict):
        return {
            "course_no": "",
            "course_name": "",
            "node": "",
            "room": "",
            "teacher": "",
            "credit": "",
            "school": "NTUST",
        }

    course_no = _pick_first_str(course, ("course_no", "CourseNo")).upper()
    course_name = _pick_first_str(course, ("course_name", "CourseName"))
    node = _pick_first_str(course, ("node", "Node"))
    room = _pick_first_str(course, ("room", "ClassRoomNo", "Room"))
    teacher = _pick_first_str(course, ("teacher", "CourseTeacher", "Teacher"))
    credit = _pick_first_str(course, ("credit", "CreditPoint", "Credit"))
    school = _resolve_school(course.get("school") or course.get("School"), course_no)

    result = {
        "course_no": course_no,
        "course_name": course_name,
        "node": node,
        "room": room,
        "teacher": teacher,
        "credit": credit,
        "school": school,
    }
    source = _pick_first_str(course, ("source", "Source")).lower()
    if source:
        result["source"] = source
    return result


def _course_intervals(course: dict) -> list[TimeInterval]:
    norm = normalize_course(course)
    return node_to_intervals(norm["node"], school=norm["school"], course_no=norm["course_no"])


def find_course_conflicts(
    timetable_courses: list[dict],
    candidate_course: dict,
    buffer_minutes: int = 0,
) -> list[dict]:
    """比對候選課程與個人課表中的所有跨校時間衝突，回傳衝突詳情清單。"""
    cand_norm = normalize_course(candidate_course)
    cand_intervals = node_to_intervals(
        cand_norm["node"],
        school=cand_norm["school"],
        course_no=cand_norm["course_no"],
    )
    if not cand_intervals or not timetable_courses:
        return []

    conflicts: list[dict] = []
    for existing_raw in timetable_courses:
        existing = normalize_course(existing_raw)
        existing_intervals = node_to_intervals(
            existing["node"],
            school=existing["school"],
            course_no=existing["course_no"],
        )
        if not existing_intervals:
            continue

        overlaps: list[dict] = []
        for ex_iv in existing_intervals:
            for cand_iv in cand_intervals:
                if intervals_overlap(ex_iv, cand_iv, buffer_minutes=buffer_minutes):
                    overlaps.append(
                        {
                            "day": ex_iv.day,
                            "existing_slot": ex_iv.slot,
                            "existing_time": f"{format_minutes(ex_iv.start_min)}-{format_minutes(ex_iv.end_min)}",
                            "existing_interval": ex_iv,
                            "candidate_slot": cand_iv.slot,
                            "candidate_time": f"{format_minutes(cand_iv.start_min)}-{format_minutes(cand_iv.end_min)}",
                            "candidate_interval": cand_iv,
                        }
                    )
        if overlaps:
            conflicts.append(
                {
                    "course": existing,
                    "course_no": existing["course_no"],
                    "course_name": existing["course_name"],
                    "school": existing["school"],
                    "overlaps": overlaps,
                }
            )
    return conflicts


def has_course_conflict(
    timetable_courses: list[dict],
    candidate_course: dict,
    buffer_minutes: int = 0,
) -> bool:
    """檢查候選課程是否與個人課表任一課程衝堂。"""
    return bool(
        find_course_conflicts(
            timetable_courses,
            candidate_course,
            buffer_minutes=buffer_minutes,
        )
    )


def filter_non_conflicting_courses(
    candidate_courses: list[dict],
    timetable_courses: list[dict],
    buffer_minutes: int = 0,
) -> list[dict]:
    """從候選課程清單中過濾掉與個人課表衝堂的課程（保留原物件與順序）。"""
    if not candidate_courses:
        return []
    if not timetable_courses:
        return list(candidate_courses)

    occupied: list[TimeInterval] = []
    for existing in timetable_courses:
        occupied.extend(_course_intervals(existing))
    if not occupied:
        return list(candidate_courses)

    result: list[dict] = []
    for candidate in candidate_courses:
        cand_intervals = _course_intervals(candidate)
        if not cand_intervals:
            result.append(candidate)
            continue
        conflicted = any(
            intervals_overlap(ex_iv, cand_iv, buffer_minutes=buffer_minutes)
            for ex_iv in occupied
            for cand_iv in cand_intervals
        )
        if not conflicted:
            result.append(candidate)
    return result


# ---------------------------------------------------------------------------
# 個人課表持久化存取（JSON + 原子寫入）
# ---------------------------------------------------------------------------

def _default_storage_path() -> Path:
    return ROOT_DIR / ".cache" / "timetables.json"


class TimetableStore:
    """依 Discord user_id 儲存個人課表於本地 JSON 檔。"""

    def __init__(self, storage_path: Path | str | None = None):
        self.storage_path: Path = (
            Path(storage_path) if storage_path is not None else _default_storage_path()
        )
        self._lock = threading.RLock()
        self._data: dict[str, list[dict]] = {}
        self._student_id_suffixes: dict[str, str] = {}
        self.reload()

    def reload(self) -> None:
        with self._lock:
            if not self.storage_path.exists():
                self._data = {}
                self._student_id_suffixes = {}
                return
            try:
                raw = json.loads(self.storage_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    loaded: dict[str, list[dict]] = {}
                    loaded_suffixes: dict[str, str] = {}
                    meta = raw.get("_meta")
                    if isinstance(meta, dict) and isinstance(meta.get("student_id_suffix"), dict):
                        for uid, val in meta["student_id_suffix"].items():
                            if str(val or "").strip():
                                loaded_suffixes[str(uid)] = str(val).strip()
                    for uid, items in raw.items():
                        if uid == "_meta":
                            continue
                        if isinstance(items, list):
                            loaded[str(uid)] = [
                                normalize_course(item)
                                for item in items
                                if isinstance(item, dict)
                            ]
                    self._data = loaded
                    self._student_id_suffixes = loaded_suffixes
                else:
                    self._data = {}
                    self._student_id_suffixes = {}
            except Exception:
                logger.exception("讀取個人課表檔案失敗：%s", self.storage_path)
                self._data = {}
                self._student_id_suffixes = {}

    def _save(self) -> None:
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.storage_path.with_suffix(self.storage_path.suffix + ".tmp")
        payload: dict = dict(self._data)
        if self._student_id_suffixes:
            payload["_meta"] = {"student_id_suffix": dict(self._student_id_suffixes)}
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp_path.replace(self.storage_path)

    @staticmethod
    def _user_key(user_id: int | str) -> str:
        return str(user_id)

    def set_student_id_suffix(self, user_id: int | str, suffix: str | int | None) -> str:
        """儲存使用者的學號後兩碼（正規化為兩位數字字串，如 '08'）。"""
        from course_search import normalize_student_id_suffix

        norm = normalize_student_id_suffix(suffix)
        key = self._user_key(user_id)
        with self._lock:
            if norm:
                self._student_id_suffixes[key] = norm
            else:
                self._student_id_suffixes.pop(key, None)
            self._save()
        return norm

    def get_student_id_suffix(self, user_id: int | str) -> str:
        with self._lock:
            return self._student_id_suffixes.get(self._user_key(user_id), "")

    def get_courses(self, user_id: int | str) -> list[dict]:
        with self._lock:
            return [dict(c) for c in self._data.get(self._user_key(user_id), [])]

    def add_course(self, user_id: int | str, course: dict) -> bool:
        norm = normalize_course(course)
        if not norm["course_no"]:
            return False
        key = self._user_key(user_id)
        with self._lock:
            courses = self._data.setdefault(key, [])
            if any(c["course_no"] == norm["course_no"] for c in courses):
                return False
            courses.append(norm)
            self._save()
            return True

    def import_courses(
        self,
        user_id: int | str,
        courses: Iterable[dict],
    ) -> dict[str, list[dict]]:
        key = self._user_key(user_id)
        added: list[dict] = []
        skipped: list[dict] = []
        with self._lock:
            existing_list = self._data.setdefault(key, [])
            existing_nos = {c["course_no"] for c in existing_list}
            for item in courses or []:
                norm = normalize_course(item)
                cno = norm["course_no"]
                if not cno or cno in existing_nos:
                    skipped.append(norm)
                    continue
                existing_list.append(norm)
                existing_nos.add(cno)
                added.append(dict(norm))
            if added:
                self._save()
        return {"added": added, "skipped": skipped}

    def remove_course(self, user_id: int | str, course_no: str) -> bool:
        target = str(course_no or "").strip().upper()
        if not target:
            return False
        key = self._user_key(user_id)
        with self._lock:
            courses = self._data.get(key)
            if not courses:
                return False
            new_courses = [c for c in courses if c["course_no"] != target]
            if len(new_courses) == len(courses):
                return False
            if new_courses:
                self._data[key] = new_courses
            else:
                self._data.pop(key, None)
            self._save()
            return True

    def clear_timetable(self, user_id: int | str) -> int:
        key = self._user_key(user_id)
        with self._lock:
            removed = self._data.pop(key, [])
            count = len(removed)
            if count > 0:
                self._save()
            return count


default_store = TimetableStore()


def get_courses(user_id: int | str) -> list[dict]:
    return default_store.get_courses(user_id)


def add_course(user_id: int | str, course: dict) -> bool:
    return default_store.add_course(user_id, course)


def import_courses(user_id: int | str, courses: Iterable[dict]) -> dict[str, list[dict]]:
    return default_store.import_courses(user_id, courses)


def remove_course(user_id: int | str, course_no: str) -> bool:
    return default_store.remove_course(user_id, course_no)


def clear_timetable(user_id: int | str) -> int:
    return default_store.clear_timetable(user_id)


def filter_edu_required_courses(
    rows: list[dict],
    open_class: str = "",
    student_id_suffix: str = "",
) -> tuple[list[dict], list[str]]:
    """從 CourseSchedule 回傳資料中篩選官方必修課並分離系統提醒列。

    回傳：(required_courses, notices)
    - 防呆 1：CourseNo 為空字串的列視為系統提醒，收集其 Contents 至 notices。
    - 僅保留 RequireOption == "R" 的必修課。
    - 防呆 2：若指定 open_class（如「甲」「乙」），僅保留 OpenClass 為空或包含該班別的課程。
    - 若指定 student_id_suffix（如「08」），過濾掉與該學號後兩碼不符的分流組別。
    """
    from course_search import matches_student_id, merge_course_rows, normalize_student_id_suffix

    target_class = str(open_class or "").strip()
    norm_suffix = normalize_student_id_suffix(student_id_suffix)
    notices: list[str] = []
    seen_notices: set[str] = set()
    raw_required: list[dict] = []

    for row in rows or []:
        if not isinstance(row, dict):
            continue
        course_no = str(row.get("CourseNo") or "").strip()
        if not course_no:
            note = str(row.get("Contents") or row.get("CourseNotes") or "").strip()
            if note and note not in seen_notices:
                seen_notices.add(note)
                notices.append(note)
            continue

        req_opt = str(row.get("RequireOption") or "").strip().upper()
        if req_opt != "R":
            continue

        if target_class:
            row_class = str(row.get("OpenClass") or "").strip()
            if row_class and target_class not in row_class:
                continue

        if norm_suffix and not matches_student_id(row, norm_suffix):
            continue

        raw_required.append(dict(row))

    merged = merge_course_rows(raw_required)
    tagged: list[dict] = []
    for item in merged:
        entry = dict(item)
        entry["source"] = "required"
        tagged.append(entry)
    return tagged, notices


def split_courses_by_student_id(
    courses: list[dict],
    student_id_suffix: str = "",
) -> tuple[list[dict], list[dict], list[dict]]:
    """將課程依學號後兩碼分流拆分為 (matched, filtered_out, needs_student_id)。"""
    from course_search import extract_student_id_rule, matches_student_id, normalize_student_id_suffix

    norm_suffix = normalize_student_id_suffix(student_id_suffix)
    matched: list[dict] = []
    filtered_out: list[dict] = []
    needs_student_id: list[dict] = []

    for course in courses:
        rule = extract_student_id_rule(course)
        if rule is None:
            matched.append(course)
            continue
        if not norm_suffix:
            needs_student_id.append(course)
        elif matches_student_id(course, norm_suffix):
            matched.append(course)
        else:
            filtered_out.append(course)
    return matched, filtered_out, needs_student_id


async def import_edu_required(
    user_id: int | str,
    semester: str,
    edu_code: str = "",
    open_class: str = "",
    student_id_suffix: str = "",
    *,
    store: TimetableStore | None = None,
    fetch_fn=None,
    settings_db_path: Path | str | None = None,
) -> dict:
    """呼叫官方 CourseSchedule 端點，依班別與學號後兩碼篩選必修並寫入個人課表（標記 source='required'）。

    若未傳入 edu_code / open_class / student_id_suffix，會自動從 user_settings 讀取已儲存的個人設定。
    """
    from user_settings import get_user_settings

    saved_settings = get_user_settings(user_id, db_path=settings_db_path) or {}
    effective_edu_code = str(edu_code or "").strip() or str(saved_settings.get("edu_code") or "").strip()
    effective_open_class = str(open_class or "").strip() or str(saved_settings.get("open_class") or "").strip()

    if not effective_edu_code:
        return {
            "missing_edu_code": True,
            "semester": str(semester).strip(),
            "edu_code": "",
            "open_class": effective_open_class,
            "student_id_suffix": str(saved_settings.get("student_id_suffix") or ""),
            "added": [],
            "skipped": [],
            "filtered_out": [],
            "needs_student_id": [],
            "notices": [],
            "total_required": 0,
        }

    if fetch_fn is None:
        from course_api import fetch_class_schedule

        rows = await fetch_class_schedule(semester, effective_edu_code)
    else:
        rows = await fetch_fn(semester, effective_edu_code)

    target_store = store if store is not None else default_store
    if str(student_id_suffix or "").strip():
        effective_suffix = target_store.set_student_id_suffix(user_id, student_id_suffix)
    else:
        effective_suffix = (
            str(saved_settings.get("student_id_suffix") or "").strip()
            or target_store.get_student_id_suffix(user_id)
        )

    all_required, notices = filter_edu_required_courses(rows, open_class=effective_open_class)
    matched_courses, filtered_out, needs_student_id = split_courses_by_student_id(
        all_required,
        effective_suffix,
    )
    imported = target_store.import_courses(user_id, matched_courses)
    return {
        "missing_edu_code": False,
        "semester": str(semester).strip(),
        "edu_code": effective_edu_code,
        "open_class": effective_open_class,
        "student_id_suffix": effective_suffix,
        "added": imported["added"],
        "skipped": imported["skipped"],
        "filtered_out": filtered_out,
        "needs_student_id": needs_student_id,
        "notices": notices,
        "total_required": len(matched_courses),
    }
