from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Awaitable, Callable

from config import COURSE_SEMESTER, ROOT_DIR

logger = logging.getLogger(__name__)

SYLLABUS_TEXT_FIELDS = (
    "Grading",
    "CourseGrading",
    "Evaluation",
    "EvaluationMethod",
    "GradeMethod",
    "Syllabus",
    "Outline",
    "CourseOutline",
    "Objective",
    "CourseObject",
    "Contents",
    "CourseDesc",
    "ChineseSummary",
    "TeachingMethod",
    "CourseNotes",
    "Remarks",
)

_GRADING_HEADER_RE = re.compile(
    r"^(?:評分方式|評分標準|成績評量|成績計算|評量方式|計分方式|配分方式|配分|"
    r"grading(?:\s*policy)?|evaluation|assessment)\s*[:：]?\s*",
    re.IGNORECASE,
)

_BULLET_PREFIX_RE = re.compile(r"^(?:[\-\*\•\·▪▫▶►]+|\(?\d+[\.\)、\)]|[A-Za-z][\.\)])\s*")

_GRADING_ITEM_RE = re.compile(
    r"(?P<item>[\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9\s/&+\-（）()]{0,38}?)"
    r"\s*(?:[:：]|佔總成績|占總成績|佔比|占比|佔|占|約|為)?\s*\(?\s*(?P<pct>\d{1,3})\s*%\)?"
)

_NON_GRADING_HINTS = (
    "英文授課",
    "英語授課",
    "全英語",
    "及格",
    "扣分",
    "未達",
    "以上",
    "以下",
    "超過",
    "低於",
    "出席率達",
)

# --- Midterm patterns ---
_MIDTERM_NEG_RE = re.compile(
    r"(?:無|沒有|沒|免|不考|取消|不設|不舉行|不進行|非)\s*(?:期中(?:考|考試|測驗|筆試|評量)?)"
    r"|期中(?:考|考試|測驗|筆試)?\s*(?:取消|免考|無|為?\s*0\s*%)"
    r"|\b(?:no|without|neither)\s+mid[\s-]?term(?:\s+exam(?:ination)?s?)?\b"
    r"|\bmid[\s-]?term(?:\s+exam(?:ination)?s?)?\s*[:：]?\s*0\s*%",
    re.IGNORECASE,
)

_MIDTERM_POS_RE = re.compile(
    r"期中(?:考|考試|測驗|筆試|評量)"
    r"|\bmid[\s-]?term(?:\s+(?:exam|examination|test))?\b(?!\s*(?:report|project|presentation|paper))",
    re.IGNORECASE,
)

# --- Final exam patterns ---
_FINAL_NEG_RE = re.compile(
    r"(?:無|沒有|沒|免|不考|取消|不設|不舉行|不進行|非)\s*(?:期中[、與及和/]?)?期末(?:考|考試|測驗|筆試|評量)?"
    r"|期末(?:考|考試|測驗|筆試)?\s*(?:取消|免考|無|為?\s*0\s*%)"
    r"|\b(?:no|without|neither)\s+(?:mid[\s-]?term\s+(?:or|and|nor)\s+)?final(?:\s+exam(?:ination)?s?)?\b"
    r"|\bfinal\s+exam(?:ination)?s?\s*[:：]?\s*0\s*%",
    re.IGNORECASE,
)

_FINAL_POS_RE = re.compile(
    r"期末(?:考|考試|測驗|筆試|評量)"
    r"|\bfinal\s+(?:exam|examination|test)\b",
    re.IGNORECASE,
)

# --- Group project patterns ---
_GROUP_NEG_RE = re.compile(
    r"(?:無|沒有|沒|免|不需|不需要|不須|不採|不|非)\s*(?:分組|小組|團體|團隊)(?:報告|專題|專案|作業|討論|合作)?"
    r"|個人(?:報告|專題|專案)|獨立完成|獨自完成"
    r"|\b(?:no|without)\s+(?:group|team)\s*(?:project|report|presentation|work|assignment)s?\b"
    r"|\b(?:individual|solo)\s+(?:project|report|assignment)s?\b",
    re.IGNORECASE,
)

