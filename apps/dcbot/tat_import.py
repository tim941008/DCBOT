"""TAT（臺科大 App）課表截圖匯入：Gemini 辨識課名+節次，再以課名+節次對應目錄班別。"""

from __future__ import annotations

import json
import logging
import re

from course_search import normalize_text
from filter_utils import parse_time_slots

logger = logging.getLogger(__name__)

_DAY_CODES = {"一": "M", "二": "T", "三": "W", "四": "R", "五": "F", "六": "S", "日": "U", "天": "U"}

PARSE_PROMPT = """這是一張大學課表 App（如臺科大 TAT）的截圖。請辨識課表格子裡的每一門課，輸出 JSON 陣列，不要輸出其他文字。

格式：[{"name": "課程名稱", "slots": ["T2", "F6", "F7"]}]

規則：
- 同一門課在多個格子出現時合併成一筆，slots 收集全部節次。
- slots 代碼：週一=M、週二=T、週三=W、週四=R、週五=F、週六=S、週日=U，後面接節次數字（例如週二第2節=T2、週五第10節=F10）。晚間節次 A/B/C/D 直接用字母。
- 課名照截圖原文，不要增刪字（例如「體育（匹克球）（上）」完整保留）。
- 只列課表格子裡的課程，不要列學號、學分、星期標題等其他文字。
- 若截圖不是課表，輸出 []。"""


def _normalize_slot(raw: str) -> str | None:
    token = str(raw or "").strip().upper().replace(" ", "")
    if not token:
        return None
    if token[0] in _DAY_CODES:
        token = _DAY_CODES[token[0]] + token[1:]
    token = token.replace("第", "").replace("節", "")
    if re.fullmatch(r"[MTWRFSU](\d{1,2}|[A-D])", token):
        return token
    return None


def parse_parsed_courses(text: str) -> list[dict]:
    """解析 Gemini 回傳的 JSON（容忍 markdown code fence 與前後雜訊）。"""
    if not text:
        return []
    cleaned = re.sub(r"```(?:json)?", "", text).strip()
    start, end = cleaned.find("["), cleaned.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(cleaned[start : end + 1])
    except (ValueError, TypeError):
        logger.warning("TAT 截圖辨識 JSON 解析失敗")
        return []
    courses: list[dict] = []
    seen: dict[str, dict] = {}
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        slots = []
        for raw in item.get("slots") or []:
            slot = _normalize_slot(str(raw))
            if slot and slot not in slots:
                slots.append(slot)
        key = normalize_text(name)
        if key in seen:
            for slot in slots:
                if slot not in seen[key]["slots"]:
                    seen[key]["slots"].append(slot)
        else:
            entry = {"name": name, "slots": slots}
            seen[key] = entry
            courses.append(entry)
    return courses


async def recognize_timetable_screenshot(image_bytes: bytes, mime_type: str) -> list[dict]:
    """用 Gemini 辨識課表截圖，回傳 [{name, slots}]。"""
    from gemini_client import generate_text

    reply = await generate_text(PARSE_PROMPT, attachments=[(image_bytes, mime_type)])
    return parse_parsed_courses(reply or "")


def _course_slots(course: dict) -> set[str]:
    node = str(course.get("Node") or course.get("node") or "")
    return {f"{day}{period}" for day, period in parse_time_slots(node)}


def match_catalog_courses(
    parsed: list[dict], catalog_courses: list[dict]
) -> tuple[list[dict], list[dict]]:
    """以課名+節次對應目錄班別。回傳 (matched_courses, unmatched_parsed)。

    同名多班時以節次重疊數最高者為準；重疊為 0 且同名多班時視為無法判定（unmatched）。
    """
    by_name: dict[str, list[dict]] = {}
    for course in catalog_courses:
        name = normalize_text(course.get("CourseName") or course.get("course_name") or "")
        if name:
            by_name.setdefault(name, []).append(course)

    matched: list[dict] = []
    unmatched: list[dict] = []
    matched_nos: set[str] = set()
    for entry in parsed:
        norm = normalize_text(entry["name"])
        candidates = by_name.get(norm, [])
        if not candidates:
            # 課名可能差括號後綴等，退而求其次用包含比對
            candidates = [
                course
                for name, group in by_name.items()
                if norm and (norm in name or name in norm)
                for course in group
            ]
        if not candidates:
            unmatched.append(entry)
            continue
        want = set(entry.get("slots") or [])
        scored = sorted(
            candidates,
            key=lambda c: len(want & _course_slots(c)),
            reverse=True,
        )
        best = scored[0]
        best_overlap = len(want & _course_slots(best))
        tied = [c for c in scored if len(want & _course_slots(c)) == best_overlap]
        if len(tied) > 1 and (best_overlap == 0 or len({str(c.get("CourseNo")) for c in tied}) > 1 and best_overlap < len(want)):
            # 多班節次同樣吻合程度且無法完全區分時，仍取重疊最高的第一筆，
            # 但只有在完全沒重疊時才放棄，避免匯入錯誤班別。
            if best_overlap == 0:
                unmatched.append(entry)
                continue
        course_no = str(best.get("CourseNo") or "").upper()
        if course_no and course_no not in matched_nos:
            matched_nos.add(course_no)
            matched.append(best)
    return matched, unmatched
