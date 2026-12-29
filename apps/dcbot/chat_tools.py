""" /聊 LLM 工具：Gemini function calling 的工具定義與執行層。

唯讀工具直接執行；寫入工具（加/取消追蹤、加/移出課表）只產生待確認動作，
由使用者按確認按鈕後才真正執行。身分一律用 Discord user id，只查本人資料；
Moodle token 只在主機端使用，絕不放進工具結果。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import io
import logging
from pathlib import Path
import copy
import re
import time
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

from config import COURSE_SEMESTER
from course_search import (
    GENERAL_DIMENSION_LABELS,
    parse_query_rules,
    query_from_parsed,
    run_search,
    seat_info,
)
from filter_utils import extract_slot_codes
from lottery_estimate import format_lottery_estimate
from moodle_client import (
    TAIPEI_TZ,
    download_moodle_file,
    fetch_token_assignments,
    fetch_token_course_contents,
    fetch_token_courses,
    fetch_token_grades,
    fetch_token_notifications,
    fetch_token_submission_status,
)
from moodle_service import format_relative_time
from timetable_service import (
    default_store as default_timetable_store,
    fetch_class_timetable,
    find_course_conflicts,
    format_minutes,
    node_to_intervals,
    normalize_course,
)
from user_settings import get_effective_semester, get_user_settings
from weather_service import fetch_weather

logger = logging.getLogger(__name__)

READ_TOOL_NAMES = {
    "search_courses",
    "my_timetable",
    "tracking_list",
    "moodle_assignments",
    "moodle_grades",
    "moodle_notifications",
    "moodle_course_materials",
    "moodle_read_material",
    "class_timetable",
    "get_weather",
}
WRITE_TOOL_NAMES = {
    "add_tracking",
    "remove_tracking",
    "add_to_timetable",
    "remove_from_timetable",
}

TOOL_LABELS = {
    "search_courses": "查課",
    "my_timetable": "我的課表",
    "tracking_list": "追蹤清單",
    "moodle_assignments": "Moodle 作業",
    "moodle_grades": "Moodle 成績",
    "moodle_notifications": "Moodle 通知",
    "moodle_course_materials": "課程教材清單",
    "moodle_read_material": "讀教材",
    "class_timetable": "班級課表",
    "get_weather": "天氣",
    "add_tracking": "加追蹤",
    "remove_tracking": "取消追蹤",
    "add_to_timetable": "加課表",
    "remove_from_timetable": "移出課表",
}

_DAY_LABELS = {"M": "週一", "T": "週二", "W": "週三", "R": "週四", "F": "週五", "S": "週六", "U": "週日"}
_DAY_ALIASES = {
    "M": "M", "MON": "M", "一": "M", "週一": "M", "星期一": "M",
    "T": "T", "TUE": "T", "二": "T", "週二": "T", "星期二": "T",
    "W": "W", "WED": "W", "三": "W", "週三": "W", "星期三": "W",
    "R": "R", "THU": "R", "四": "R", "週四": "R", "星期四": "R",
    "F": "F", "FRI": "F", "五": "F", "週五": "F", "星期五": "F",
    "S": "S", "SAT": "S", "六": "S", "週六": "S", "星期六": "S",
    "U": "U", "SUN": "U", "日": "U", "週日": "U", "星期日": "U",
}

NOT_BOUND_MESSAGE = "尚未綁定 Moodle。請先輸入 `/moodle` 完成 SSO 綁定，之後就能查作業、成績、通知與教材。"

# Moodle 短 TTL 快取：同一使用者短時間重複問作業／課程不重打 Moodle。
# key 一律含 Discord user id，只快取本人資料；結果附 fetched_at 標明資料時間。
MOODLE_CACHE_TTL_SECONDS = 300.0
_moodle_courses_cache: dict[tuple[str, int], tuple[float, list]] = {}
_moodle_assignments_cache: dict[tuple[str, int, int, str], tuple[float, dict]] = {}


def clear_moodle_tool_cache() -> None:
    """清掉 Moodle 工具快取（測試用）。"""
    _moodle_courses_cache.clear()
    _moodle_assignments_cache.clear()


def _clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def _course_summary(course: dict) -> dict[str, Any]:
    si = seat_info(course)
    dimension = str(course.get("Dimension") or "").strip().upper()
    summary: dict[str, Any] = {
        "course_no": str(course.get("CourseNo") or course.get("course_no") or "").strip().upper(),
        "course_name": str(course.get("CourseName") or course.get("course_name") or "").strip(),
        "teacher": str(course.get("CourseTeacher") or course.get("teacher") or "").strip(),
        "credits": str(course.get("CreditPoint") or course.get("credit") or "").strip(),
        "time_slots": str(course.get("Node") or course.get("node") or "").strip(),
        "classroom": str(course.get("ClassRoomNo") or course.get("room") or "").strip(),
        "enrolled": si.enrolled,
        "capacity": None if si.unlimited else si.capacity,
        "remaining": None if si.unlimited else si.remaining,
        "unlimited": si.unlimited,
    }
    if dimension:
        summary["dimension"] = dimension
        if dimension in GENERAL_DIMENSION_LABELS:
            summary["dimension_label"] = GENERAL_DIMENSION_LABELS[dimension]
    lottery = format_lottery_estimate(si.enrolled, si.capacity, unlimited=si.unlimited)
    if lottery:
        summary["lottery_estimate"] = lottery
    return summary


@dataclass
class PendingAction:
    """LLM 提出的寫入動作，等使用者按確認才執行。"""

    tool: str
    course_no: str
    course_name: str = ""
    semester: str = ""
    course: dict = field(default_factory=dict)  # 加課表用的完整課程資料（不對外顯示）

    @property
    def label(self) -> str:
        name = self.course_name or self.course_no
        return f"{TOOL_LABELS.get(self.tool, self.tool)}：{name}（{self.course_no}）"

    def to_result(self) -> dict[str, Any]:
        return {
            "status": "pending_confirmation",
            "action": self.tool,
            "course_no": self.course_no,
            "course_name": self.course_name,
            "note": "已提出待確認動作，尚未執行；等使用者按確認按鈕。",
        }


# ---------------------------------------------------------------------------
# Gemini 工具定義
# ---------------------------------------------------------------------------

def build_gemini_tools() -> list[Any]:
    """回傳 google-genai 的 Tool 清單（function declarations）。"""
    from google.genai import types

    def schema(props: dict[str, Any], required: list[str] | None = None) -> Any:
        return types.Schema(
            type=types.Type.OBJECT,
            properties=props,
            required=required or [],
        )

    def s(desc: str) -> Any:
        return types.Schema(type=types.Type.STRING, description=desc)

    def i(desc: str) -> Any:
        return types.Schema(type=types.Type.INTEGER, description=desc)

    def b(desc: str) -> Any:
        return types.Schema(type=types.Type.BOOLEAN, description=desc)

    def decl(name: str, desc: str, props: dict[str, Any], required: list[str] | None = None) -> Any:
        return types.FunctionDeclaration(name=name, description=desc, parameters=schema(props, required))

    declarations = [
        decl(
            "search_courses",
            "查臺科大課程：關鍵字、教師、通識向度、星期節次、有空位、不衝堂等條件。"
            "回傳名額，超額課附志願序中籤率估算。使用者問找課、某門課還有沒有位子、通識推薦時用。",
            {
                "query": s("查詢文字，例如「作業系統」「週四下午不衝堂的人文通識」「有空位的體育」"),
                "dimension": s("通識向度 A-F（可選）"),
                "day": s("星期 M/T/W/R/F/S/U（可選）"),
                "only_general": b("只找通識課"),
                "only_available": b("只找還有空位的課"),
                "limit": i("回傳筆數上限，預設 8，最多 15"),
            },
            ["query"],
        ),
        decl(
            "my_timetable",
            "查使用者自己的個人課表：課程、總學分、衝堂、依星期排列的上課時間。",
            {
                "semester": s("學期代碼如 1152（可選，留空用使用者設定）"),
                "day": s("只看某天 M/T/W/R/F/S/U 或週一~週日（可選）"),
            },
        ),
        decl(
            "tracking_list",
            "查使用者追蹤中的課程與即時名額狀態。",
            {},
        ),
        decl(
            "moodle_assignments",
            "查使用者 Moodle 作業：截止時間＋繳交狀態（submitted 已繳／未繳，需已綁定）。"
            "問作業、死線、待辦、有沒有交時用，一次呼叫就夠，不要再查成績或通知確認繳交。",
            {
                "days": i("未來幾天內截止，預設 14"),
                "course_filter": s("課程名稱關鍵字（可選）"),
            },
        ),
        decl(
            "moodle_grades",
            "查使用者 Moodle 成績（需已綁定）。",
            {"course_filter": s("課程名稱關鍵字（可選）")},
        ),
        decl(
            "moodle_notifications",
            "查使用者 Moodle 站內通知（需已綁定）。",
            {
                "limit": i("筆數，預設 10，最多 30"),
                "unread_only": b("只看未讀"),
            },
        ),
        decl(
            "moodle_course_materials",
            "列 Moodle 課程教材檔案清單（需已綁定）。未指定課程時先列修課清單。",
            {
                "course_filter": s("課程名稱關鍵字（可選）"),
                "course_id": i("Moodle 課程編號（可選）"),
            },
        ),
        decl(
            "moodle_read_material",
            "下載並讀 Moodle 教材檔案內容（PDF/PPTX/DOCX/TXT，需已綁定），回傳抽出的文字供回答。",
            {
                "filename": s("檔名或關鍵字，例如「Lecture 4」"),
                "course_filter": s("課程名稱關鍵字（可選）"),
                "course_id": i("Moodle 課程編號（可選）"),
            },
            ["filename"],
        ),
        decl(
            "class_timetable",
            "查使用者自己班級的全班課表（必修＋選修，需已在 /設定 填系級）。",
            {"semester": s("學期代碼如 1152（可選）")},
        ),
        decl(
            "get_weather",
            "查天氣：目前天氣與未來幾天預報（溫度、降雨機率、濕度、風速）。"
            "使用者問天氣、會不會下雨、要不要帶傘、穿什麼時用。未指定地點預設台北（台科大一帶）。",
            {
                "location": s("地點，例如「台北」「高雄」「東京」（可選，留空預設台北）"),
                "days": i("預報天數，預設 4，最多 7"),
            },
        ),
        decl(
            "add_tracking",
            "提出「加追蹤」待確認動作（不會直接執行，使用者按確認才生效）。需先知道課號，可先用 search_courses 查。",
            {"course_no": s("課號，例如 CS3001301")},
            ["course_no"],
        ),
        decl(
            "remove_tracking",
            "提出「取消追蹤」待確認動作（使用者按確認才生效）。",
            {"course_no": s("課號")},
            ["course_no"],
        ),
        decl(
            "add_to_timetable",
            "提出「加課表」待確認動作（使用者按確認才生效）。需先知道課號。",
            {"course_no": s("課號")},
            ["course_no"],
        ),
        decl(
            "remove_from_timetable",
            "提出「移出課表」待確認動作（使用者按確認才生效）。",
            {"course_no": s("課號")},
            ["course_no"],
        ),
    ]
    return [types.Tool(function_declarations=declarations)]


# ---------------------------------------------------------------------------
# 教材文字抽取（PDF / PPTX / DOCX / TXT）
# ---------------------------------------------------------------------------

def _extract_pptx_text(data: bytes, max_chars: int) -> str:
    slide_re = re.compile(r"^ppt/slides/slide(\d+)\.xml$")
    slides: list[tuple[int, str]] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for name in zf.namelist():
            m = slide_re.match(name)
            if m:
                slides.append((int(m.group(1)), name))
        slides.sort()
        parts: list[str] = []
        for idx, slide_path in slides[:120]:
            try:
                root = ET.fromstring(zf.read(slide_path))
            except Exception:
                continue
            texts = [
                (elem.text or "").strip()
                for elem in root.iter()
                if elem.tag.endswith("}t") and (elem.text or "").strip()
            ]
            if texts:
                parts.append(f"--- Slide {idx} ---\n" + "\n".join(texts))
    return "\n\n".join(parts)[:max_chars]


def _extract_pdf_text(data: bytes, max_chars: int) -> str:
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        parts = []
        for idx, page in enumerate(reader.pages[:40], start=1):
            txt = (page.extract_text() or "").strip()
            if txt:
                parts.append(f"--- Page {idx} ---\n{txt}")
        return "\n\n".join(parts)[:max_chars]
    except Exception:
        logger.debug("pypdf 抽取教材 PDF 失敗", exc_info=True)
        return ""


def extract_material_text(filename: str, data: bytes, *, mimetype: str = "", max_chars: int = 12_000) -> dict[str, Any]:
    ext = Path(filename).suffix.lower()
    try:
        if ext == ".pptx" or "presentationml" in mimetype:
            text = _extract_pptx_text(data, max_chars)
            return {"status": "extracted" if text else "empty", "text_content": text}
        if ext == ".pdf" or mimetype == "application/pdf":
            text = _extract_pdf_text(data, max_chars)
            if text:
                return {"status": "extracted", "text_content": text}
            return {"status": "unreadable_pdf", "note": "此 PDF 可能為掃描圖片，無法直接抽取文字。"}
        from file_reader import UnsupportedFileError, parse_uploaded_file

        try:
            parsed = parse_uploaded_file(filename, data, content_type=mimetype or None, max_text_chars=max_chars)
        except UnsupportedFileError as exc:
            return {"status": "unsupported", "note": str(exc)}
        if parsed.kind == "text":
            return {"status": "extracted", "text_content": parsed.text_content, "truncated": parsed.truncated}
        return {"status": "unsupported", "note": "此檔案格式無法抽取文字。"}
    except Exception as exc:
        return {"status": "parse_error", "note": f"教材解析失敗：{type(exc).__name__}"}


# ---------------------------------------------------------------------------
# 工具執行層
# ---------------------------------------------------------------------------

class ChatToolRuntime:
    """綁定單一 Discord 使用者的工具執行環境（可注入 store 供測試）。"""

    def __init__(
        self,
        supabase,
        user_id: int | str,
        *,
        timetable_store=None,
        moodle_store=None,
        semester: str = "",
    ) -> None:
        self.supabase = supabase
        self.user_id = str(user_id).strip()
        self.timetable_store = timetable_store if timetable_store is not None else default_timetable_store
        if moodle_store is None:
            from moodle_store import default_moodle_store

            moodle_store = default_moodle_store
        self.moodle_store = moodle_store
        self._semester = str(semester or "").strip()
        self._settings: dict[str, Any] | None = None

    # -- 共用 ---------------------------------------------------------------
    def settings(self) -> dict[str, Any]:
        if self._settings is None:
            try:
                self._settings = get_user_settings(self.user_id) or {}
            except Exception:
                logger.warning("讀取使用者設定失敗（user_id=%s）", self.user_id, exc_info=True)
                self._settings = {}
        return self._settings

    def semester(self, override: str = "") -> str:
        return (
            str(override or "").strip()
            or self._semester
            or get_effective_semester(self.settings(), COURSE_SEMESTER)
        )

    def _moodle_credentials(self) -> tuple[str, int, str] | None:
        self.moodle_store.reload()
        binding = self.moodle_store.get_binding(self.user_id)
        if binding is None or not binding.moodle_userid:
            return None
        token = self.moodle_store.get_decrypted_secret(self.user_id)
        return token, int(binding.moodle_userid), binding.base_url

    async def _moodle_courses(self, token: str, moodle_uid: int, base_url: str) -> list:
        """修課清單（5 分鐘快取）；52 門課每次重打 Moodle 是主要延遲之一。"""
        key = (self.user_id, int(moodle_uid))
        cached = _moodle_courses_cache.get(key)
        if cached and time.monotonic() - cached[0] < MOODLE_CACHE_TTL_SECONDS:
            return list(cached[1])
        courses = await fetch_token_courses(token, moodle_uid, base_url=base_url)
        _moodle_courses_cache[key] = (time.monotonic(), list(courses))
        return courses

    @staticmethod
    def _recent_courses(courses: list, now: datetime, *, cap: int = 25) -> list:
        """只留近期課程查作業：可見、未結束太久、已開課；避免帶全部歷年課程。

        篩完為空就退回全部（日期欄位不可靠時不漏查）。
        """
        now_ts = now.timestamp()
        recent = [
            c
            for c in courses
            if c.visible
            and (not c.enddate or c.enddate > now_ts - 180 * 86400)
            and (not c.startdate or c.startdate < now_ts + 30 * 86400)
        ]
        if not recent:
            recent = list(courses)
        recent.sort(key=lambda c: (c.startdate or 0), reverse=True)
        return recent[:cap]

    async def _fetch_course_by_no(self, course_no: str, semester: str = "") -> dict | None:
        from course_api import build_course_payload, fetch_course_data

        rows = await fetch_course_data(
            build_course_payload(course_no=course_no, semester=self.semester(semester))
        )
        for row in rows or []:
            if str(row.get("CourseNo") or "").strip().upper() == course_no:
                return row
        return rows[0] if rows else None

    # -- 唯讀工具 -------------------------------------------------------------
    async def search_courses(self, args: dict[str, Any]) -> dict[str, Any]:
        query_text = str(args.get("query") or "").strip()
        if not query_text:
            return {"error": "query 不可為空"}
        limit = _clamp_int(args.get("limit", 8), 8, 1, 15)
        parsed = parse_query_rules(query_text)
        dimension = str(args.get("dimension") or "").strip().upper()
        if dimension in GENERAL_DIMENSION_LABELS:
            parsed["dimension"] = dimension
            parsed["only_general"] = True
        day = _DAY_ALIASES.get(str(args.get("day") or "").strip().upper()) or _DAY_ALIASES.get(
            str(args.get("day") or "").strip()
        )
        if day:
            parsed["day"] = day
        if args.get("only_general"):
            parsed["only_general"] = True

        exclude_slots: set[str] = set()
        my_courses = self.timetable_store.get_courses(self.user_id, semester=self.semester())
        if parsed.get("exclude_conflicts"):
            for c in my_courses:
                exclude_slots.update(extract_slot_codes(str(c.get("node") or c.get("Node") or "")))

        cfg = self.settings()
        q = query_from_parsed(
            parsed,
            only_available=bool(args.get("only_available")),
            exclude_slots=exclude_slots,
            exclude_external=bool(cfg.get("exclude_external", False)),
            user_grade=str(cfg.get("grade") or ""),
            semester=self.semester(),
        )
        outcome = await run_search(q)
        courses = []
        for course in outcome.courses[:limit]:
            item = _course_summary(course)
            conflicts = find_course_conflicts(my_courses, course)
            item["conflicts_with_my_timetable"] = [
                {"course_no": c["course_no"], "course_name": c["course_name"]} for c in conflicts
            ]
            courses.append(item)
        return {
            "query": query_text,
            "semester": self.semester(),
            "total_matched": len(outcome.courses),
            "returned": len(courses),
            "courses": courses,
        }

    async def my_timetable(self, args: dict[str, Any]) -> dict[str, Any]:
        semester = self.semester(str(args.get("semester") or ""))
        day_raw = str(args.get("day") or "").strip()
        day_filter = _DAY_ALIASES.get(day_raw.upper()) or _DAY_ALIASES.get(day_raw)
        self.timetable_store.reload()
        courses = self.timetable_store.get_courses(self.user_id, semester=semester)

        total_credits = 0.0
        unknown_credits = 0
        course_list = []
        schedule: dict[str, list[dict[str, Any]]] = {}
        for raw in courses:
            c = normalize_course(raw)
            try:
                total_credits += float(c["credit"])
            except (TypeError, ValueError):
                unknown_credits += 1
            intervals = node_to_intervals(c["node"], school=c["school"], course_no=c["course_no"])
            if day_filter and not any(iv.day == day_filter for iv in intervals):
                continue
            course_list.append(
                {
                    "course_no": c["course_no"],
                    "course_name": c["course_name"],
                    "teacher": c["teacher"],
                    "credits": c["credit"],
                    "time_slots": c["node"],
                    "classroom": c["room"],
                    "source": c.get("source", ""),
                }
            )
            for iv in intervals:
                if day_filter and iv.day != day_filter:
                    continue
                schedule.setdefault(iv.day, []).append(
                    {
                        "slot": iv.slot,
                        "time": f"{format_minutes(iv.start_min)}-{format_minutes(iv.end_min)}",
                        "start_min": iv.start_min,
                        "course_no": c["course_no"],
                        "course_name": c["course_name"],
                        "classroom": c["room"],
                    }
                )

        conflicts: list[dict[str, Any]] = []
        for idx, raw in enumerate(courses):
            for hit in find_course_conflicts(courses[:idx], raw):
                conflicts.append(
                    {
                        "course_no": normalize_course(raw)["course_no"],
                        "conflicts_with": hit["course_no"],
                        "course_name": hit["course_name"],
                    }
                )

        ordered = []
        for d in ("M", "T", "W", "R", "F", "S", "U"):
            items = sorted(schedule.get(d, []), key=lambda x: (x["start_min"], x["course_no"]))
            if items:
                ordered.append(
                    {
                        "day": _DAY_LABELS[d],
                        "classes": [{k: v for k, v in item.items() if k != "start_min"} for item in items],
                    }
                )
        return {
            "semester": semester,
            "course_count": len(courses),
            "total_credits": total_credits,
            "unknown_credit_courses": unknown_credits,
            "conflicts": conflicts,
            "courses": course_list,
            "schedule": ordered,
        }

    async def tracking_list(self, args: dict[str, Any]) -> dict[str, Any]:
        from database import get_user_tracking_records

        records = get_user_tracking_records(self.supabase, self.user_id) or []

        async def _one(record: dict) -> dict[str, Any]:
            course_no = str(record.get("course_no") or "").strip().upper()
            item: dict[str, Any] = {
                "course_no": course_no,
                "course_name": str(record.get("course_name") or "").strip(),
                "note": str(record.get("note") or "")[:200],
            }
            try:
                live = await self._fetch_course_by_no(course_no)
            except Exception:
                live = None
            if live:
                item.update(_course_summary(live))
            else:
                item["live_data"] = None
            return item

        items = await asyncio.gather(*(_one(r) for r in records[:30]))
        return {"count": len(records), "returned": len(items), "courses": list(items)}

    async def moodle_assignments(self, args: dict[str, Any]) -> dict[str, Any]:
        creds = self._moodle_credentials()
        if creds is None:
            return {"status": "not_bound", "message": NOT_BOUND_MESSAGE}
        token, moodle_uid, base_url = creds
        days = _clamp_int(args.get("days", 14), 14, 1, 180)
        course_filter = str(args.get("course_filter") or "").strip().lower()
        cache_key = (self.user_id, int(moodle_uid), days, course_filter)
        cached = _moodle_assignments_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < MOODLE_CACHE_TTL_SECONDS:
            result = copy.deepcopy(cached[1])
            result["cached"] = True
            return result
        now = datetime.now(TAIPEI_TZ)
        courses = await self._moodle_courses(token, moodle_uid, base_url)
        total_courses = len(courses)
        if course_filter:
            courses = [
                c for c in courses
                if course_filter in c.fullname.lower() or course_filter in c.shortname.lower()
            ]
        else:
            # 無指定課程時只查近期課程，不帶全部歷年 52 門
            courses = self._recent_courses(courses, now)
        if not courses:
            return {"count": 0, "assignments": [], "message": "找不到符合的 Moodle 課程。"}
        raw = await fetch_token_assignments(token, [c.course_id for c in courses], base_url=base_url)
        min_cut = now - timedelta(days=7)
        max_cut = now + timedelta(days=days)
        picked = []
        for a in raw:
            due = a.get("duedate")
            if due is None:
                continue
            due_local = due.astimezone(TAIPEI_TZ)
            if due_local < min_cut or due_local > max_cut:
                continue
            picked.append((due_local, a))
        picked.sort(key=lambda pair: pair[0])
        picked = picked[:20]
        # 只對要回傳的作業查繳交狀態，平行查（原本完全沒查，LLM 無法回答有沒有交）
        semaphore = asyncio.Semaphore(8)

        async def _status(assign_id: int) -> bool | None:
            if not assign_id:
                return None
            async with semaphore:
                return await fetch_token_submission_status(
                    token, assign_id, base_url=base_url
                )

        statuses = await asyncio.gather(
            *(_status(int(a.get("id") or 0)) for _due, a in picked)
        )
        items = []
        for (due_local, a), submitted in zip(picked, statuses):
            items.append(
                {
                    "course_name": a.get("course_name", ""),
                    "name": a.get("name", ""),
                    "due_at": due_local.strftime("%Y-%m-%d %H:%M"),
                    "relative": format_relative_time(due_local, now),
                    "overdue": due_local < now,
                    "submitted": submitted,
                    "submission_status": (
                        "已繳交" if submitted is True
                        else "未繳交" if submitted is False
                        else "未知"
                    ),
                }
            )
        result = {
            "days": days,
            "count": len(items),
            "unsubmitted_count": sum(1 for i in items if i["submitted"] is False),
            "submitted_count": sum(1 for i in items if i["submitted"] is True),
            "courses_checked": len(courses),
            "total_courses": total_courses,
            "fetched_at": now.strftime("%Y-%m-%d %H:%M"),
            "cached": False,
            "assignments": items,
        }
        _moodle_assignments_cache[cache_key] = (time.monotonic(), copy.deepcopy(result))
        return result

    async def moodle_grades(self, args: dict[str, Any]) -> dict[str, Any]:
        creds = self._moodle_credentials()
        if creds is None:
            return {"status": "not_bound", "message": NOT_BOUND_MESSAGE}
        token, moodle_uid, base_url = creds
        course_filter = str(args.get("course_filter") or "").strip().lower()
        courses = await self._moodle_courses(token, moodle_uid, base_url)
        if course_filter:
            courses = [
                c for c in courses
                if course_filter in c.fullname.lower() or course_filter in c.shortname.lower()
            ]
        if not course_filter:
            courses = self._recent_courses(courses, datetime.now(TAIPEI_TZ), cap=15)
        courses = courses[:15]
        results = await asyncio.gather(
            *(fetch_token_grades(token, c.course_id, moodle_uid, base_url=base_url) for c in courses),
            return_exceptions=True,
        )
        out = []
        for course, res in zip(courses, results):
            if isinstance(res, Exception):
                continue
            items = [
                {
                    "item": g.get("itemname", ""),
                    "grade": g.get("gradeformatted", ""),
                    "percent": g.get("percentageformatted", ""),
                    "feedback": str(g.get("feedback") or "")[:300],
                }
                for g in res
                if g.get("gradeformatted") and g.get("gradeformatted") != "-"
            ]
            if items or course_filter:
                out.append({"course_name": course.fullname, "items": items[:20]})
        return {"course_count": len(out), "courses": out}

    async def moodle_notifications(self, args: dict[str, Any]) -> dict[str, Any]:
        creds = self._moodle_credentials()
        if creds is None:
            return {"status": "not_bound", "message": NOT_BOUND_MESSAGE}
        token, moodle_uid, base_url = creds
        limit = _clamp_int(args.get("limit", 10), 10, 1, 30)
        unread_only = bool(args.get("unread_only"))
        raw = await fetch_token_notifications(token, moodle_uid, limit=limit, base_url=base_url)
        items = [
            {
                "subject": n.get("subject", ""),
                "message": str(n.get("message") or "")[:300],
                "created_at": (
                    n["timecreated"].astimezone(TAIPEI_TZ).strftime("%Y-%m-%d %H:%M")
                    if n.get("timecreated")
                    else None
                ),
                "read": bool(n.get("read")),
            }
            for n in raw
            if not (unread_only and n.get("read"))
        ]
        return {"count": len(items), "notifications": items}

    async def _moodle_target_courses(self, args: dict[str, Any], *, expand_all: bool = False):
        creds = self._moodle_credentials()
        if creds is None:
            return None, None
        token, moodle_uid, base_url = creds
        all_courses = await self._moodle_courses(token, moodle_uid, base_url)
        course_id = args.get("course_id")
        course_filter = str(args.get("course_filter") or "").strip().lower()
        if course_id not in (None, ""):
            try:
                cid = int(course_id)
            except (TypeError, ValueError):
                cid = -1
            target = [c for c in all_courses if c.course_id == cid]
        elif course_filter:
            target = [
                c for c in all_courses
                if course_filter in c.fullname.lower() or course_filter in c.shortname.lower()
            ]
        elif expand_all:
            target = all_courses[:12]
        else:
            target = []
        return (token, moodle_uid, base_url), (all_courses, target)

    async def moodle_course_materials(self, args: dict[str, Any]) -> dict[str, Any]:
        creds, picked = await self._moodle_target_courses(args)
        if creds is None:
            return {"status": "not_bound", "message": NOT_BOUND_MESSAGE}
        token, _uid, base_url = creds
        all_courses, target = picked
        if not target:
            return {
                "courses": [
                    {"course_id": c.course_id, "course_name": c.fullname} for c in all_courses[:30]
                ],
                "message": "請指定課程（course_filter 或 course_id）再列教材。",
            }
        results = await asyncio.gather(
            *(
                fetch_token_course_contents(token, c.course_id, base_url=base_url, include_fileurls=False)
                for c in target[:6]
            ),
            return_exceptions=True,
        )
        out = []
        for course, res in zip(target[:6], results):
            if isinstance(res, Exception):
                out.append({"course_id": course.course_id, "course_name": course.fullname, "error": "教材清單讀取失敗"})
                continue
            sections = []
            for sec in res:
                mods = [
                    {"name": m.get("name", ""), "modname": m.get("modname", ""), "files": m.get("files") or []}
                    for m in sec.get("modules") or []
                    if m.get("files") or m.get("modname") in {"resource", "folder", "url", "page"}
                ]
                if mods:
                    sections.append({"section": sec.get("name", ""), "items": mods})
            out.append({"course_id": course.course_id, "course_name": course.fullname, "sections": sections})
        return {"course_count": len(out), "courses": out}

    async def moodle_read_material(self, args: dict[str, Any]) -> dict[str, Any]:
        filename = str(args.get("filename") or "").strip()
        if not filename:
            return {"error": "filename 不可為空"}
        creds, picked = await self._moodle_target_courses(args, expand_all=True)
        if creds is None:
            return {"status": "not_bound", "message": NOT_BOUND_MESSAGE}
        token, _uid, base_url = creds
        _all, target = picked
        if not target:
            return {"status": "not_found", "message": "找不到符合的 Moodle 課程。"}
        contents = await asyncio.gather(
            *(
                fetch_token_course_contents(token, c.course_id, base_url=base_url, include_fileurls=True)
                for c in target[:12]
            ),
            return_exceptions=True,
        )
        needle = filename.lower()
        exact = None
        partial = []
        for course, sections in zip(target[:12], contents):
            if isinstance(sections, Exception):
                continue
            for sec in sections:
                for mod in sec.get("modules") or []:
                    for fe in mod.get("file_entries") or []:
                        fname = str(fe.get("filename") or "").strip()
                        if not fname or not fe.get("fileurl"):
                            continue
                        if fname.lower() == needle or str(mod.get("name") or "").lower() == needle:
                            exact = (course, sec.get("name", ""), mod.get("name", ""), fe)
                        elif needle in fname.lower() or needle in str(mod.get("name") or "").lower():
                            partial.append((course, sec.get("name", ""), mod.get("name", ""), fe))
        chosen = exact or (partial[0] if partial else None)
        if chosen is None:
            return {"status": "not_found", "message": f"在教材區找不到名稱包含「{filename}」的檔案。"}
        course, section, module_name, fe = chosen
        raw = await download_moodle_file(token, str(fe["fileurl"]))
        extracted = extract_material_text(
            str(fe["filename"]), raw, mimetype=str(fe.get("mimetype") or "")
        )
        return {
            "course_name": course.fullname,
            "section": section,
            "module_name": module_name,
            "filename": fe["filename"],
            **extracted,
        }

    async def class_timetable(self, args: dict[str, Any]) -> dict[str, Any]:
        semester = self.semester(str(args.get("semester") or ""))
        result = await fetch_class_timetable(self.user_id, semester)
        if result.get("missing_edu_code"):
            return {
                "status": "missing_settings",
                "message": "尚未設定系級，請先用 `/設定` 填系級，之後就能查班級課表。",
            }
        courses = []
        for course in (result.get("courses") or [])[:60]:
            item = _course_summary(course)
            item["required"] = bool(course.get("is_required"))
            courses.append(item)
        return {
            "semester": semester,
            "dept_label": result.get("dept_label", ""),
            "total_required": result.get("total_required", 0),
            "total_elective": result.get("total_elective", 0),
            "courses": courses,
            "notices": (result.get("notices") or [])[:5],
        }

    async def get_weather(self, args: dict[str, Any]) -> dict[str, Any]:
        return await fetch_weather(
            str(args.get("location") or ""),
            days=_clamp_int(args.get("days", 4), 4, 1, 7),
        )

    # -- 寫入工具：先準備待確認動作 -------------------------------------------
    async def prepare_write(self, name: str, args: dict[str, Any]) -> tuple[PendingAction | None, dict[str, Any]]:
        course_no = str(args.get("course_no") or "").strip().upper()
        if not course_no:
            return None, {"error": "course_no 不可為空"}
        semester = self.semester()
        course_name = ""
        course: dict = {}

        if name in {"add_tracking", "add_to_timetable"}:
            live = None
            try:
                live = await self._fetch_course_by_no(course_no, semester)
            except Exception:
                logger.warning("寫入前查課失敗（%s）", course_no, exc_info=True)
            if not live:
                return None, {"status": "not_found", "message": f"查不到課號 {course_no}，請確認課號正確。"}
            course = live
            course_name = str(live.get("CourseName") or "").strip()
        elif name == "remove_tracking":
            from database import get_tracking_record

            record = get_tracking_record(self.supabase, self.user_id, course_no)
            if not record:
                return None, {"status": "not_tracking", "message": f"{course_no} 不在你的追蹤清單中。"}
            course_name = str(record.get("course_name") or "").strip()
        elif name == "remove_from_timetable":
            existing = self.timetable_store.get_courses(self.user_id, semester=semester)
            hit = next(
                (c for c in existing if normalize_course(c)["course_no"] == course_no), None
            )
            if hit is None:
                return None, {"status": "not_in_timetable", "message": f"{course_no} 不在你的課表中。"}
            course_name = normalize_course(hit)["course_name"]

        action = PendingAction(
            tool=name, course_no=course_no, course_name=course_name,
            semester=semester, course=course,
        )
        return action, action.to_result()

    async def execute_write(self, action: PendingAction) -> dict[str, Any]:
        """使用者按確認後才呼叫；回傳執行結果供回報。"""
        if action.tool == "add_tracking":
            from database import insert_tracking_record

            ok = insert_tracking_record(
                self.supabase, self.user_id, action.course_no, action.course_name
            )
            return {
                "ok": bool(ok),
                "message": (
                    f"✅ 已加追蹤：{action.course_name}（{action.course_no}），名額釋出會私訊你。"
                    if ok
                    else f"ℹ️ {action.course_name}（{action.course_no}）已在追蹤清單中。"
                ),
            }
        if action.tool == "remove_tracking":
            from database import delete_tracking_record

            ok = delete_tracking_record(self.supabase, self.user_id, action.course_no)
            return {
                "ok": bool(ok),
                "message": (
                    f"✅ 已取消追蹤：{action.course_name}（{action.course_no}）。"
                    if ok
                    else f"ℹ️ {action.course_no} 已不在追蹤清單中。"
                ),
            }
        if action.tool == "add_to_timetable":
            existing = self.timetable_store.get_courses(self.user_id, semester=action.semester)
            conflicts = find_course_conflicts(existing, action.course)
            ok = self.timetable_store.add_course(
                self.user_id, action.course, source="manual", semester=action.semester
            )
            message = (
                f"✅ 已加入課表：{action.course_name}（{action.course_no}）。"
                if ok
                else f"ℹ️ {action.course_name}（{action.course_no}）已在課表中。"
            )
            if ok and conflicts:
                names = "、".join(f"{c['course_name']}({c['course_no']})" for c in conflicts)
                message += f"\n⚠️ 注意：與 {names} 衝堂。"
            return {"ok": bool(ok), "message": message}
        if action.tool == "remove_from_timetable":
            ok = self.timetable_store.remove_course(
                self.user_id, action.course_no, semester=action.semester
            )
            return {
                "ok": bool(ok),
                "message": (
                    f"✅ 已移出課表：{action.course_name}（{action.course_no}）。"
                    if ok
                    else f"ℹ️ {action.course_no} 已不在課表中。"
                ),
            }
        return {"ok": False, "message": f"未知動作：{action.tool}"}

    async def execute_read(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        handler = getattr(self, name, None)
        if name not in READ_TOOL_NAMES or handler is None:
            return {"error": f"未知工具：{name}"}
        try:
            return await handler(args or {})
        except Exception as exc:
            logger.exception("/聊 工具執行失敗（%s）", name)
            return {"error": f"{TOOL_LABELS.get(name, name)}查詢失敗，請稍後再試。（{type(exc).__name__}）"}