_GROUP_POS_RE = re.compile(
    r"(?:分組|小組|團體|團隊)(?:報告|專題|專案|作品|作業|發表|簡報|討論|合作|進行|方式)"
    r"|\b(?:group|team)\s+(?:project|report|presentation|work|assignment)s?\b",
    re.IGNORECASE,
)


def _normalize_text(text: str) -> str:
    return (
        text.replace("％", "%")
        .replace("：", ":")
        .replace("（", "(")
        .replace("）", ")")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )


def build_syllabus_text(course: dict[str, Any]) -> str:
    """從課程 dict 彙整待分析的大綱與備註文本。"""
    if not isinstance(course, dict):
        return ""

    parts: list[str] = []
    seen: set[str] = set()
    for field in SYLLABUS_TEXT_FIELDS:
        raw = course.get(field)
        if raw is None:
            continue
        value = str(raw).strip()
        if not value or value in seen:
            continue
        seen.add(value)
        parts.append(f"{field}: {value}")
    return "\n".join(parts)


def _extract_grading_items(text: str) -> list[dict[str, Any]]:
    normalized = _normalize_text(text)
    segments = re.split(r"[\n、，,;；。|]+", normalized)

    grading: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int]] = set()

    for raw_seg in segments:
        seg = raw_seg.strip()
        if not seg or "%" not in seg:
            continue
        # 移除欄位名稱前綴（如 Contents: / CourseNotes:）
        seg = re.sub(
            r"^(?:Contents|CourseNotes|Objective|Syllabus|Outline|Grading|Evaluation)\s*:\s*",
            "",
            seg,
            flags=re.IGNORECASE,
        ).strip()
        seg = _BULLET_PREFIX_RE.sub("", seg).strip()
        seg = _GRADING_HEADER_RE.sub("", seg).strip()

        for match in _GRADING_ITEM_RE.finditer(seg):
            raw_item = match.group("item").strip()
            pct = int(match.group("pct"))
            if pct <= 0 or pct > 100:
                continue

            item = _BULLET_PREFIX_RE.sub("", raw_item).strip()
            item = _GRADING_HEADER_RE.sub("", item).strip()
            item = item.strip(" :：-–—/()（）")
            item = re.sub(r"(?:佔總成績|占總成績|佔比|占比|佔|占|約|為)$", "", item).strip()

            if not item or len(item) > 40:
                continue
            if any(hint in item for hint in _NON_GRADING_HINTS):
                continue

            key = (item.lower(), pct)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            grading.append({"item": item, "percent": pct})

    return grading


def _detect_flag(
    text: str,
    neg_re: re.Pattern[str],
    pos_re: re.Pattern[str],
) -> bool | None:
    if neg_re.search(text):
        return False
    if pos_re.search(text):
        return True
    return None


def _extract_highlights(
    course: dict[str, Any],
    grading: list[dict[str, Any]],
    has_midterm: bool | None,
    has_final: bool | None,
    has_group_project: bool | None,
) -> list[str]:
    highlights: list[str] = []

    if grading:
        top_items = "、".join(f"{g['item']} {g['percent']}%" for g in grading[:4])
        highlights.append(f"評分項目：{top_items}")

    exam_notes: list[str] = []
    if has_midterm is True:
        exam_notes.append("有期中考")
    elif has_midterm is False:
        exam_notes.append("無期中考")
    if has_final is True:
        exam_notes.append("有期末考")
    elif has_final is False:
        exam_notes.append("無期末考")
    if has_group_project is True:
        exam_notes.append("需分組報告/專題")
    elif has_group_project is False:
        exam_notes.append("無分組報告")
    if exam_notes:
        highlights.append("、".join(exam_notes))

    # 從 Objective / Contents / CourseNotes 取簡短重點句子
    for field in ("Objective", "Contents", "CourseNotes", "Syllabus", "Outline"):
        raw = str(course.get(field) or "").strip()
        if not raw:
            continue
        for line in re.split(r"[\n。]+", raw):
            cleaned = _BULLET_PREFIX_RE.sub("", line).strip()
            if len(cleaned) < 6:
                continue
            if "%" in cleaned or "％" in cleaned:
                continue
            if len(cleaned) > 60:
                cleaned = cleaned[:57].rstrip() + "..."
            if cleaned not in highlights:
                highlights.append(cleaned)
            if len(highlights) >= 5:
                return highlights

    return highlights[:5]


