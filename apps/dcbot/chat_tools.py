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
    MAX_ATTACHMENT_BYTES,
    TAIPEI_TZ,
    download_moodle_file,
    fetch_token_assignment_detail,
    fetch_token_assignments,
    fetch_token_course_contents,
    fetch_token_courses,
    fetch_token_grades,
    fetch_token_notifications,
    fetch_token_submission_status,
    submit_token_assignment,
    upload_moodle_draft_file,
)
from mcp_tutorial import load_mcp_tutorial_video, mcp_setup_steps_text
from moodle_service import format_relative_time
from timetable_service import (
    default_store as default_timetable_store,
    fetch_class_timetable,
    find_course_conflicts,
    format_minutes,
    node_to_intervals,
    normalize_course,
)
from user_settings import (
    format_deadline_reminder_prefs,
    get_deadline_reminder_prefs,
    get_effective_semester,
    get_effective_timetable_theme,
    get_user_settings,
    parse_deadline_quiet_preset,
    parse_deadline_reminder_thresholds,
    upsert_user_settings,
    validate_daily_push_time,
    validate_semester,
    validate_student_id_suffix,
    validate_timetable_theme,
)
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
    "moodle_assignment_analysis",
    "class_timetable",
    "get_weather",
    "music_queue",
    "my_settings",
    "timetable_image",
    "schedule_combinations",
    "mcp_status",
    "mcp_setup_tutorial",
}
WRITE_TOOL_NAMES = {
    "add_tracking",
    "remove_tracking",
    "add_to_timetable",
    "remove_from_timetable",
    "music_play",
    "music_pause",
    "music_resume",
    "music_next",
    "music_stop",
    "music_volume",
    "update_settings",
    "apply_schedule_combination",
    "moodle_unbind",
    "mcp_issue_key",
    "mcp_tunnel",
    "moodle_submit_assignment",
    "set_timetable_background",
    "import_timetable_screenshot",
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
    "moodle_assignment_analysis": "作業分析",
    "music_queue": "待播清單",
    "my_settings": "我的設定",
    "timetable_image": "課表圖",
    "schedule_combinations": "候選排課",
    "mcp_status": "MCP 狀態",
    "mcp_setup_tutorial": "MCP 教學影片",
    "music_play": "播放音樂",
    "music_pause": "暫停音樂",
    "music_resume": "繼續播放",
    "music_next": "下一首",
    "music_stop": "停止音樂",
    "music_volume": "調整音量",
    "update_settings": "更新設定",
    "apply_schedule_combination": "套用排課組合",
    "moodle_unbind": "解除 Moodle 綁定",
    "mcp_issue_key": "領取 MCP KEY",
    "mcp_tunnel": "MCP Tunnel",
    "moodle_submit_assignment": "繳交作業",
    "set_timetable_background": "設定課表背景",
    "import_timetable_screenshot": "匯入課表截圖",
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

NOT_BOUND_MESSAGE = (
    "尚未綁定 Moodle。引導使用者點回覆下方的「🎓 前往綁定」按鈕開綁定面板，"
    "依三步驟完成：1) 開 SSO 登入頁登入學校帳號 2) 複製頁面連結（不要點）"
    "3) 貼回面板（手機可用面板裡的手機綁定網頁）。綁定後就能查作業、成績、通知與教材。"
)

# Moodle 資料以最新為準：作業／通知／成績只留 30 秒防連點重複查詢，
# 超過就重打 Moodle，不會拿到舊狀態。修課清單幾乎不變，保留 10 分鐘。
# 繳交作業／解除綁定後 clear_moodle_tool_cache() 立即失效，不會看到舊繳交狀態。
# key 一律含 Discord user id，只快取本人資料；結果附 fetched_at 標明資料時間。
MOODLE_CACHE_TTL_SECONDS = 30.0
MOODLE_COURSES_CACHE_TTL_SECONDS = 600.0
_moodle_courses_cache: dict[tuple[str, int], tuple[float, list]] = {}
_moodle_assignments_cache: dict[tuple[str, int, int, str], tuple[float, dict]] = {}
_moodle_result_cache: dict[tuple, tuple[float, dict]] = {}


def clear_moodle_tool_cache() -> None:
    """清掉 Moodle 工具快取（測試用）。"""
    _moodle_courses_cache.clear()
    _moodle_assignments_cache.clear()
    _moodle_result_cache.clear()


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
    """LLM 提出的寫入動作，等使用者按確認才執行。

    payload 只存主機端執行所需資料（附件 bytes、KEY 產生參數等），
    絕不進工具結果／記憶；summary/detail 是給使用者確認前看的摘要。
    """

    tool: str
    course_no: str = ""
    course_name: str = ""
    semester: str = ""
    course: dict = field(default_factory=dict)  # 加課表用的完整課程資料（不對外顯示）
    summary: str = ""
    detail: str = ""
    payload: dict = field(default_factory=dict)
    danger: bool = False

    @property
    def label(self) -> str:
        if self.summary:
            return self.summary
        name = self.course_name or self.course_no
        return f"{TOOL_LABELS.get(self.tool, self.tool)}：{name}（{self.course_no}）"

    def to_result(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": "pending_confirmation",
            "action": self.tool,
            "summary": self.label,
            "note": "已提出待確認動作，尚未執行；等使用者按確認按鈕，不可宣稱已完成。",
        }
        if self.course_no:
            result["course_no"] = self.course_no
            result["course_name"] = self.course_name
        if self.detail:
            result["detail"] = self.detail
        return result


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
            "查臺科大課程（關鍵字/教師/通識向度/星期節次/有空位/不衝堂），回名額，超額附志願序機率估算。找課、問位子、通識推薦用。",
            {
                "query": s("查詢文字如「作業系統」「週四下午不衝堂通識」"),
                "dimension": s("通識向度 A-F（可選）"),
                "day": s("星期 M/T/W/R/F/S/U（可選）"),
                "only_general": b("只找通識課"),
                "only_available": b("只找還有空位的課"),
                "limit": i("回傳筆數上限，預設 8，最多 15"),
                "semester": s("學期如1152（留空最新學期）"),
            },
            ["query"],
        ),
        decl(
            "my_timetable",
            "查使用者個人課表文字資料：哪天有什麼課、第幾節、總學分、衝堂。看課表本身用 timetable_image。",
            {
                "semester": s("學期如1152（留空最新學期）"),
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
            "查 Moodle 作業：截止＋繳交狀態（需綁定）。問作業/死線/待辦/有沒有交用，一次就夠，勿再查成績通知確認。",
            {
                "days": i("未來幾天內截止，預設 14"),
                "course_filter": s("課程關鍵字（可選）"),
                "semester": s("學期如1152，all=歷年（留空最新學期）"),
            },
        ),
        decl(
            "moodle_grades",
            "查 Moodle 成績（需綁定，預設最新學期）。",
            {
                "course_filter": s("課程關鍵字（可選）"),
                "semester": s("學期如1152，all=歷年（留空最新學期）"),
            },
        ),
        decl(
            "moodle_notifications",
            "查 Moodle 站內通知（需綁定）。",
            {
                "limit": i("筆數，預設 10，最多 30"),
                "unread_only": b("只看未讀"),
                "semester": s("學期如1152，all=歷年（留空最新學期）"),
            },
        ),
        decl(
            "moodle_course_materials",
            "列 Moodle 教材清單（需綁定）；未指定課程先列修課清單。",
            {
                "course_filter": s("課程關鍵字（可選）"),
                "course_id": i("課程編號（可選）"),
                "semester": s("學期如1152，all=歷年（留空最新學期）"),
            },
        ),
        decl(
            "moodle_read_material",
            "下載讀 Moodle 教材內容（PDF/PPTX/DOCX/XLSX/XLS/ZIP目錄/TXT/CSV/JSON/YAML/程式碼，需綁定），回抽出文字；試算表回工作表文字表格。",
            {
                "filename": s("檔名或關鍵字，例如「Lecture 4」"),
                "course_filter": s("課程關鍵字（可選）"),
                "course_id": i("課程編號（可選）"),
                "semester": s("學期如1152，all=歷年（留空最新學期）"),
            },
            ["filename"],
        ),
        decl(
            "class_timetable",
            "查使用者班級全班課表（需已設定系級）。",
            {"semester": s("學期如1152（可選）")},
        ),
        decl(
            "get_weather",
            "查天氣與預報（溫度/降雨機率/濕度/風速）。問天氣、下雨、帶傘用；未指定地點預設台北。",
            {
                "location": s("地點如「台北」（留空預設台北）"),
                "days": i("預報天數，預設 4，最多 7"),
            },
        ),
        decl(
            "add_tracking",
            "提出加追蹤待確認（按確認才生效）。需課號，可先 search_courses。",
            {"course_no": s("課號如CS3001301")},
            ["course_no"],
        ),
        decl(
            "remove_tracking",
            "提出取消追蹤待確認（按確認才生效）。",
            {"course_no": s("課號")},
            ["course_no"],
        ),
        decl(
            "add_to_timetable",
            "提出加課表待確認（按確認才生效）。需課號。",
            {"course_no": s("課號")},
            ["course_no"],
        ),
        decl(
            "remove_from_timetable",
            "提出移出課表待確認（按確認才生效）。",
            {"course_no": s("課號")},
            ["course_no"],
        ),
        decl(
            "moodle_assignment_analysis",
            "分析 Moodle 作業：要求、格式、截止、解題步驟（需綁定）。先 moodle_assignments 找作業；只給思路不代寫。",
            {
                "assignment_name": s("作業關鍵字（可選）"),
                "course_filter": s("課程關鍵字（可選）"),
                "assignment_id": i("作業編號（可選）"),
                "course_id": i("課程編號（可選）"),
                "semester": s("學期如1152，all=歷年（留空最新學期）"),
            },
        ),
        decl(
            "music_queue",
            "看播放中/待播清單/音量（唯讀，私訊不可用）。",
            {},
        ),
        decl(
            "music_play",
            "提出播放/點歌待確認（影響全頻道，按確認才播）。支援歌名、YouTube 連結、播放清單；私訊不可播。",
            {"query": s("歌名關鍵字或 YouTube 網址")},
            ["query"],
        ),
        decl("music_pause", "提出暫停音樂待確認（按確認才生效）。", {}),
        decl("music_resume", "提出繼續播放待確認（按確認才生效）。", {}),
        decl("music_next", "提出跳下一首待確認（按確認才生效）。", {}),
        decl(
            "music_stop",
            "提出停止音樂待確認（按確認才生效）；leave=true 一併離開頻道。",
            {"leave": b("是否離開語音頻道")},
        ),
        decl(
            "music_volume",
            "提出調整音量待確認（按確認才生效）。",
            {"volume_percent": i("音量百分比 0-150")},
            ["volume_percent"],
        ),
        decl(
            "my_settings",
            "看使用者目前設定：學籍、學期、課表主題、外校過濾、推播、Moodle 死線提醒（唯讀）。",
            {},
        ),
        decl(
            "update_settings",
            "提出更新設定待確認動作（按確認才生效）。只填要改的欄位。"
            "學籍填口語系級如「電機三甲」；主題 dark/light/mono/morandi/sakura 或中文名；"
            "推播時間 07:00/07:30/08:00 或 off 關閉。"
            "死線提醒：使用者說「作業提前一天提醒我就好」填 deadline_reminder_thresholds=「1天前」；"
            "「不要提醒我作業」填 deadline_reminder_enabled=false；"
            "「半夜不要吵我」填 deadline_quiet_hours=「23:00-08:00」；"
            "「逾期作業每週整理給我」填 deadline_overdue_digest=true。",
            {
                "academic": s("系級如「電機三甲」「資工四」（可選）"),
                "semester": s("學期如1152（可選）"),
                "timetable_theme": s("課表主題（可選）"),
                "exclude_external": b("是否排除外校課（可選）"),
                "daily_push_time": s("早安推播時間或 off（可選）"),
                "student_id_suffix": s("學號後兩碼（可選）"),
                "deadline_reminder_enabled": b("Moodle 死線提醒總開關（可選）"),
                "deadline_reminder_thresholds": s(
                    "死線提前提醒時間點，可複選：3天前/1天前/3小時前/1小時前，逗號分隔；none=不提前提醒（可選）"
                ),
                "deadline_overdue_digest": b("逾期未繳每週彙整開關（可選）"),
                "deadline_quiet_hours": s(
                    "死線提醒安靜時段：off 或 00:00-07:00/23:00-08:00/22:00-07:00（可選）"
                ),
            },
        ),
        decl(
            "timetable_image",
            "使用者要看課表時用：產生週課表圖附在回覆（唯讀），會套用已設定的背景圖。",
            {"semester": s("學期如1152（可選）")},
        ),
        decl(
            "schedule_combinations",
            "候選排課：依偏好產生不衝堂 Top 組合（唯讀）。course_nos 留空用候選清單。",
            {
                "course_nos": s("課號清單，逗號分隔（可選）"),
                "avoid_early": b("避開早八"),
                "compact": b("課程集中"),
                "keep_lunch": b("保留午休"),
                "free_friday": b("週五盡量空"),
            },
        ),
        decl(
            "apply_schedule_combination",
            "提出套用排課組合待確認：組合課程加入課表（按確認才生效），course_nos 用 schedule_combinations 結果。",
            {"course_nos": s("要加入的課號，逗號分隔")},
            ["course_nos"],
        ),
        decl(
            "moodle_unbind",
            "提出解除 Moodle 綁定待確認（危險：查不到作業成績、提醒停止；按確認才生效）。",
            {},
        ),
        decl(
            "mcp_status",
            "看 MCP 狀態：KEY（只回末四碼）、綁定、網址（唯讀）。",
            {},
        ),
        decl(
            "mcp_setup_tutorial",
            "使用者問 MCP 設定／怎麼連／教學／影片，或 Gemini／ChatGPT／Claude 連接器設定時用："
            "附 Gemini 設定 MCP 教學影片，回步驟摘要與固定網址；影片不存在回文字教學。",
            {},
        ),
        decl(
            "mcp_issue_key",
            "提出領取/重新產生 MCP KEY 待確認（按確認才產生，只顯示一次，舊 KEY 立即失效）。",
            {},
        ),
        decl(
            "mcp_tunnel",
            "提出開關 MCP Tunnel 待確認（僅管理員）。action=start/stop。",
            {"action": s("start 或 stop")},
            ["action"],
        ),
        decl(
            "moodle_submit_assignment",
            "提出繳交 Moodle 作業待確認（最高確認：先顯示課程/作業/檔案摘要，按確認才繳交）。"
            "只用本輪附件，沒附件請使用者先附，不可自行產生檔案。",
            {
                "assignment_name": s("作業關鍵字（可選）"),
                "course_filter": s("課程關鍵字（可選）"),
                "assignment_id": i("作業編號（可選）"),
                "course_id": i("課程編號（可選）"),
                "semester": s("學期如1152，all=歷年（留空最新學期）"),
                "filename": s("要繳交的附件檔名（多個附件時指定，可選）"),
                "text": s("線上文字繳交內容（只有使用者明說要繳這段文字時才填，可選）"),
            },
        ),
        decl(
            "set_timetable_background",
            "提出把本輪附件圖片設為課表背景待確認（按確認才生效）。"
            "只有使用者明確說設為課表背景／換背景時才呼叫；只附圖沒明說不要呼叫，"
            "說匯入課表是 import_timetable_screenshot，不要混淆。"
            "只用本輪附件，支援 PNG/JPG/WebP、8MB 內，沒附件請使用者先附圖。",
            {"filename": s("要設為背景的附件檔名（多張圖時指定，可選）")},
        ),
        decl(
            "import_timetable_screenshot",
            "辨識本輪附件的課表截圖（TAT 等）並提出匯入個人課表待確認（按確認才匯入）。"
            "使用者附課表截圖並明說匯入課表／匯入時呼叫，不要要求他提供課號，"
            "也不要扯設背景。回傳比對成功 matched 與對不到 unmatched 分開列，"
            "unmatched 明說未匯入。只用本輪附件，支援 PNG/JPG/WebP、8MB 內。",
            {"filename": s("要匯入的截圖檔名（多張圖時指定，可選）")},
        ),
    ]
    return [types.Tool(function_declarations=declarations)]