def extract_syllabus_rules(course: dict[str, Any]) -> dict[str, Any]:
    """使用規則式方法從單一課程 dict 萃取評分比例、考試/分組資訊與重點摘要。"""
    course_no = str(course.get("CourseNo") or "").strip().upper()
    course_name = str(course.get("CourseName") or "").strip()
    text = build_syllabus_text(course)
    normalized = _normalize_text(text)

    grading = _extract_grading_items(normalized)
    has_midterm = _detect_flag(normalized, _MIDTERM_NEG_RE, _MIDTERM_POS_RE)
    has_final = _detect_flag(normalized, _FINAL_NEG_RE, _FINAL_POS_RE)
    has_group_project = _detect_flag(normalized, _GROUP_NEG_RE, _GROUP_POS_RE)

    # 若 grading 項目已明確提及考試或分組，在未被否定詞排除的情況下補強旗標
    for entry in grading:
        item_name = entry["item"]
        if has_midterm is None and _MIDTERM_POS_RE.search(item_name):
            has_midterm = True
        if has_final is None and (
            _FINAL_POS_RE.search(item_name)
            or re.fullmatch(r"final", item_name.strip(), flags=re.IGNORECASE)
        ):
            has_final = True
        if has_group_project is None and _GROUP_POS_RE.search(item_name):
            has_group_project = True

    highlights = _extract_highlights(
        course,
        grading,
        has_midterm,
        has_final,
        has_group_project,
    )

    return {
        "course_no": course_no,
        "course_name": course_name,
        "grading": grading,
        "has_midterm": has_midterm,
        "has_final": has_final,
        "has_group_project": has_group_project,
        "highlights": highlights,
        "source": "rules",
    }


def _coerce_optional_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"true", "yes", "1", "是", "有"}:
        return True
    if text in {"false", "no", "0", "否", "無"}:
        return False
    return None


def _parse_llm_json(raw_reply: str) -> dict[str, Any] | None:
    if not raw_reply or not isinstance(raw_reply, str):
        return None

    cleaned = raw_reply.strip()
    # 移除常見 Markdown code fence
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, flags=re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    start = cleaned.find("{")
    end = cleaned.rfind("}") + 1
    if start == -1 or end <= start:
        return None

    try:
        parsed = json.loads(cleaned[start:end])
    except (json.JSONDecodeError, ValueError):
        return None

    if not isinstance(parsed, dict):
        return None

    grading: list[dict[str, Any]] = []
    raw_grading = parsed.get("grading")
    if isinstance(raw_grading, list):
        for entry in raw_grading:
            if not isinstance(entry, dict):
                continue
            item = str(entry.get("item") or "").strip()
            raw_pct = entry.get("percent")
            try:
                pct = int(round(float(raw_pct)))
            except (TypeError, ValueError):
                continue
            if item and 0 < pct <= 100:
                grading.append({"item": item, "percent": pct})

    highlights: list[str] = []
    raw_highlights = parsed.get("highlights")
    if isinstance(raw_highlights, list):
        for h in raw_highlights:
            text_h = str(h or "").strip()
            if text_h and text_h not in highlights:
                highlights.append(text_h)

    return {
        "grading": grading,
        "has_midterm": _coerce_optional_bool(parsed.get("has_midterm")),
        "has_final": _coerce_optional_bool(parsed.get("has_final")),
        "has_group_project": _coerce_optional_bool(parsed.get("has_group_project")),
        "highlights": highlights[:5],
    }


def _build_llm_prompt(course: dict[str, Any], text: str) -> str:
    course_no = str(course.get("CourseNo") or "").strip()
    course_name = str(course.get("CourseName") or "").strip()
    return (
        "你是一個大學課程大綱解析器。請根據以下課程大綱與備註內容，萃取結構化評分與修課重點。\n"
        "請嚴格回傳單一 JSON 物件，不要加任何說明文字或 Markdown 標記，欄位如下：\n"
        '- "grading": 陣列，每項為 {"item": "評分項目", "percent": 整數百分比}，若未提及則為 []\n'
        '- "has_midterm": true / false / null（是否有期中考，未提及填 null）\n'
        '- "has_final": true / false / null（是否有期末考，未提及填 null）\n'
        '- "has_group_project": true / false / null（是否需分組報告或團體專題，未提及填 null）\n'
        '- "highlights": 陣列，最多 5 條簡短繁體中文重點摘要\n\n'
        f"課號：{course_no}\n"
        f"課名：{course_name}\n"
        f"課程內容：\n{text}\n"
    )


def _needs_llm_enrichment(result: dict[str, Any]) -> bool:
    return (
        not result.get("grading")
        or result.get("has_midterm") is None
        or result.get("has_final") is None
        or result.get("has_group_project") is None
    )


def _get_cache_path(course_no: str, cache_dir: Path | None) -> Path:
    base_dir = Path(cache_dir) if cache_dir is not None else (ROOT_DIR / ".cache" / "syllabus")
    safe_no = re.sub(r"[^A-Za-z0-9_-]+", "_", course_no or "UNKNOWN").strip("_") or "UNKNOWN"
    return base_dir / f"{COURSE_SEMESTER}_{safe_no}.json"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp_path.replace(path)


async def _default_llm_call(prompt: str) -> str:
    try:
        from gemini_client import generate_text
    except Exception as e:
        logger.warning("無法載入 gemini_client.generate_text，略過 LLM 補強：%s", e)
        return ""
    return await generate_text(prompt)


def merge_course_details(
    course: dict[str, Any],
    details: dict[str, Any] | None,
) -> dict[str, Any]:
    """將 GET coursedetials 回傳的完整課綱資料合併進課程 dict（保留原有課號與課名）。"""
    merged = dict(course or {})
    if not isinstance(details, dict):
        return merged
    for key, value in details.items():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if key in {"CourseNo", "CourseName"} and merged.get(key):
            continue
        merged[key] = value
    return merged


async def _default_details_call(semester: str, course_no: str) -> dict[str, Any] | None:
    try:
        from course_api import fetch_course_details
    except Exception as exc:
        logger.warning("無法載入 course_api.fetch_course_details：%s", exc)
        return None
    return await fetch_course_details(semester, course_no)