# ---------------------------------------------------------------------------
# 教材文字抽取（PDF / PPTX / DOCX / XLSX / XLS / ZIP / TXT）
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
        guild_id: int | None = None,
        member: Any = None,
        is_admin: bool = False,
        display_name: str = "",
        attachments: list[tuple[str, bytes, str]] | None = None,
        voice_manager: Any = None,
        candidate_store: Any = None,
        mcp_key_store: Any = None,
        tunnel_manager: Any = None,
        mcp_tutorial_path: Path | str | None = None,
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
        # 對話情境（音樂/MCP/繳交用）：私訊 guild_id 為 None
        self.guild_id = guild_id
        self.member = member
        self.is_admin = bool(is_admin)
        self.display_name = display_name or "我"
        # 本輪對話使用者附的附件 (檔名, bytes, mime)，繳交作業唯一檔案來源
        self.attachments = list(attachments or [])
        self._voice_manager = voice_manager
        self._candidate_store = candidate_store
        self._mcp_key_store = mcp_key_store
        self._tunnel_manager = tunnel_manager
        self._mcp_tutorial_path = mcp_tutorial_path
        # 唯讀工具產生的附圖（課表圖），由 bot 附在回覆
        self.output_files: list[tuple[str, bytes]] = []

    @property
    def voice_manager(self):
        if self._voice_manager is None:
            from voice_service import voice_manager

            self._voice_manager = voice_manager
        return self._voice_manager

    @property
    def candidate_store(self):
        if self._candidate_store is None:
            from candidate_planner import default_candidate_store

            self._candidate_store = default_candidate_store
        return self._candidate_store

    @property
    def mcp_key_store(self):
        if self._mcp_key_store is None:
            from mcp_keys import default_mcp_key_store

            self._mcp_key_store = default_mcp_key_store
        return self._mcp_key_store

    @property
    def tunnel_manager(self):
        if self._tunnel_manager is None:
            from mcp_admin import tunnel_manager

            self._tunnel_manager = tunnel_manager
        return self._tunnel_manager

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
        """沒指定學期一律以最新學期（系統 COURSE_SEMESTER）為主。"""
        return str(override or "").strip() or self._semester or COURSE_SEMESTER

    def _moodle_credentials(self) -> tuple[str, int, str] | None:
        self.moodle_store.reload()
        binding = self.moodle_store.get_binding(self.user_id)
        if binding is None or not binding.moodle_userid:
            return None
        token = self.moodle_store.get_decrypted_secret(self.user_id)
        return token, int(binding.moodle_userid), binding.base_url

    async def _moodle_courses(self, token: str, moodle_uid: int, base_url: str) -> list:
        """修課清單（10 分鐘快取）；52 門課每次重打 Moodle 是主要延遲之一。"""
        key = (self.user_id, int(moodle_uid))
        cached = _moodle_courses_cache.get(key)
        if cached and time.monotonic() - cached[0] < MOODLE_COURSES_CACHE_TTL_SECONDS:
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


    # -- 學期判定：沒指定一律最新學期 ---------------------------------------
    @staticmethod
    def _semester_of_timestamp(ts: float | int | None) -> str | None:
        """依台灣學年制把時間戳換成學期代碼（8-1月=上學期、2-7月=下學期）。"""
        if not ts:
            return None
        dt = datetime.fromtimestamp(int(ts), tz=TAIPEI_TZ)
        if dt.month >= 8:
            return f"{dt.year - 1911}1"
        if dt.month == 1:
            return f"{dt.year - 1 - 1911}1"
        return f"{dt.year - 1 - 1911}2"

    @classmethod
    def _course_semester(cls, course: Any) -> str | None:
        return cls._semester_of_timestamp(getattr(course, "startdate", 0))

    def _scope_courses(
        self, courses: list, semester_arg: Any = ""
    ) -> tuple[list, str]:
        """依學期篩課程：留空=最新學期、all/全部/歷年=全部、代碼=該學期。

        回傳 (篩後課程, 學期標籤)。最新學期依課程 startdate 判定，
        不用天數近似；判定不出來時退回近期課程並標系統最新學期。
        """
        arg = str(semester_arg or "").strip()
        visible = [c for c in courses if getattr(c, "visible", True)] or list(courses)
        if arg.lower() in {"all", "全部", "歷年", "所有"}:
            return list(visible), "全部歷年"
        if re.fullmatch(r"\d{3}[12]", arg):
            scoped = [c for c in visible if self._course_semester(c) == arg]
            return scoped, arg
        semesters = [sem for c in visible if (sem := self._course_semester(c))]
        if not semesters:
            return self._recent_courses(visible, datetime.now(TAIPEI_TZ)), COURSE_SEMESTER
        latest = max(semesters)
        scoped = [c for c in visible if self._course_semester(c) == latest]
        scoped.sort(key=lambda c: getattr(c, "startdate", 0) or 0, reverse=True)
        return scoped, latest

    async def _cached_moodle_result(self, key: tuple, producer) -> dict[str, Any]:
        cached = _moodle_result_cache.get(key)
        if cached and time.monotonic() - cached[0] < MOODLE_CACHE_TTL_SECONDS:
            result = copy.deepcopy(cached[1])
            result["cached"] = True
            return result
        result = await producer()
        if isinstance(result, dict) and result.get("status") not in {"not_bound", "not_found"}:
            _moodle_result_cache[key] = (time.monotonic(), copy.deepcopy(result))
        return result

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
        search_semester = self.semester(str(args.get("semester") or ""))
        q = query_from_parsed(
            parsed,
            only_available=bool(args.get("only_available")),
            exclude_slots=exclude_slots,
            exclude_external=bool(cfg.get("exclude_external", False)),
            user_grade=str(cfg.get("grade") or ""),
            semester=search_semester,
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
            "semester": search_semester,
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
        semester_arg = str(args.get("semester") or "").strip()
        cache_key = (self.user_id, int(moodle_uid), days, course_filter, semester_arg)
        cached = _moodle_assignments_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < MOODLE_CACHE_TTL_SECONDS:
            result = copy.deepcopy(cached[1])
            result["cached"] = True
            return result
        now = datetime.now(TAIPEI_TZ)
        all_courses = await self._moodle_courses(token, moodle_uid, base_url)
        courses, semester_label = self._scope_courses(all_courses, semester_arg)
        if course_filter:
            courses = [
                c for c in courses
                if course_filter in c.fullname.lower() or course_filter in c.shortname.lower()
            ]
        if not courses:
            return {
                "semester": semester_label, "count": 0, "assignments": [],
                "message": f"{semester_label} 學期找不到符合的 Moodle 課程。",
            }
        raw = await fetch_token_assignments(token, [c.course_id for c in courses], base_url=base_url)
        min_cut = now - timedelta(days=30)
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
        picked = picked[:40]
        semaphore = asyncio.Semaphore(8)

        async def _status(assign_id: int) -> bool | None:
            if not assign_id:
                return None
            async with semaphore:
                return await fetch_token_submission_status(token, assign_id, base_url=base_url)

        statuses = await asyncio.gather(
            *(_status(int(a.get("id") or 0)) for _due, a in picked)
        )
        items = []
        for (due_local, a), submitted in zip(picked, statuses):
            items.append({
                "assignment_id": int(a.get("id") or 0),
                "course_id": int(a.get("course_id") or 0),
                "course_name": a.get("course_name", ""),
                "name": a.get("name", ""),
                "due_at": due_local.strftime("%Y-%m-%d %H:%M"),
                "relative": format_relative_time(due_local, now),
                "overdue": due_local < now,
                "due_within_7d": now <= due_local <= now + timedelta(days=7),
                "submitted": submitted,
                "submission_status": (
                    "已繳交" if submitted is True
                    else "未繳交" if submitted is False
                    else "未知"
                ),
            })
        # 重點摘要：未繳優先（逾期→7天內→其他），已繳只留名稱清單，不整包丟 LLM
        unsubmitted = [i for i in items if i["submitted"] is False]
        unknown = [i for i in items if i["submitted"] is None]
        submitted_items = [i for i in items if i["submitted"] is True]
        urgent = [i for i in unsubmitted if i["overdue"] or i["due_within_7d"]]
        other_unsubmitted = [i for i in unsubmitted if i not in urgent]
        result = {
            "semester": semester_label,
            "summary": {
                "unsubmitted": len(unsubmitted),
                "overdue_unsubmitted": sum(1 for i in unsubmitted if i["overdue"]),
                "due_within_7d_unsubmitted": sum(1 for i in unsubmitted if i["due_within_7d"]),
                "submitted": len(submitted_items),
                "unknown_status": len(unknown),
                "most_urgent": (
                    f"{urgent[0]['course_name']}「{urgent[0]['name']}」{urgent[0]['relative']}"
                    if urgent else None
                ),
            },
            "urgent_assignments": urgent[:10],
            "other_unsubmitted": other_unsubmitted[:10],
            "unknown_status_assignments": unknown[:5],
            "submitted_names": [
                f"{i['course_name']}「{i['name']}」" for i in submitted_items[:10]
            ],
            "count": len(items),
            "unsubmitted_count": len(unsubmitted),
            "submitted_count": len(submitted_items),
            "courses_checked": len(courses),
            "total_courses": len(all_courses),
            "fetched_at": now.strftime("%Y-%m-%d %H:%M"),
            "cached": False,
            "note": "回答先講結論（幾份未繳、最急哪份），再條列 urgent，不要逐項複誦全部。",
        }
        _moodle_assignments_cache[cache_key] = (time.monotonic(), copy.deepcopy(result))
        return result


    async def moodle_grades(self, args: dict[str, Any]) -> dict[str, Any]:
        creds = self._moodle_credentials()
        if creds is None:
            return {"status": "not_bound", "message": NOT_BOUND_MESSAGE}
        token, moodle_uid, base_url = creds
        course_filter = str(args.get("course_filter") or "").strip().lower()
        semester_arg = str(args.get("semester") or "").strip()
        cache_key = ("grades", self.user_id, int(moodle_uid), course_filter, semester_arg)

        async def _produce() -> dict[str, Any]:
            all_courses = await self._moodle_courses(token, moodle_uid, base_url)
            courses, semester_label = self._scope_courses(all_courses, semester_arg)
            if course_filter:
                courses = [
                    c for c in courses
                    if course_filter in c.fullname.lower() or course_filter in c.shortname.lower()
                ]
            courses = courses[:15]
            results = await asyncio.gather(
                *(fetch_token_grades(token, c.course_id, moodle_uid, base_url=base_url) for c in courses),
                return_exceptions=True,
            )
            out = []
            total_items = 0
            for course, res in zip(courses, results):
                if isinstance(res, Exception):
                    continue
                # 只回有分數的項目，每課截 8 筆，重點優先不整包丟
                items = [
                    {
                        "item": g.get("itemname", ""),
                        "grade": g.get("gradeformatted", ""),
                        "percent": g.get("percentageformatted", ""),
                    }
                    for g in res
                    if g.get("gradeformatted") and g.get("gradeformatted") != "-"
                ][:8]
                if items or course_filter:
                    out.append({"course_name": course.fullname, "items": items})
                    total_items += len(items)
            return {
                "semester": semester_label,
                "summary": {"courses_with_grades": len(out), "graded_items": total_items},
                "course_count": len(out),
                "courses": out[:12],
                "fetched_at": datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d %H:%M"),
                "cached": False,
                "note": "回答先講結論（哪幾門有新成績），再條列重點，不要逐項複誦。",
            }

        return await self._cached_moodle_result(cache_key, _produce)


    async def moodle_notifications(self, args: dict[str, Any]) -> dict[str, Any]:
        creds = self._moodle_credentials()
        if creds is None:
            return {"status": "not_bound", "message": NOT_BOUND_MESSAGE}
        token, moodle_uid, base_url = creds
        limit = _clamp_int(args.get("limit", 10), 10, 1, 30)
        unread_only = bool(args.get("unread_only"))
        semester_arg = str(args.get("semester") or "").strip()
        cache_key = ("notifications", self.user_id, int(moodle_uid), limit, unread_only, semester_arg)

        async def _produce() -> dict[str, Any]:
            # 最新學期標籤依修課課程判定；通知依建立時間所屬學期篩
            all_courses = await self._moodle_courses(token, moodle_uid, base_url)
            _scoped, semester_label = self._scope_courses(all_courses, semester_arg)
            raw = await fetch_token_notifications(
                token, moodle_uid, limit=max(limit, 30), base_url=base_url
            )
            items = []
            for n in raw:
                created = n.get("timecreated")
                if semester_label != "全部歷年" and created is not None:
                    if self._semester_of_timestamp(created.timestamp()) != semester_label:
                        continue
                items.append({
                    "subject": n.get("subject", ""),
                    "message": str(n.get("message") or "")[:200],
                    "created_at": (
                        created.astimezone(TAIPEI_TZ).strftime("%Y-%m-%d %H:%M")
                        if created else None
                    ),
                    "read": bool(n.get("read")),
                })
            unread = [i for i in items if not i["read"]]
            recent_read = [i for i in items if i["read"]][:5]
            shown = unread[:limit] if unread_only else (unread + recent_read)[:limit]
            return {
                "semester": semester_label,
                "summary": {"unread": len(unread), "total_in_semester": len(items)},
                "count": len(shown),
                "unread_notifications": unread[:limit],
                "recent_read_notifications": [] if unread_only else recent_read,
                "notifications": shown,
                "fetched_at": datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d %H:%M"),
                "cached": False,
                "note": "回答先講結論（幾則未讀、最重要哪則），再條列未讀重點，不要逐項複誦。",
            }

        return await self._cached_moodle_result(cache_key, _produce)

    async def _moodle_target_courses(self, args: dict[str, Any], *, expand_all: bool = False):
        creds = self._moodle_credentials()
        if creds is None:
            return None, None
        token, moodle_uid, base_url = creds
        all_courses = await self._moodle_courses(token, moodle_uid, base_url)
        scoped, semester_label = self._scope_courses(all_courses, args.get("semester"))
        course_id = args.get("course_id")
        course_filter = str(args.get("course_filter") or "").strip().lower()
        if course_id not in (None, ""):
            try:
                cid = int(course_id)
            except (TypeError, ValueError):
                cid = -1
            target = [c for c in scoped if c.course_id == cid]
        elif course_filter:
            target = [
                c for c in scoped
                if course_filter in c.fullname.lower() or course_filter in c.shortname.lower()
            ]
        elif expand_all:
            target = scoped[:12]
        else:
            target = []
        return (token, moodle_uid, base_url), (scoped, target, semester_label)

    async def moodle_course_materials(self, args: dict[str, Any]) -> dict[str, Any]:
        creds, picked = await self._moodle_target_courses(args)
        if creds is None:
            return {"status": "not_bound", "message": NOT_BOUND_MESSAGE}
        token, _uid, base_url = creds
        all_courses, target, semester_label = picked
        if not target:
            return {
                "semester": semester_label,
                "courses": [
                    {"course_id": c.course_id, "course_name": c.fullname} for c in all_courses[:20]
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
            total_items = 0
            for sec in res:
                mods = [
                    {
                        "name": m.get("name", ""),
                        "modname": m.get("modname", ""),
                        "files": (m.get("files") or [])[:5],
                    }
                    for m in sec.get("modules") or []
                    if m.get("files") or m.get("modname") in {"resource", "folder", "url", "page"}
                ]
                total_items += len(mods)
                if mods and len(sections) < 8:
                    sections.append({"section": sec.get("name", ""), "items": mods[:8]})
            out.append({
                "course_id": course.course_id,
                "course_name": course.fullname,
                "total_items": total_items,
                "sections": sections,
                "truncated": total_items > sum(len(x["items"]) for x in sections),
            })
        return {
            "semester": semester_label,
            "course_count": len(out),
            "courses": out,
            "note": "教材清單已截斷，回答挑重點，不要逐項複誦。",
        }

    async def moodle_read_material(self, args: dict[str, Any]) -> dict[str, Any]:
        filename = str(args.get("filename") or "").strip()
        if not filename:
            return {"error": "filename 不可為空"}
        creds, picked = await self._moodle_target_courses(args, expand_all=True)
        if creds is None:
            return {"status": "not_bound", "message": NOT_BOUND_MESSAGE}
        token, _uid, base_url = creds
        _all, target, semester_label = picked
        if not target:
            return {"status": "not_found", "semester": semester_label, "message": f"{semester_label} 學期找不到符合的 Moodle 課程。"}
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
            "semester": semester_label,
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
                "message": "尚未設定系級。引導使用者點回覆下方的「⚙️ 前往設定」按鈕設定學籍，之後就能查班級課表。",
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

    # -- 音樂（查詢唯讀；播放類在 prepare_write） ------------------------------
    def _music_context_error(self) -> dict[str, Any] | None:
        if self.guild_id is None:
            return {
                "status": "dm_not_supported",
                "message": "私訊無法播音樂。請到伺服器頻道 @我，並先加入語音頻道，再說要播什麼。",
            }
        from config import is_voice_enabled

        if not is_voice_enabled():
            return {
                "status": "voice_disabled",
                "message": "目前部署環境未開放語音連線，音樂功能無法使用。",
            }
        return None

    async def music_queue(self, args: dict[str, Any]) -> dict[str, Any]:
        err = self._music_context_error()
        if err:
            return err
        snap = self.voice_manager.get_queue_snapshot(int(self.guild_id))
        def _track(t: Any) -> dict[str, Any] | None:
            if t is None:
                return None
            return {
                "title": getattr(t, "title", str(t)),
                "duration": t.formatted_duration() if hasattr(t, "formatted_duration") else "",
            }
        return {
            "connected": bool(snap.get("connected")),
            "is_playing": bool(snap.get("is_playing")),
            "is_paused": bool(snap.get("is_paused")),
            "volume_percent": round(float(snap.get("volume") or 0) * 100),
            "current_track": _track(snap.get("current_track")),
            "queue": [_track(t) for t in (snap.get("music_queue") or [])[:20]],
            "queue_count": len(snap.get("music_queue") or []),
        }

    # -- 設定 -----------------------------------------------------------------
    async def my_settings(self, args: dict[str, Any]) -> dict[str, Any]:
        cfg = self.settings()
        return {
            "academic": cfg.get("dept_label") or "",
            "edu_code": cfg.get("edu_code") or "",
            "open_class": cfg.get("open_class") or "",
            "grade": cfg.get("grade") or "",
            "student_id_suffix": cfg.get("student_id_suffix") or "",
            "semester": cfg.get("semester") or "",
            "effective_semester": self.semester(),
            "timetable_theme": get_effective_timetable_theme(cfg),
            "exclude_external": bool(cfg.get("exclude_external")),
            "daily_push_time": cfg.get("daily_push_time") or "",
            "deadline_reminder": format_deadline_reminder_prefs(get_deadline_reminder_prefs(cfg)),
            "configured": bool(cfg.get("edu_code")),
        }

    # -- 課表圖 ---------------------------------------------------------------
    async def timetable_image(self, args: dict[str, Any]) -> dict[str, Any]:
        semester = self.semester(str(args.get("semester") or ""))
        self.timetable_store.reload()
        courses = self.timetable_store.get_courses(self.user_id, semester=semester)
        if not courses:
            return {
                "status": "empty",
                "semester": semester,
                "message": f"{semester} 學期課表是空的，先加課或用 /課表 帶入必修。",
            }
        from timetable_renderer import PIL_AVAILABLE, load_background_image, render_weekly_timetable

        total_credits = 0.0
        text_summary = []
        for raw in courses:
            c = normalize_course(raw)
            try:
                total_credits += float(c["credit"])
            except (TypeError, ValueError):
                pass
            text_summary.append(
                f"{c['course_name']}（{c['node']}，{c['room']}）" if c.get("room")
                else f"{c['course_name']}（{c['node']}）"
            )

        def _fallback(reason: str) -> dict[str, Any]:
            # 圖片產生失敗：回文字摘要讓模型照著回答，並說明沒附圖的原因
            return {
                "status": "image_failed",
                "semester": semester,
                "course_count": len(courses),
                "total_credits": total_credits,
                "courses_text": text_summary,
                "message": f"課表圖產生失敗（{reason}），沒有附圖；請用 courses_text 以文字條列課表並向使用者說明。",
            }

        if not PIL_AVAILABLE:
            return _fallback("主機缺少繪圖套件")
        try:
            buf = await asyncio.to_thread(
                render_weekly_timetable,
                courses,
                title=f"{self.display_name} 的個人課表",
                subtitle=f"{semester} 學期｜共 {len(courses)} 門課｜{total_credits:g} 學分",
                theme=get_effective_timetable_theme(self.settings()),
                background_image=load_background_image(self.user_id),
            )
        except Exception:
            logger.exception("課表圖產生失敗，改回文字摘要")
            return _fallback("繪圖時發生錯誤")
        png = buf.getvalue() if hasattr(buf, "getvalue") else bytes(buf)
        if not png:
            return _fallback("繪圖結果為空")
        self.output_files.append((f"timetable_{semester}.png", png))
        return {
            "status": "image_attached",
            "semester": semester,
            "course_count": len(courses),
            "total_credits": total_credits,
            "message": "課表圖已附在回覆，文字只給一句簡短摘要，不要逐門複誦。",
        }

    # -- 候選排課 -------------------------------------------------------------
    async def schedule_combinations(self, args: dict[str, Any]) -> dict[str, Any]:
        from candidate_planner import SchedulePrefs, generate_top_combinations

        semester = self.semester()
        course_nos = [
            c.strip().upper()
            for c in re.split(r"[,\s，、]+", str(args.get("course_nos") or ""))
            if c.strip()
        ]
        candidates: list[dict[str, Any]] = []
        if course_nos:
            fetched = await asyncio.gather(
                *(self._fetch_course_by_no(no, semester) for no in course_nos[:15]),
                return_exceptions=True,
            )
            for no, live in zip(course_nos[:15], fetched):
                if isinstance(live, Exception) or not live:
                    continue
                candidates.append({
                    "course_no": no,
                    "course_name": live.get("CourseName", ""),
                    "node": live.get("Node", ""),
                    "room": live.get("ClassRoomNo", ""),
                    "teacher": live.get("CourseTeacher", ""),
                    "credit": live.get("CreditPoint", 0),
                })
        else:
            candidates = self.candidate_store.list_candidates(self.user_id, semester=semester)
        if not candidates:
            return {
                "status": "empty",
                "semester": semester,
                "message": "候選清單是空的。先告訴我要排哪幾門課（課號），或到 /課表 候選排課加入候選。",
            }
        prefs = SchedulePrefs(
            avoid_early=bool(args.get("avoid_early")),
            compact=bool(args.get("compact")),
            keep_lunch=bool(args.get("keep_lunch")),
            free_friday=bool(args.get("free_friday")),
        )
        base = self.timetable_store.get_courses(self.user_id, semester=semester)
        combos = generate_top_combinations(candidates, base_courses=base, prefs=prefs, top_k=3)
        return {
            "semester": semester,
            "prefs": prefs.active_labels(),
            "candidate_count": len(candidates),
            "combinations": [
                {
                    "rank": c["rank"],
                    "course_nos": c["course_nos"],
                    "courses": [
                        {"course_no": x["course_no"], "course_name": x["course_name"], "node": x["node"]}
                        for x in c["courses"]
                    ],
                    "metrics": c.get("metrics") or {},
                }
                for c in combos
            ],
            "message": "套用某組請說「套用第 N 組」，會跳確認按鈕才加入課表。" if combos else "排不出不衝堂組合，可能候選課彼此或與現有課表衝堂。",
        }

    # -- MCP 狀態 -------------------------------------------------------------
    async def mcp_status(self, args: dict[str, Any]) -> dict[str, Any]:
        from mcp_admin import check_mcp_health

        healthy = await asyncio.to_thread(check_mcp_health)
        tunnel = self.tunnel_manager
        display = getattr(tunnel, "display_url", None) or (tunnel.url if getattr(tunnel, "running", False) else None)
        url = f"{display}/mcp" if display else None
        self.moodle_store.reload()
        return {
            "tunnel_kind": "ngrok",
            "url_fixed": True,
            "tunnel_running": bool(getattr(tunnel, "running", False)),
            "missing_config": getattr(tunnel, "missing_config", ""),
            "key_issued": self.mcp_key_store.has_key(self.user_id),
            "key_hint": f"••••{self.mcp_key_store.key_hint(self.user_id)}" if self.mcp_key_store.has_key(self.user_id) else "",
            "moodle_bound": self.moodle_store.get_binding(self.user_id) is not None,
            "server_healthy": bool(healthy),
            "mcp_url": url,
            "is_admin": self.is_admin,
            "note": "完整 KEY 不會顯示；遺失請重新產生（舊 KEY 立即失效）。ngrok 固定網址、重開不變（免費版有瀏覽器警告頁，連接器連不上可能因此）；missing_config 非空時 tunnel 無法啟動，需管理員在主機 .env 補上 NGROK_AUTHTOKEN／NGROK_DOMAIN 後重啟機器人。",
        }

    async def mcp_setup_tutorial(self, args: dict[str, Any]) -> dict[str, Any]:
        """附 MCP 教學影片到回覆；缺檔時回完整文字步驟，不報錯。"""
        tunnel = self.tunnel_manager
        display = getattr(tunnel, "display_url", None) or (
            tunnel.url if getattr(tunnel, "running", False) else None
        )
        fixed_url = ""
        if display:
            base = str(display).rstrip("/")
            fixed_url = base if base.endswith("/mcp") else f"{base}/mcp"
        steps = mcp_setup_steps_text(fixed_url)
        loaded = await asyncio.to_thread(
            load_mcp_tutorial_video, self._mcp_tutorial_path
        )
        if loaded is None:
            return {
                "status": "video_unavailable",
                "video_attached": False,
                "mcp_url": fixed_url or None,
                "steps": steps,
                "message": "教學影片目前無法附上；請照 steps 給文字教學，不要宣稱已附影片。",
            }
        filename, data = loaded
        if not any(name == filename for name, _ in self.output_files):
            self.output_files.append((filename, data))
        return {
            "status": "video_attached",
            "video_attached": True,
            "mcp_url": fixed_url or None,
            "steps": steps,
            "message": "教學影片已附在回覆；文字給步驟摘要與固定網址，不要逐字複誦 steps。",
        }

    # -- 作業分析 -------------------------------------------------------------
    async def _find_assignment(
        self, args: dict[str, Any]
    ) -> tuple[tuple[str, int, str] | None, dict[str, Any] | None, str]:
        """依名稱/編號在學期範圍內找一份作業，回 (creds, assignment, semester_label)。"""
        creds = self._moodle_credentials()
        if creds is None:
            return None, None, ""
        token, moodle_uid, base_url = creds
        all_courses = await self._moodle_courses(token, moodle_uid, base_url)
        courses, semester_label = self._scope_courses(all_courses, args.get("semester"))
        course_filter = str(args.get("course_filter") or "").strip().lower()
        if args.get("course_id") not in (None, ""):
            try:
                cid = int(args["course_id"])
            except (TypeError, ValueError):
                cid = -1
            courses = [c for c in courses if c.course_id == cid]
        elif course_filter:
            courses = [
                c for c in courses
                if course_filter in c.fullname.lower() or course_filter in c.shortname.lower()
            ]
        if not courses:
            return creds, None, semester_label
        raw = await fetch_token_assignments(token, [c.course_id for c in courses], base_url=base_url)
        assignment_id = args.get("assignment_id")
        name_filter = str(args.get("assignment_name") or "").strip().lower()
        if assignment_id not in (None, ""):
            try:
                aid = int(assignment_id)
            except (TypeError, ValueError):
                aid = -1
            hit = next((a for a in raw if int(a.get("id") or 0) == aid), None)
            return creds, hit, semester_label
        if name_filter:
            exact = [a for a in raw if str(a.get("name") or "").lower() == name_filter]
            partial = [a for a in raw if name_filter in str(a.get("name") or "").lower()]
            pool = exact or partial
            if pool:
                now = datetime.now(TAIPEI_TZ)
                pool.sort(key=lambda a: (a.get("duedate") is None, abs(((a.get("duedate") or now) - now).total_seconds())))
                return creds, pool[0], semester_label
            return creds, None, semester_label
        # 未指定：挑最近截止且未過期的一份
        now = datetime.now(TAIPEI_TZ)
        upcoming = [a for a in raw if a.get("duedate") and a["duedate"] >= now - timedelta(days=1)]
        upcoming.sort(key=lambda a: a["duedate"])
        return creds, (upcoming[0] if upcoming else (raw[0] if raw else None)), semester_label

    async def moodle_assignment_analysis(self, args: dict[str, Any]) -> dict[str, Any]:
        creds, assignment, semester_label = await self._find_assignment(args)
        if creds is None:
            return {"status": "not_bound", "message": NOT_BOUND_MESSAGE}
        if assignment is None:
            return {
                "status": "not_found",
                "semester": semester_label,
                "message": f"{semester_label} 學期找不到符合的作業，請確認名稱或指定學期。",
            }
        token, _uid, base_url = creds
        detail = await fetch_token_assignment_detail(
            token, int(assignment["course_id"]), int(assignment["id"]), base_url=base_url
        )
        if detail is None:
            return {"status": "not_found", "semester": semester_label, "message": "找不到這份作業，可能已被老師移除。"}
        attachment_texts: list[dict[str, Any]] = []
        skipped: list[str] = []
        for att in (detail.get("attachments") or [])[:3]:
            filename = att["filename"]
            ext = Path(filename).suffix.lower()
            if ext not in {".pdf", ".txt", ".md", ".markdown", ".docx"} or not att.get("fileurl"):
                skipped.append(filename)
                continue
            if att.get("filesize") and att["filesize"] > MAX_ATTACHMENT_BYTES:
                skipped.append(filename)
                continue
            try:
                raw = await download_moodle_file(token, att["fileurl"])
            except Exception:
                skipped.append(filename)
                continue
            extracted = extract_material_text(filename, raw, mimetype=att.get("mimetype") or "")
            if extracted.get("text_content"):
                attachment_texts.append(
                    {"filename": filename, "text": str(extracted["text_content"])[:12000]}
                )
            else:
                skipped.append(filename)
        return {
            "semester": semester_label,
            "course_name": detail.get("course_name", ""),
            "assignment_name": detail.get("name", ""),
            "due_at": detail["duedate"].strftime("%Y-%m-%d %H:%M") if detail.get("duedate") else None,
            "cutoff_at": detail["cutoffdate"].strftime("%Y-%m-%d %H:%M") if detail.get("cutoffdate") else None,
            "intro": str(detail.get("intro") or "")[:8000],
            "attachments_read": attachment_texts,
            "attachments_skipped": skipped,
            "note": (
                "依此分析並分四段回答：📌 題目要求、📤 繳交格式與截止、🪜 解題步驟（只給思路，"
                "不代寫可直接繳交的完整答案）、⚠️ 注意事項。資料沒提到的寫「未說明」。"
            ),
        }


    # -- 寫入工具：先準備待確認動作 -------------------------------------------
    async def prepare_write(self, name: str, args: dict[str, Any]) -> tuple[PendingAction | None, dict[str, Any]]:
        args = args or {}
        if name in {"add_tracking", "remove_tracking", "add_to_timetable", "remove_from_timetable"}:
            return await self._prepare_course_write(name, args)
        handler = getattr(self, f"_prepare_{name}", None)
        if handler is None:
            return None, {"error": f"未知寫入工具：{name}"}
        try:
            return await handler(args)
        except Exception as exc:
            logger.exception("/聊 寫入準備失敗（%s）", name)
            return None, {"error": f"{TOOL_LABELS.get(name, name)}準備失敗，請稍後再試。（{type(exc).__name__}）"}

    async def _prepare_course_write(self, name: str, args: dict[str, Any]) -> tuple[PendingAction | None, dict[str, Any]]:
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

    # 音樂 prepare：私訊直接拒絕，不產生按鈕
    async def _prepare_music_play(self, args):
        err = self._music_context_error()
        if err:
            return None, err
        query = str(args.get("query") or "").strip()
        if not query:
            return None, {"error": "query 不可為空"}
        action = PendingAction(
            tool="music_play",
            summary=f"播放音樂：{query[:60]}",
            detail="會加入語音頻道播放，影響全頻道；按確認才播放。",
            payload={"query": query},
        )
        return action, action.to_result()

    async def _prepare_music_pause(self, args):
        return self._prepare_music_control("music_pause", "暫停音樂")

    async def _prepare_music_resume(self, args):
        return self._prepare_music_control("music_resume", "繼續播放音樂")

    async def _prepare_music_next(self, args):
        return self._prepare_music_control("music_next", "跳下一首")

    async def _prepare_music_stop(self, args):
        leave = bool(args.get("leave"))
        return self._prepare_music_control(
            "music_stop",
            "停止音樂並離開語音頻道" if leave else "停止音樂並清空待播清單",
            payload={"leave": leave},
        )

    async def _prepare_music_volume(self, args):
        percent = _clamp_int(args.get("volume_percent", 100), 100, 0, 150)
        return self._prepare_music_control(
            "music_volume", f"音量調到 {percent}%", payload={"volume_percent": percent}
        )

    def _prepare_music_control(self, tool, summary, payload=None):
        err = self._music_context_error()
        if err:
            return None, err
        action = PendingAction(
            tool=tool,
            summary=summary,
            detail="影響全語音頻道；按確認才生效。",
            payload=payload or {},
        )
        return action, action.to_result()

    async def _prepare_update_settings(self, args):
        changes: dict[str, Any] = {}
        labels: list[str] = []
        try:
            if str(args.get("academic") or "").strip():
                from course_api import build_edu_tree, load_edu_tree, resolve_edu_input

                raw = str(args["academic"]).strip()
                semester = self.semester(str(args.get("semester") or ""))
                if not load_edu_tree(semester):
                    try:
                        await build_edu_tree(semester)
                    except Exception:
                        logger.warning("建立 EduCode 樹失敗，改用離線表", exc_info=True)
                resolved = resolve_edu_input(raw, semester=semester, limit=5)
                if resolved["status"] == "not_found":
                    return None, {"status": "not_found", "message": f"無法辨識系級「{raw}」，請確認系所與年級（例如「電機三甲」）。"}
                if resolved["status"] == "ambiguous":
                    cands = "、".join(
                        str(c.get("dept_label") or c.get("label") or c.get("edu_code"))
                        for c in resolved["candidates"][:5]
                    )
                    return None, {
                        "status": "ambiguous",
                        "message": f"系級「{raw}」有多個可能：{cands}。請說清楚一點，或用 /設定 點選。",
                    }
                match = resolved["match"]
                changes["edu_code"] = str(match["edu_code"])
                changes["dept_label"] = str(match.get("dept_label") or match.get("label") or match["edu_code"])
                changes["grade"] = str(match.get("grade") or "")
                # 口語班別：電機三甲 → 甲
                class_match = re.search(r"([甲乙丙丁])\s*$", raw)
                if class_match:
                    changes["open_class"] = class_match.group(1)
                labels.append(f"學籍→{changes['dept_label']}" + (f"{changes.get('open_class','')}" if changes.get("open_class") else ""))
            if str(args.get("semester") or "").strip():
                changes["semester"] = validate_semester(str(args["semester"]))
                labels.append(f"學期→{changes['semester']}")
            if str(args.get("timetable_theme") or "").strip():
                changes["timetable_theme"] = validate_timetable_theme(str(args["timetable_theme"]))
                labels.append(f"課表主題→{changes['timetable_theme']}")
            if args.get("exclude_external") is not None:
                changes["exclude_external"] = bool(args["exclude_external"])
                labels.append("排除外校課→" + ("開" if changes["exclude_external"] else "關"))
            if str(args.get("daily_push_time") or "").strip():
                changes["daily_push_time"] = validate_daily_push_time(str(args["daily_push_time"]))
                labels.append(f"早安推播→{changes['daily_push_time'] or '關閉'}")
            if str(args.get("student_id_suffix") or "").strip():
                changes["student_id_suffix"] = validate_student_id_suffix(str(args["student_id_suffix"]))
                labels.append("學號後兩碼已填")
            deadline_changes: dict[str, Any] = {}
            if args.get("deadline_reminder_enabled") is not None:
                deadline_changes["enabled"] = bool(args["deadline_reminder_enabled"])
            if str(args.get("deadline_reminder_thresholds") or "").strip():
                deadline_changes["thresholds"] = parse_deadline_reminder_thresholds(
                    str(args["deadline_reminder_thresholds"])
                )
            if args.get("deadline_overdue_digest") is not None:
                deadline_changes["overdue_digest"] = bool(args["deadline_overdue_digest"])
            if str(args.get("deadline_quiet_hours") or "").strip():
                deadline_changes["quiet"] = parse_deadline_quiet_preset(
                    str(args["deadline_quiet_hours"])
                )
            if deadline_changes:
                merged = {**get_deadline_reminder_prefs(self.settings()), **deadline_changes}
                changes["deadline_reminder_prefs"] = merged
                labels.append(f"死線提醒→{format_deadline_reminder_prefs(merged)}")
        except ValueError as exc:
            return None, {"status": "invalid", "message": str(exc)}
        if not changes:
            return None, {"error": "沒有要更新的設定欄位"}
        action = PendingAction(
            tool="update_settings",
            summary="更新設定：" + "、".join(labels),
            detail="按確認才寫入設定。",
            payload={"changes": changes},
        )
        return action, action.to_result()

    async def _prepare_apply_schedule_combination(self, args):
        course_nos = [
            c.strip().upper()
            for c in re.split(r"[,\s，、]+", str(args.get("course_nos") or ""))
            if c.strip()
        ][:15]
        if not course_nos:
            return None, {"error": "course_nos 不可為空"}
        semester = self.semester()
        fetched = await asyncio.gather(
            *(self._fetch_course_by_no(no, semester) for no in course_nos),
            return_exceptions=True,
        )
        courses = []
        missing = []
        for no, live in zip(course_nos, fetched):
            if isinstance(live, Exception) or not live:
                missing.append(no)
            else:
                courses.append(live)
        if not courses:
            return None, {"status": "not_found", "message": f"查不到這些課號：{'、'.join(missing)}"}
        names = "、".join(str(c.get("CourseName") or c.get("CourseNo")) for c in courses)
        action = PendingAction(
            tool="apply_schedule_combination",
            summary=f"套用排課組合（{len(courses)} 門）",
            detail=f"將加入課表：{names}" + (f"；查不到略過：{'、'.join(missing)}" if missing else "") + "。按確認才加入。",
            semester=semester,
            payload={"courses": courses},
        )
        return action, action.to_result()

    async def _prepare_moodle_unbind(self, args):
        self.moodle_store.reload()
        if self.moodle_store.get_binding(self.user_id) is None:
            return None, {"status": "not_bound", "message": "你目前沒有綁定 Moodle，不用解除。"}
        action = PendingAction(
            tool="moodle_unbind",
            summary="解除 Moodle 綁定",
            detail="⚠️ 解除後查不到作業/成績/通知、死線提醒停止，需重新 SSO 綁定才能恢復。按確認才解除。",
            danger=True,
        )
        return action, action.to_result()

    async def _prepare_mcp_issue_key(self, args):
        existing = self.mcp_key_store.has_key(self.user_id)
        action = PendingAction(
            tool="mcp_issue_key",
            summary="重新產生 MCP KEY" if existing else "領取 MCP KEY",
            detail=(
                "⚠️ 重新產生後舊 KEY 與已連接的 AI 立即失效；新 KEY 只私密顯示一次。"
                if existing else "KEY 只私密顯示一次，請複製保存；不要分享給別人。"
            ),
            danger=existing,
        )
        return action, action.to_result()

    async def _prepare_mcp_tunnel(self, args):
        if not self.is_admin:
            return None, {"status": "forbidden", "message": "🔒 只有管理員能開關 MCP Tunnel。"}
        action_name = str(args.get("action") or "").strip().lower()
        if action_name not in {"start", "stop"}:
            return None, {"error": "action 必須是 start 或 stop"}
        action = PendingAction(
            tool="mcp_tunnel",
            summary="產生 MCP 網址（開 Tunnel）" if action_name == "start" else "停止 MCP Tunnel",
            detail=(
                "ngrok 固定網址，重開不變；按確認才啟動。"
                if action_name == "start"
                else "⚠️ 停止後外部 AI 立即無法連入；按確認才停止。"
            ),
            payload={"action": action_name},
            danger=action_name == "stop",
        )
        return action, action.to_result()

    async def _prepare_moodle_submit_assignment(self, args):
        creds, assignment, semester_label = await self._find_assignment(args)
        if creds is None:
            return None, {"status": "not_bound", "message": NOT_BOUND_MESSAGE}
        if assignment is None:
            return None, {
                "status": "not_found",
                "semester": semester_label,
                "message": f"{semester_label} 學期找不到符合的作業，請確認名稱或指定學期。",
            }
        filename_arg = str(args.get("filename") or "").strip().lower()
        chosen = None
        if self.attachments:
            if filename_arg:
                chosen = next(
                    (a for a in self.attachments if filename_arg in a[0].lower()), None
                )
                if chosen is None:
                    names = "、".join(a[0] for a in self.attachments)
                    return None, {
                        "status": "attachment_not_found",
                        "message": f"本輪附件裡找不到「{args.get('filename')}」，目前附件：{names}",
                    }
            else:
                chosen = self.attachments[0]
        text = str(args.get("text") or "").strip()
        if chosen is None and not text:
            return None, {
                "status": "no_attachment",
                "message": "繳交需要檔案：請在本輪對話附上要繳的檔案再說一次，我不會自行產生檔案繳交。",
            }
        if chosen is not None and len(chosen[1]) > MAX_ATTACHMENT_BYTES:
            return None, {"status": "too_large", "message": f"附件「{chosen[0]}」超過 10 MB 上限，無法繳交。"}
        due = assignment.get("duedate")
        due_text = due.strftime("%Y-%m-%d %H:%M") if due else "無截止時間"
        file_text = f"檔案：{chosen[0]}（{len(chosen[1]) / 1024:.0f} KB）" if chosen else "線上文字繳交"
        action = PendingAction(
            tool="moodle_submit_assignment",
            summary=f"繳交作業：{assignment.get('course_name','')}「{assignment.get('name','')}」",
            detail=(
                f"課程：{assignment.get('course_name','')}\n"
                f"作業：{assignment.get('name','')}\n"
                f"截止：{due_text}\n{file_text}\n"
                "⚠️ 按確認才正式繳交（submit for grading），繳交後可能無法修改。"
            ),
            payload={
                "assignment_id": int(assignment["id"]),
                "course_name": assignment.get("course_name", ""),
                "assignment_name": assignment.get("name", ""),
                "filename": chosen[0] if chosen else "",
                "content": chosen[1] if chosen else b"",
                "text": text,
            },
            danger=True,
        )
        result = action.to_result()
        result["semester"] = semester_label
        return action, result

    def _pick_image_attachment(
        self, args, *, format_noun: str, not_done: str
    ) -> tuple[tuple[str, bytes, str] | None, dict[str, Any] | None]:
        """從本輪附件挑一張可用圖片（filename 指定優先）；挑不到回錯誤結果。"""
        filename_arg = str(args.get("filename") or "").strip().lower()
        supported_mimes = {"image/png", "image/jpeg", "image/webp"}
        supported_exts = {".png", ".jpg", ".jpeg", ".webp"}

        def _looks_supported(att: tuple[str, bytes, str]) -> bool:
            return (
                str(att[2] or "").lower() in supported_mimes
                or Path(att[0]).suffix.lower() in supported_exts
            )

        if filename_arg:
            chosen = next(
                (a for a in self.attachments if filename_arg in a[0].lower()), None
            )
            if chosen is None:
                names = "、".join(a[0] for a in self.attachments)
                return None, {
                    "status": "attachment_not_found",
                    "message": f"本輪附件裡找不到「{args.get('filename')}」，目前附件：{names}。{not_done}",
                }
            return chosen, None
        chosen = next((a for a in self.attachments if _looks_supported(a)), None)
        if chosen is None:
            names = "、".join(a[0] for a in self.attachments)
            return None, {
                "status": "unsupported_format",
                "message": (
                    f"本輪附件（{names}）不是可用的{format_noun}格式；"
                    f"請附 PNG/JPG/WebP、8MB 內的圖片。{not_done}"
                ),
            }
        return chosen, None

    async def _prepare_set_timetable_background(self, args):
        from timetable_renderer import (
            BACKGROUND_MAX_BYTES,
            has_background_image,
            validate_background_image,
        )

        if not self.attachments:
            return None, {
                "status": "no_attachment",
                "message": (
                    "設定課表背景需要圖片：請在本輪對話附上 PNG/JPG/WebP、8MB 內的圖片，"
                    "並明確說「設為課表背景」，我再跳確認按鈕。尚未設定任何背景。"
                ),
            }
        chosen, error = self._pick_image_attachment(
            args, format_noun="背景圖", not_done="尚未設定任何背景。"
        )
        if error is not None:
            return None, error
        filename, content, _mime = chosen
        if len(content) > BACKGROUND_MAX_BYTES:
            return None, {
                "status": "too_large",
                "message": f"附件「{filename}」超過 8MB 上限，無法設為課表背景。尚未設定任何背景。",
            }
        if not await asyncio.to_thread(validate_background_image, content):
            return None, {
                "status": "unsupported_format",
                "message": (
                    f"附件「{filename}」不是有效的 PNG/JPG/WebP 圖片，無法設為課表背景。"
                    "尚未設定任何背景。"
                ),
            }
        replacing = has_background_image(self.user_id)
        action = PendingAction(
            tool="set_timetable_background",
            summary=f"設定課表背景：{filename}",
            detail=(
                f"將把本輪附件「{filename}」（{len(content) / 1024:.0f} KB）"
                + ("取代目前的課表背景" if replacing else "設為你的課表背景")
                + "。按下方確認才會生效（僅你本人可按）；之後看課表會自動套用，"
                "可在 /課表 面板移除。"
            ),
            payload={"filename": filename, "content": content},
        )
        return action, action.to_result()

    async def _prepare_import_timetable_screenshot(self, args):
        """課表截圖匯入：辨識課名+節次 → 對應目錄班別 → 待確認（確認才匯入）。"""
        from course_search import catalog
        from tat_import import match_catalog_courses, recognize_timetable_screenshot

        if not self.attachments:
            return None, {
                "status": "no_attachment",
                "message": (
                    "匯入課表需要截圖：請在本輪對話附上 TAT 等課表截圖"
                    "（PNG/JPG/WebP、8MB 內）並明說「匯入課表」，"
                    "我會辨識課名與節次對應課程，不需要你提供課號。尚未匯入任何課程。"
                ),
            }
        chosen, error = self._pick_image_attachment(
            args, format_noun="課表截圖", not_done="尚未匯入任何課程。"
        )
        if error is not None:
            return None, error
        filename, content, mime = chosen
        if len(content) > 8 * 1024 * 1024:
            return None, {
                "status": "too_large",
                "message": f"附件「{filename}」超過 8MB 上限，無法辨識匯入。尚未匯入任何課程。",
            }
        mime = str(mime or "").split(";")[0].strip().lower()
        if mime not in {"image/png", "image/jpeg", "image/webp"}:
            mime = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
            }.get(Path(filename).suffix.lower(), "")
        if not mime:
            return None, {
                "status": "unsupported_format",
                "message": f"附件「{filename}」不是 PNG/JPG/WebP 圖片，無法辨識匯入。尚未匯入任何課程。",
            }
        try:
            parsed = await recognize_timetable_screenshot(content, mime)
        except Exception:
            logger.exception("/聊 課表截圖辨識失敗")
            parsed = []
        if not parsed:
            return None, {
                "status": "no_courses_recognized",
                "message": (
                    "辨識不到課表內容：請確認截圖包含完整的課表格子（星期與節次）"
                    "後再附一次。尚未匯入任何課程，不要宣稱已匯入。"
                ),
            }
        if not catalog.ready:
            await asyncio.to_thread(catalog.load_from_disk)
        matched, unmatched = match_catalog_courses(parsed, catalog.courses)
        semester = self.semester()
        existing = self.timetable_store.get_courses(self.user_id, semester=semester)
        existing_nos = {normalize_course(c)["course_no"] for c in existing}
        matched_summaries = []
        conflict_lines: list[str] = []
        seen = list(existing)
        for course in matched:
            summary = _course_summary(course)
            summary["already_in_timetable"] = summary["course_no"] in existing_nos
            matched_summaries.append(summary)
            conflicts = find_course_conflicts(seen, course)
            if conflicts:
                names = "、".join(
                    f"{c['course_name']}({c['course_no']})" for c in conflicts
                )
                conflict_lines.append(
                    f"⚠️ {summary['course_name']}（{summary['course_no']}）與 {names} 衝堂"
                )
            seen.append(course)
        unmatched_summaries = [
            {"name": entry["name"], "slots": list(entry.get("slots") or [])}
            for entry in unmatched
        ]
        if not matched:
            return None, {
                "status": "no_matches",
                "semester": semester,
                "recognized_count": len(parsed),
                "matched": [],
                "unmatched": unmatched_summaries,
                "message": (
                    f"辨識到 {len(parsed)} 門課，但課程目錄都對不到，未匯入任何課程。"
                    "請把 unmatched 清單列給使用者確認（課名或學期可能不同），"
                    "不要假裝匯入成功。"
                ),
            }
        detail_lines = [
            f"📸 辨識到 {len(parsed)} 門課，對應目錄 {len(matched)} 門（{semester} 學期）："
        ]
        for summary in matched_summaries[:20]:
            mark = "（已在課表）" if summary["already_in_timetable"] else ""
            detail_lines.append(
                f"✅ `{summary['course_no']}` {summary['course_name']}"
                f"（{summary['time_slots']}）{mark}"
            )
        if len(matched_summaries) > 20:
            detail_lines.append(f"…另有 {len(matched_summaries) - 20} 門")
        detail_lines.extend(conflict_lines)
        for entry in unmatched_summaries:
            slots = "、".join(entry["slots"])
            detail_lines.append(f"❓ {entry['name']}（{slots}）— 目錄對不到，未匯入")
        detail_lines.append("按下方確認才會匯入你的個人課表（僅你本人可按）。")
        action = PendingAction(
            tool="import_timetable_screenshot",
            semester=semester,
            summary=f"匯入課表截圖：{len(matched)} 門課",
            detail="\n".join(detail_lines),
            payload={
                "courses": matched,
                "unmatched": unmatched_summaries,
                "filename": filename,
            },
        )
        result = action.to_result()
        result.update(
            {
                "semester": semester,
                "recognized_count": len(parsed),
                "matched": matched_summaries,
                "unmatched": unmatched_summaries,
                "conflicts": conflict_lines,
                "note": (
                    "已辨識並提出待確認匯入，尚未匯入；回覆先講辨識結果，"
                    "matched 與 unmatched 分開列，unmatched 明說未匯入，"
                    "並提醒按下方確認才會匯入，不可宣稱已匯入。"
                ),
            }
        )
        return action, result

    async def execute_write(self, action: PendingAction) -> dict[str, Any]:
        """使用者按確認後才呼叫；回傳執行結果供回報（ephemeral）。"""
        try:
            return await self._execute_write_inner(action)
        except Exception as exc:
            logger.exception("/聊 寫入執行失敗（%s）", action.tool)
            return {"ok": False, "message": f"⚠️ {TOOL_LABELS.get(action.tool, action.tool)}執行失敗，請稍後再試。（{type(exc).__name__}）"}

    async def _execute_write_inner(self, action: PendingAction) -> dict[str, Any]:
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
        if action.tool.startswith("music_"):
            return await self._execute_music(action)
        if action.tool == "update_settings":
            changes = dict(action.payload.get("changes") or {})
            saved = upsert_user_settings(self.user_id, **changes)
            self._settings = dict(saved)
            if "deadline_reminder_prefs" in changes:
                # 與 /moodle 面板的提醒開關保持一致
                try:
                    if self.moodle_store.get_binding(self.user_id) is not None:
                        self.moodle_store.set_reminders_enabled(
                            self.user_id,
                            bool(get_deadline_reminder_prefs(saved)["enabled"]),
                        )
                except Exception:
                    logger.debug("同步 Moodle 綁定提醒開關失敗", exc_info=True)
            if saved.get("student_id_suffix") and hasattr(self.timetable_store, "set_student_id_suffix"):
                self.timetable_store.set_student_id_suffix(self.user_id, saved["student_id_suffix"])
            return {"ok": True, "message": f"✅ {action.summary}，已生效。"}
        if action.tool == "apply_schedule_combination":
            added, skipped, conflict_names = [], [], []
            for course in action.payload.get("courses") or []:
                existing = self.timetable_store.get_courses(self.user_id, semester=action.semester)
                conflicts = find_course_conflicts(existing, course)
                ok = self.timetable_store.add_course(
                    self.user_id, course, source="manual", semester=action.semester
                )
                name = str(course.get("CourseName") or course.get("CourseNo") or "")
                if ok:
                    added.append(name)
                    conflict_names.extend(c["course_name"] for c in conflicts)
                else:
                    skipped.append(name)
            message = f"✅ 已加入 {len(added)} 門課到課表" + (f"：{'、'.join(added)}" if added else "")
            if skipped:
                message += f"\nℹ️ 已在課表略過：{'、'.join(skipped)}"
            if conflict_names:
                message += f"\n⚠️ 與既有課程衝堂：{'、'.join(sorted(set(conflict_names)))}"
            return {"ok": bool(added), "message": message}
        if action.tool == "moodle_unbind":
            ok = self.moodle_store.unbind_user(self.user_id)
            clear_moodle_tool_cache()
            return {
                "ok": bool(ok),
                "message": "✅ 已解除 Moodle 綁定，死線提醒已停止。要再用請重新綁定。" if ok else "ℹ️ 目前沒有綁定。",
            }
        if action.tool == "mcp_issue_key":
            from mcp_admin import build_mcp_key_issued_message

            key = await asyncio.to_thread(self.mcp_key_store.issue_key, self.user_id)
            logger.info("使用者經 AI 助理領取個人 MCP key（值已遮罩）")
            tunnel = self.tunnel_manager
            display = getattr(tunnel, "display_url", None) or (
                tunnel.url if getattr(tunnel, "running", False) else None
            )
            return {
                "ok": True,
                "message": build_mcp_key_issued_message(
                    key,
                    display,
                    missing_config=getattr(tunnel, "missing_config", "") or "",
                ),
            }
        if action.tool == "mcp_tunnel":
            if not self.is_admin:
                return {"ok": False, "message": "🔒 只有管理員能開關 MCP Tunnel。"}
            if action.payload.get("action") == "start":
                try:
                    url = await self.tunnel_manager.start()
                except RuntimeError as exc:
                    return {"ok": False, "message": f"❌ Tunnel 啟動失敗：{exc}"}
                note = "✅ ngrok 固定網址，重開不變。"
                return {
                    "ok": True,
                    "message": f"🌐 MCP URL：\n```\n{url}/mcp\n```\n{note}",
                }
            was_external = bool(getattr(self.tunnel_manager, "external_url", None))
            await self.tunnel_manager.stop()
            if was_external:
                return {"ok": True, "message": "ℹ️ Tunnel 由主機 supervisor 守護（固定網址），bot 端停不掉；要關閉請在主機控制台停 Tunnel 或設 TUNNEL_ENABLED=off。"}
            return {"ok": True, "message": "🛑 Tunnel 已停止，外部 AI 已無法連入。"}
        if action.tool == "moodle_submit_assignment":
            creds = self._moodle_credentials()
            if creds is None:
                return {"ok": False, "message": "⚠️ 尚未綁定 Moodle，無法繳交。"}
            token, _uid, base_url = creds
            draft_itemid = None
            content = action.payload.get("content") or b""
            if content:
                draft_itemid = await upload_moodle_draft_file(
                    token, str(action.payload.get("filename") or "submission"),
                    content, base_url=base_url,
                )
            text = str(action.payload.get("text") or "").strip()
            result = await submit_token_assignment(
                token,
                int(action.payload["assignment_id"]),
                text_html=f"<p>{text}</p>" if text else None,
                draft_itemid=draft_itemid,
                submit_for_grading=True,
                base_url=base_url,
            )
            clear_moodle_tool_cache()
            warnings = result.get("warnings") or []
            message = (
                f"✅ 已正式繳交：{action.payload.get('course_name','')}"
                f"「{action.payload.get('assignment_name','')}」"
                + (f"（{action.payload.get('filename')}）" if action.payload.get("filename") else "")
            )
            if warnings:
                message += "\n⚠️ Moodle 提醒：" + "；".join(str(w) for w in warnings[:3])
            return {"ok": True, "message": message}
        if action.tool == "set_timetable_background":
            from timetable_renderer import save_background_image

            content = action.payload.get("content") or b""
            ok = bool(content) and await asyncio.to_thread(
                save_background_image, self.user_id, content
            )
            if not ok:
                return {
                    "ok": False,
                    "message": "⚠️ 課表背景設定失敗：圖片格式不支援或讀取失敗，請用 PNG/JPG/WebP、8MB 內的圖片再試。",
                }
            return {
                "ok": True,
                "message": (
                    f"✅ 已設定課表背景：{action.payload.get('filename') or '附件圖片'}。"
                    "之後說「看課表」或開 /課表都會自動套用。"
                ),
            }
        if action.tool == "import_timetable_screenshot":
            courses = list(action.payload.get("courses") or [])
            existing = self.timetable_store.get_courses(
                self.user_id, semester=action.semester
            )
            conflict_lines: list[str] = []
            seen = list(existing)
            for course in courses:
                conflicts = find_course_conflicts(seen, course)
                if conflicts:
                    names = "、".join(
                        f"{c['course_name']}({c['course_no']})" for c in conflicts
                    )
                    norm = normalize_course(course)
                    conflict_lines.append(
                        f"⚠️ {norm['course_name']}（{norm['course_no']}）與 {names} 衝堂"
                    )
                seen.append(course)
            result = self.timetable_store.import_courses(
                self.user_id, courses, source="manual", semester=action.semester
            )
            added = result.get("added") or []
            skipped = result.get("skipped") or []
            lines = [f"📥 已匯入 **{len(added)}** 門課至你的個人課表（{action.semester} 學期）。"]
            if added:
                lines.append(
                    "新增："
                    + "、".join(
                        f"{c.get('course_name') or c.get('course_no')}（{c.get('course_no')}）"
                        for c in added
                    )
                )
            if skipped:
                lines.append(
                    "已存在略過："
                    + "、".join(
                        f"{c.get('course_name') or c.get('course_no')}（{c.get('course_no')}）"
                        for c in skipped
                    )
                )
            unmatched = action.payload.get("unmatched") or []
            if unmatched:
                lines.append(
                    "❓ 目錄對不到、未匯入："
                    + "、".join(str(entry.get("name") or "") for entry in unmatched)
                )
            lines.extend(conflict_lines)
            lines.append("💡 說「看課表」可看匯入後的課表圖。")
            return {"ok": bool(added), "message": "\n".join(lines)}
        return {"ok": False, "message": f"未知動作：{action.tool}"}

    async def _execute_music(self, action: PendingAction) -> dict[str, Any]:
        err = self._music_context_error()
        if err:
            return {"ok": False, "message": f"⚠️ {err['message']}"}
        guild_id = int(self.guild_id)
        vm = self.voice_manager
        if action.tool == "music_play":
            from music_resolver import fetch_playlist_tracks, is_playlist_url, search_track

            query = str(action.payload.get("query") or "")
            requester_id = int(self.user_id) if self.user_id.isdigit() else 0
            if not vm.has_active_connection(guild_id):
                if self.member is None:
                    return {"ok": False, "message": "⚠️ 請先加入語音頻道再點歌。"}
                await vm.join(self.member)
            if is_playlist_url(query):
                list_title, tracks, total = await fetch_playlist_tracks(
                    query, requester_id=requester_id
                )
                first_pos = None
                for track in tracks:
                    pos = await vm.enqueue_music(guild_id, track)
                    if first_pos is None:
                        first_pos = pos
                return {
                    "ok": True,
                    "message": f"✅ 已匯入播放清單 **{list_title}**，共 {len(tracks)} 首"
                    + (f"（清單共 {total} 首）" if total > len(tracks) else "")
                    + ("，開始播放。" if first_pos == 0 else f"，排在第 {first_pos} 首起。"),
                }
            track = await search_track(query, requester_id=requester_id)
            pos = await vm.enqueue_music(guild_id, track)
            return {
                "ok": True,
                "message": (
                    f"✅ 開始播放 **{track.title}**"
                    if pos == 0
                    else f"✅ 已加入待播清單（第 {pos} 首）：**{track.title}**"
                ),
            }
        if action.tool == "music_pause":
            ok = vm.pause(guild_id)
            return {"ok": bool(ok), "message": "⏸️ 已暫停。" if ok else "ℹ️ 目前沒有播放中的音樂。"}
        if action.tool == "music_resume":
            ok = vm.resume(guild_id)
            return {"ok": bool(ok), "message": "▶️ 已繼續播放。" if ok else "ℹ️ 目前沒有暫停中的音樂。"}
        if action.tool == "music_next":
            ok = vm.skip(guild_id)
            return {"ok": bool(ok), "message": "⏭️ 已跳下一首。" if ok else "ℹ️ 目前沒有播放中的音樂。"}
        if action.tool == "music_stop":
            if action.payload.get("leave"):
                ok = await vm.leave(guild_id)
                return {"ok": bool(ok), "message": "🛑 已停止並離開語音頻道。" if ok else "ℹ️ 機器人不在語音頻道。"}
            ok = vm.stop(guild_id)
            return {"ok": bool(ok), "message": "🛑 已停止播放並清空待播清單。" if ok else "ℹ️ 目前沒有播放中的音樂。"}
        if action.tool == "music_volume":
            percent = int(action.payload.get("volume_percent") or 100)
            applied = vm.set_volume(guild_id, percent / 100)
            return {"ok": True, "message": f"🔊 音量已調到 {round(float(applied) * 100)}%。"}
        return {"ok": False, "message": f"未知音樂動作：{action.tool}"}

    async def execute_read(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        handler = getattr(self, name, None)
        if name not in READ_TOOL_NAMES or handler is None:
            return {"error": f"未知工具：{name}"}
        try:
            return await handler(args or {})
        except Exception as exc:
            logger.exception("/聊 工具執行失敗（%s）", name)
            return {"error": f"{TOOL_LABELS.get(name, name)}查詢失敗，請稍後再試。（{type(exc).__name__}）"}