async def analyze_syllabus(
    course: dict[str, Any],
    *,
    cache_dir: Path | None = None,
    use_llm: bool = True,
    force_refresh: bool = False,
    llm_fn: Callable[[str], Awaitable[str] | str] | None = None,
    fetch_details: bool = False,
    details_fn: Callable[[str, str], Awaitable[dict[str, Any] | None]] | None = None,
) -> dict[str, Any]:
    """解析課程大綱並搭配 coursedetials 完整大綱、LLM 補強與 .cache/ 快取。"""
    course_no = str(course.get("CourseNo") or "").strip().upper()
    working_course = dict(course)
    used_details_api = False

    if (fetch_details or details_fn is not None) and course_no:
        fetcher = details_fn if details_fn is not None else _default_details_call
        try:
            details_payload = fetcher(COURSE_SEMESTER, course_no)
            if inspect.isawaitable(details_payload):
                details_payload = await details_payload
            if isinstance(details_payload, dict) and details_payload:
                working_course = merge_course_details(working_course, details_payload)
                used_details_api = True
        except Exception as exc:
            logger.warning("呼叫 coursedetials 取得完整課綱失敗 (%s)：%s", course_no, exc)

    text = build_syllabus_text(working_course)
    content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    cache_path = _get_cache_path(course_no, cache_dir)

    if not force_refresh and cache_path.exists():
        try:
            cached_data = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached_data, dict) and cached_data.get("content_hash") == content_hash:
                hit = dict(cached_data)
                hit["cached"] = True
                return hit
        except Exception as e:
            logger.warning("讀取大綱快取失敗 (%s)，將重新解析：%s", cache_path, e)

    result = extract_syllabus_rules(working_course)

    if use_llm and text.strip() and _needs_llm_enrichment(result):
        caller = llm_fn if llm_fn is not None else _default_llm_call
        prompt = _build_llm_prompt(working_course, text)
        try:
            raw_reply = caller(prompt)
            if inspect.isawaitable(raw_reply):
                raw_reply = await raw_reply
        except Exception as e:
            logger.warning("LLM 課程大綱解析失敗，回退規則式結果：%s", e)
            raw_reply = ""

        llm_data = _parse_llm_json(raw_reply if isinstance(raw_reply, str) else "")
        if llm_data:
            if not result["grading"] and llm_data["grading"]:
                result["grading"] = llm_data["grading"]
            if result["has_midterm"] is None and llm_data["has_midterm"] is not None:
                result["has_midterm"] = llm_data["has_midterm"]
            if result["has_final"] is None and llm_data["has_final"] is not None:
                result["has_final"] = llm_data["has_final"]
            if result["has_group_project"] is None and llm_data["has_group_project"] is not None:
                result["has_group_project"] = llm_data["has_group_project"]
            if llm_data["highlights"]:
                merged_highlights: list[str] = list(result["highlights"])
                for h in llm_data["highlights"]:
                    if h not in merged_highlights:
                        merged_highlights.append(h)
                result["highlights"] = merged_highlights[:5]
            result["source"] = "rules+llm"

    result["semester"] = COURSE_SEMESTER
    result["content_hash"] = content_hash
    result["cached"] = False
    result["used_details_api"] = used_details_api

    try:
        _atomic_write_json(cache_path, result)
    except Exception as e:
        logger.warning("寫入大綱快取失敗 (%s)：%s", cache_path, e)

    return result


def _format_bool_flag(value: bool | None) -> str:
    if value is True:
        return "有"
    if value is False:
        return "無"
    return "未註明"


def format_syllabus_summary(result: dict[str, Any]) -> str:
    """將解析結果格式化為適合 Discord 顯示的摘要文字。"""
    course_name = str(result.get("course_name") or "").strip()
    course_no = str(result.get("course_no") or "").strip()

    if course_name and course_no:
        header = f"📘 **{course_name} ({course_no})** 大綱與評分重點"
    elif course_name:
        header = f"📘 **{course_name}** 大綱與評分重點"
    elif course_no:
        header = f"📘 **{course_no}** 大綱與評分重點"
    else:
        header = "📘 **課程大綱與評分重點**"

    lines = [header]

    grading = result.get("grading") or []
    if grading:
        grading_parts = [f"{g['item']} {g['percent']}%" for g in grading if "item" in g and "percent" in g]
        lines.append(f"• **評分比例**：{' / '.join(grading_parts)}")
    else:
        lines.append("• **評分比例**：未註明")

    midterm_str = _format_bool_flag(result.get("has_midterm"))
    final_str = _format_bool_flag(result.get("has_final"))
    group_str = _format_bool_flag(result.get("has_group_project"))
    lines.append(f"• **期中考**：{midterm_str}｜**期末考**：{final_str}｜**分組報告**：{group_str}")

    highlights = result.get("highlights") or []
    if highlights:
        lines.append("• **重點摘要**：")
        for item in highlights[:5]:
            lines.append(f"  - {item}")

    return "\n".join(lines)
