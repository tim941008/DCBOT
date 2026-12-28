"""唯讀 MCP 工具實作：封裝 DCBOT 的 Moodle、查課與個人課表能力。"""
from __future__ import annotations

import asyncio
import contextvars
import base64
from datetime import datetime, timedelta
import html as html_lib
import io
import logging
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Awaitable
import xml.etree.ElementTree as ET
import zipfile
import zlib

# 確保能匯入 apps/dcbot 內的共用模組（支援 Monorepo 本機執行與 Termux 部署結構）
_THIS_DIR = Path(__file__).resolve().parent
_CANDIDATE_BOT_DIRS = (
    _THIS_DIR.parent / "dcbot",  # Monorepo: apps/dcbot
    _THIS_DIR.parent,            # Termux: ~/DCBot (mcp_server/ 在 ~/DCBot/mcp_server/)
)
for _bot_dir in _CANDIDATE_BOT_DIRS:
    if (_bot_dir / "config.py").exists() and str(_bot_dir) not in sys.path:
        sys.path.insert(0, str(_bot_dir))
        break

import config as bot_config  # noqa: E402
from course_search import (  # noqa: E402
    parse_query_rules,
    query_from_parsed,
    run_search,
    seat_info,
)
from file_reader import (  # noqa: E402
    UnsupportedFileError,
    parse_uploaded_file,
)
from moodle_client import (  # noqa: E402
    TAIPEI_TZ,
    download_moodle_file,
    fetch_token_assignment_detail,
    fetch_token_assignments,
    fetch_token_course_contents,
    fetch_token_courses,
    fetch_token_grades,
    fetch_token_notifications,
    submit_token_assignment,
    upload_moodle_draft_file,
)
from moodle_security import MoodleError  # noqa: E402
from moodle_service import format_relative_time  # noqa: E402
from moodle_store import MoodleStore, default_moodle_store  # noqa: E402
from timetable_service import (  # noqa: E402
    TimetableStore,
    default_store as default_timetable_store,
    format_minutes,
    node_to_intervals,
)

logger = logging.getLogger(__name__)

_DAY_ORDER = ("M", "T", "W", "R", "F", "S", "U")
_DAY_LABELS = {
    "M": "星期一",
    "T": "星期二",
    "W": "星期三",
    "R": "星期四",
    "F": "星期五",
    "S": "星期六",
    "U": "星期日",
}
_DAY_ALIASES = {
    "M": "M", "MON": "M", "MONDAY": "M", "一": "M", "星期一": "M", "週一": "M", "周一": "M", "1": "M",
    "T": "T", "TUE": "T", "TUESDAY": "T", "二": "T", "星期二": "T", "週二": "T", "周二": "T", "2": "T",
    "W": "W", "WED": "W", "WEDNESDAY": "W", "三": "W", "星期三": "W", "週三": "W", "周三": "W", "3": "W",
    "R": "R", "THU": "R", "THURSDAY": "R", "四": "R", "星期四": "R", "週四": "R", "周四": "R", "4": "R",
    "F": "F", "FRI": "F", "FRIDAY": "F", "五": "F", "星期五": "F", "週五": "F", "周五": "F", "5": "F",
    "S": "S", "SAT": "S", "SATURDAY": "S", "六": "S", "星期六": "S", "週六": "S", "周六": "S", "6": "S",
    "U": "U", "SUN": "U", "SUNDAY": "U", "日": "U", "天": "U", "星期日": "U", "週日": "U", "周日": "U", "7": "U",
}

READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}

WRITE_ANNOTATIONS = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "moodle_assignments",
        "description": (
            "查詢使用者在臺科大 Moodle 的作業清單與即將截止的待辦事項（唯讀）。"
            "適合回答「我這週有什麼作業」、「最近有什麼死線」等問題。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "查詢未來幾天內截止的作業（預設 14，範圍 1-180；同時包含近 7 天內已逾期項目）。",
                    "default": 14,
                    "minimum": 1,
                    "maximum": 180,
                },
                "include_all": {
                    "type": "boolean",
                    "description": "若為 true，回傳所有修習課程的全部作業（不限天數，包含未設定截止日的作業）。",
                    "default": False,
                },
                "course_filter": {
                    "type": "string",
                    "description": "可選，依課程名稱關鍵字篩選作業。",
                },
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "moodle_assignment_detail",
        "description": (
            "取得單份 Moodle 作業的完整說明（intro）並自動下載附件抽成純文字（支援 PDF、DOCX、TXT、程式碼等）（唯讀）。"
            "請先透過 moodle_assignments 取得 course_id 與 assignment_id。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "assignment_id": {
                    "type": "integer",
                    "description": "作業編號（由 moodle_assignments 回傳的 id）。",
                },
                "course_id": {
                    "type": "integer",
                    "description": "可選，課程編號（由 moodle_assignments 回傳的 course_id；省略時會自動查詢）。",
                },
                "include_attachments": {
                    "type": "boolean",
                    "description": "是否下載並抽取作業附件文字（預設 true）。",
                    "default": True,
                },
                "max_chars_per_file": {
                    "type": "integer",
                    "description": "單一附件最多回傳字數（預設 12000，範圍 1000-25000）。",
                    "default": 12000,
                    "minimum": 1000,
                    "maximum": 25000,
                },
            },
            "required": ["assignment_id"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "moodle_submit_assignment",
        "description": (
            "上傳文字或檔案並繳交 Moodle 作業（寫入操作）。"
            "預設 draft_only=true 只先儲存為草稿；若設為 draft_only=false 則會正式送出評分。"
            "請先透過 moodle_assignments 確認 assignment_id。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "assignment_id": {
                    "type": "integer",
                    "description": "Moodle 作業編號（由 moodle_assignments 回傳的 id）。",
                },
                "text_content": {
                    "type": "string",
                    "description": "可選，線上文字繳交內容（純文字會自動轉為 HTML 段落）。",
                },
                "filename": {
                    "type": "string",
                    "description": "可選，要上傳的檔名（例如 hw1.py、report.txt、solution.pdf），需搭配 file_content 或 file_content_base64。",
                },
                "file_content": {
                    "type": "string",
                    "description": "可選，上傳檔案的 UTF-8 純文字／程式碼內容。",
                },
                "file_content_base64": {
                    "type": "string",
                    "description": "可選，上傳二進位檔案的 Base64 編碼內容（例如 PDF、DOCX、ZIP）。",
                },
                "draft_only": {
                    "type": "boolean",
                    "description": "若為 true（預設），只儲存為草稿；設為 false 則正式送出評分。",
                    "default": True,
                },
            },
            "required": ["assignment_id"],
            "additionalProperties": False,
        },
        "annotations": WRITE_ANNOTATIONS,
    },
    {
        "name": "moodle_course_materials",
        "description": (
            "列出臺科大 Moodle 課程教材／資源區的章節與講義、投影片（PDF／PPTX）、補充檔案清單（唯讀）。"
            "不提供 course_id 與 course_filter 時，會先列出所有修習課程清單。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "course_id": {
                    "type": "integer",
                    "description": "可選，指定課程編號。",
                },
                "course_filter": {
                    "type": "string",
                    "description": "可選，依課程名稱或簡稱關鍵字篩選（例如「演算法」、「作業系統」）。",
                },
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "moodle_read_material",
        "description": (
            "下載並讀取 Moodle 課程教材／資源區的指定檔案（講義、投影片 PPTX、PDF、DOCX、TXT、程式碼），"
            "抽成純文字回傳供分析整理（唯讀）。支援檔名精確或關鍵字比對（例如 Lecture 4）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {
                    "type": "string",
                    "description": "要讀取的檔案名稱或關鍵字（例如「Lecture 4.pdf」或「Lecture 4」）。",
                },
                "course_id": {
                    "type": "integer",
                    "description": "可選，指定課程編號以加快定位。",
                },
                "course_filter": {
                    "type": "string",
                    "description": "可選，依課程名稱關鍵字縮小搜尋範圍。",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "最多回傳字數（預設 15000，範圍 1000-30000）。",
                    "default": 15000,
                    "minimum": 1000,
                    "maximum": 30000,
                },
            },
            "required": ["filename"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "moodle_grades",
        "description": (
            "查詢使用者在臺科大 Moodle 各修習課程的成績與教師回饋（唯讀）。"
            "可透過 course_filter 篩選特定課程。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "course_filter": {
                    "type": "string",
                    "description": "可選，依課程名稱或簡稱關鍵字篩選（留空則查詢所有進行中課程）。",
                },
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "moodle_notifications",
        "description": "查詢使用者在臺科大 Moodle 的最新站內通知（唯讀）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "最多回傳幾筆最新通知（預設 10，範圍 1-30）。",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 30,
                },
                "unread_only": {
                    "type": "boolean",
                    "description": "若為 true，僅回傳未讀通知。",
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "search_courses",
        "description": (
            "查詢臺科大課程資訊（唯讀）。支援自然語言條件（課名、課號、教師、星期節次、"
            "通識向度、英文授課、有空位等）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "查詢關鍵字或自然語言條件，例如「週四下午英文通識」、「微積分」、「CS1001301」。",
                },
                "semester": {
                    "type": "string",
                    "description": "可選，學期代碼（例如 1152），留空使用系統預設學期。",
                },
                "only_available": {
                    "type": "boolean",
                    "description": "若為 true，只顯示目前仍有剩餘名額的課程。",
                    "default": False,
                },
                "limit": {
                    "type": "integer",
                    "description": "最多回傳幾筆課程（預設 10，範圍 1-25）。",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 25,
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "my_timetable",
        "description": (
            "查詢使用者的個人週課表（唯讀），回傳已選課程清單與依星期排列的上課節次與實際時間。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "semester": {
                    "type": "string",
                    "description": "可選，學期代碼（例如 1152），留空使用系統預設學期。",
                },
                "day": {
                    "type": "string",
                    "description": "可選，篩選特定星期（如 M/T/W/R/F/S/U 或 星期一~星期日）。",
                },
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
]


def _extract_pdf_text(data: bytes, *, max_chars: int = 12000) -> tuple[str, bool, str]:
    """從 PDF bytes 抽取純文字，回傳 (text, truncated, method)。"""
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(io.BytesIO(data))
        parts = []
        for idx, page in enumerate(reader.pages[:40], start=1):
            txt = (page.extract_text() or "").strip()
            if txt:
                parts.append(f"--- Page {idx} ---\n{txt}")
        combined = "\n\n".join(parts).strip()
        if combined:
            if len(combined) > max_chars:
                return combined[:max_chars], True, "pypdf"
            return combined, False, "pypdf"
    except ImportError:
        pass
    except Exception as exc:
        logger.debug("pypdf 抽取 PDF 失敗，改用 fallback：%s", exc)

    # 零相依 fallback：嘗試解壓 FlateDecode 串流並抽出括號文字
    chunks: list[str] = []
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.DOTALL):
        raw_stream = match.group(1)
        decoded = raw_stream
        try:
            decoded = zlib.decompress(raw_stream)
        except Exception:
            pass
        for txt_match in re.finditer(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)\s*Tj", decoded):
            token = txt_match.group(1).replace(rb"\(", b"(").replace(rb"\)", b")").replace(rb"\\", b"\\")
            try:
                s = token.decode("utf-8")
            except UnicodeDecodeError:
                s = token.decode("latin-1", errors="ignore")
            s = s.strip()
            if s:
                chunks.append(s)
    fallback_text = " ".join(chunks).strip()
    if fallback_text:
        if len(fallback_text) > max_chars:
            return fallback_text[:max_chars], True, "fallback"
        return fallback_text, False, "fallback"
    return "", False, "none"


def _extract_pptx_text(data: bytes, *, max_chars: int = 15000) -> tuple[str, bool]:
    """使用標準函式庫從 PPTX bytes 依投影片順序抽取純文字。"""
    slide_re = re.compile(r"^ppt/slides/slide(\d+)\.xml$")
    slides: list[tuple[int, str]] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for name in zf.namelist():
            m = slide_re.match(name)
            if m:
                slides.append((int(m.group(1)), name))
        slides.sort(key=lambda item: item[0])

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

    combined = "\n\n".join(parts).strip()
    if len(combined) > max_chars:
        return combined[:max_chars], True
    return combined, False


def _extract_material_text(
    filename: str,
    raw_bytes: bytes,
    *,
    mimetype: str = "",
    max_chars: int = 15000,
) -> dict[str, Any]:
    """統一抽取教材／附件純文字（支援 PPTX / PDF / DOCX / TXT / 程式碼）。"""
    ext = Path(filename).suffix.lower()
    if ext == ".pptx" or mimetype == "application/vnd.openxmlformats-officedocument.presentationml.presentation":
        try:
            pptx_text, truncated = _extract_pptx_text(raw_bytes, max_chars=max_chars)
        except Exception as exc:
            return {"status": "parse_error", "note": f"PPTX 解析失敗：{type(exc).__name__}"}
        if pptx_text:
            return {"status": "extracted", "extractor": "pptx", "truncated": truncated, "text_content": pptx_text}
        return {"status": "empty_pptx", "note": "此 PPTX 投影片中沒有可讀取的文字內容（可能全為圖片）。"}

    try:
        parsed = parse_uploaded_file(
            filename,
            raw_bytes,
            content_type=mimetype or None,
            max_text_chars=max_chars,
        )
    except UnsupportedFileError as exc:
        return {"status": "unsupported", "note": str(exc)}

    if parsed.kind == "text":
        return {"status": "extracted", "truncated": parsed.truncated, "text_content": parsed.text_content}
    if parsed.kind == "pdf":
        pdf_text, truncated, method = _extract_pdf_text(raw_bytes, max_chars=max_chars)
        if pdf_text:
            return {"status": "extracted", "extractor": method, "truncated": truncated, "text_content": pdf_text}
        return {"status": "unreadable_pdf", "note": "此 PDF 可能為掃描圖片或加密格式，無法直接抽取純文字。"}
    if parsed.kind == "image":
        return {"status": "image_not_text", "note": "此檔案為圖片檔，MCP 文字介面無法直接傳送原始圖片。"}
    return {"status": "unsupported"}


async def _ocr_pdf_with_gemini(filename: str, raw_bytes: bytes, *, max_chars: int = 15000) -> str:
    """當 PDF 為掃描圖片而無法直接抽字時，改用 Gemini 多模態讀取文字內容。"""
    if not getattr(bot_config, "GEMINI_API_KEY", ""):
        return ""
    try:
        from gemini_client import generate_text

        prompt = (
            f"請完整讀取這份 PDF 檔案（{filename}）的文字、標題、步驟、表格與圖表重點，"
            "以繁體中文搭配原文專有名詞清楚整理輸出，不要遺漏實驗要求、截止規則或重要參數。"
        )
        text = await generate_text(
            prompt,
            attachments=[("application/pdf", raw_bytes)],
        )
        cleaned = str(text or "").strip()
        return cleaned[:max_chars] if cleaned else ""
    except Exception as exc:
        logger.warning("Gemini PDF OCR 備援失敗（%s）：%s", filename, exc)
        return ""


async def _extract_material_text_async(
    filename: str,
    raw_bytes: bytes,
    *,
    mimetype: str = "",
    max_chars: int = 15000,
) -> dict[str, Any]:
    """統一抽取教材／附件純文字（PPTX / PDF / DOCX / TXT），掃描型 PDF 自動啟用 Gemini 備援。"""
    result = _extract_material_text(filename, raw_bytes, mimetype=mimetype, max_chars=max_chars)
    if result.get("status") == "unreadable_pdf":
        ocr_text = await _ocr_pdf_with_gemini(filename, raw_bytes, max_chars=max_chars)
        if ocr_text:
            return {
                "status": "extracted",
                "extractor": "gemini_ocr",
                "truncated": len(ocr_text) >= max_chars,
                "text_content": ocr_text,
            }
    return result


def _clamp_int(value: Any, default: int, min_val: int, max_val: int) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return max(min_val, min(max_val, num))


def _format_dt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(TAIPEI_TZ).strftime("%Y-%m-%d %H:%M (%a)")


def _normalize_day_filter(day: str | None) -> str | None:
    raw = str(day or "").strip().upper()
    if not raw:
        return None
    return _DAY_ALIASES.get(raw)


_current_user_id: contextvars.ContextVar[str] = contextvars.ContextVar("mcp_current_user_id", default="")


class CampusToolRuntime:
    """封裝唯讀工具執行環境，便於測試注入 mock store 與 client。"""

    def __init__(
        self,
        *,
        moodle_store: MoodleStore | None = None,
        timetable_store: TimetableStore | None = None,
        default_user_id: str | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.moodle_store = moodle_store if moodle_store is not None else default_moodle_store
        self.timetable_store = timetable_store if timetable_store is not None else default_timetable_store
        self._explicit_user_id = (default_user_id or "").strip()
        self._now_fn = now_fn or (lambda: datetime.now(TAIPEI_TZ))

    def resolve_user_id(self) -> str:
        """解析目前請求對應的使用者 ID（個人 key/OAuth token 綁定的 Discord ID 優先）。"""
        current = _current_user_id.get().strip()
        if current:
            return current
        if self._explicit_user_id:
            return self._explicit_user_id
        for env_name in ("MCP_DEFAULT_USER_ID", "ADMIN_NOTIFY_USER_ID"):
            val = os.getenv(env_name, "").strip()
            if val:
                return val
        self.moodle_store.reload()
        bindings = self.moodle_store.list_bindings()
        if len(bindings) == 1:
            return bindings[0].user_id
        raise MoodleError(
            "尚未設定 MCP_DEFAULT_USER_ID（且本機無法唯一推斷使用者）。"
            "請在 .env 設定 MCP_DEFAULT_USER_ID=<你的 Discord User ID>。"
        )

    def _get_moodle_credentials(self) -> tuple[str, int, str, str]:
        """回傳 (token, moodle_userid, base_url, user_id)；絕不回傳給外部呼叫端。"""
        user_id = self.resolve_user_id()
        self.moodle_store.reload()
        binding = self.moodle_store.get_binding(user_id)
        if binding is None:
            raise MoodleError(
                "尚未綁定 Moodle 帳號。請先在 Discord 使用 `/moodle` 完成 SSO 綁定。"
            )
        token = self.moodle_store.get_decrypted_secret(user_id)
        if not binding.moodle_userid:
            raise MoodleError("Moodle 綁定資料缺少使用者編號，請在 Discord 重新綁定一次。")
        return token, int(binding.moodle_userid), binding.base_url, user_id

    async def moodle_assignments(self, args: dict[str, Any]) -> dict[str, Any]:
        days = _clamp_int(args.get("days", 14), default=14, min_val=1, max_val=180)
        include_all = bool(args.get("include_all", False))
        course_filter = str(args.get("course_filter") or "").strip().lower()
        now = self._now_fn().astimezone(TAIPEI_TZ)

        token, moodle_userid, base_url, _ = self._get_moodle_credentials()
        courses = await fetch_token_courses(token, moodle_userid, base_url=base_url)
        if course_filter:
            courses = [
                c for c in courses
                if course_filter in c.fullname.lower() or course_filter in c.shortname.lower()
            ]
        if not courses:
            return {
                "checked_at": _format_dt(now),
                "days": days,
                "count": 0,
                "assignments": [],
                "message": "找不到符合條件的 Moodle 課程。" if course_filter else "目前沒有進行中的 Moodle 課程。",
            }

        raw_assignments = await fetch_token_assignments(
            token,
            [c.course_id for c in courses],
            base_url=base_url,
        )

        min_cutoff = now - timedelta(days=7)
        max_cutoff = now + timedelta(days=days)
        items: list[dict[str, Any]] = []
        for a in raw_assignments:
            due: datetime | None = a.get("duedate")
            if not include_all:
                if due is None:
                    continue
                due_local = due.astimezone(TAIPEI_TZ)
                if due_local < min_cutoff or due_local > max_cutoff:
                    continue

            status = "no_due_date"
            relative = "無截止日期"
            if due is not None:
                due_local = due.astimezone(TAIPEI_TZ)
                relative = format_relative_time(due_local, now)
                status = "overdue" if due_local < now else "upcoming"

            items.append(
                {
                    "id": a.get("id"),
                    "course_id": a.get("course_id"),
                    "course_name": a.get("course_name", ""),
                    "name": a.get("name", ""),
                    "due_at": _format_dt(due),
                    "cutoff_at": _format_dt(a.get("cutoffdate")),
                    "relative_due": relative,
                    "status": status,
                }
            )

        return {
            "checked_at": _format_dt(now),
            "days": days,
            "include_all": include_all,
            "count": len(items),
            "assignments": items,
        }

    async def moodle_assignment_detail(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            assignment_id = int(args.get("assignment_id"))
        except (TypeError, ValueError):
            raise ValueError("參數 assignment_id 必須為整數。")
        course_id_raw = args.get("course_id")
        include_attachments = bool(args.get("include_attachments", True))
        max_chars = _clamp_int(args.get("max_chars_per_file", 12000), default=12000, min_val=1000, max_val=25000)
        now = self._now_fn().astimezone(TAIPEI_TZ)

        token, moodle_userid, base_url, _ = self._get_moodle_credentials()

        course_id: int | None = None
        if course_id_raw is not None and str(course_id_raw).strip() != "":
            try:
                course_id = int(course_id_raw)
            except (TypeError, ValueError):
                raise ValueError("參數 course_id 必須為整數。")
        else:
            courses = await fetch_token_courses(token, moodle_userid, base_url=base_url)
            all_assigns = await fetch_token_assignments(
                token, [c.course_id for c in courses], base_url=base_url
            )
            for a in all_assigns:
                if int(a.get("id") or 0) == assignment_id:
                    course_id = int(a.get("course_id") or 0)
                    break
            if not course_id:
                raise MoodleError(f"找不到編號為 {assignment_id} 的 Moodle 作業。")

        detail = await fetch_token_assignment_detail(
            token,
            course_id,
            assignment_id,
            base_url=base_url,
        )
        if detail is None:
            raise MoodleError(f"找不到作業詳情（course_id={course_id}, assignment_id={assignment_id}）。")

        attachments_out: list[dict[str, Any]] = []
        raw_atts = (detail.get("attachments") or [])[:5]
        for att in raw_atts:
            fname = str(att.get("filename") or "attachment").strip()
            fsize = int(att.get("filesize") or 0)
            mime = str(att.get("mimetype") or "").strip()
            furl = str(att.get("fileurl") or "").strip()
            item_out: dict[str, Any] = {
                "filename": fname,
                "filesize": fsize,
                "mimetype": mime,
            }
            if not include_attachments or not furl:
                item_out["status"] = "skipped"
                attachments_out.append(item_out)
                continue

            try:
                raw_bytes = await download_moodle_file(token, furl)
                extracted = await _extract_material_text_async(
                    fname,
                    raw_bytes,
                    mimetype=mime,
                    max_chars=max_chars,
                )
                item_out.update(extracted)
            except Exception as exc:
                item_out["status"] = "download_error"
                item_out["note"] = f"附件讀取失敗：{type(exc).__name__}"
            attachments_out.append(item_out)

        due = detail.get("duedate")
        return {
            "checked_at": _format_dt(now),
            "id": detail.get("id"),
            "course_id": detail.get("course_id"),
            "course_name": detail.get("course_name", ""),
            "name": detail.get("name", ""),
            "due_at": _format_dt(due),
            "cutoff_at": _format_dt(detail.get("cutoffdate")),
            "relative_due": format_relative_time(due.astimezone(TAIPEI_TZ), now) if due else "無截止日期",
            "intro": detail.get("intro", ""),
            "attachment_count": len(attachments_out),
            "attachments": attachments_out,
        }

    async def moodle_submit_assignment(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            assignment_id = int(args.get("assignment_id"))
        except (TypeError, ValueError):
            raise ValueError("參數 assignment_id 必須為整數。")

        text_content = args.get("text_content")
        filename = str(args.get("filename") or "").strip()
        file_content = args.get("file_content")
        file_content_b64 = args.get("file_content_base64")
        draft_only = bool(args.get("draft_only", True))

        has_text = isinstance(text_content, str) and text_content.strip() != ""
        has_file = bool(filename and (file_content is not None or file_content_b64 is not None))
        if not has_text and not has_file:
            raise ValueError("請至少提供 text_content，或同時提供 filename 與 file_content / file_content_base64。")

        file_bytes: bytes | None = None
        safe_filename = ""
        if has_file:
            safe_filename = Path(filename.replace("\\", "/")).name.strip()
            if not safe_filename or safe_filename in {".", ".."}:
                raise ValueError("無效的檔案名稱。")
            if file_content_b64 is not None:
                try:
                    file_bytes = base64.b64decode(str(file_content_b64).strip(), validate=True)
                except Exception as exc:
                    raise ValueError(f"file_content_base64 格式無效：{exc}") from exc
            else:
                file_bytes = str(file_content).encode("utf-8")

        text_html: str | None = None
        if has_text:
            escaped = html_lib.escape(str(text_content).strip()).replace("\n", "<br>")
            text_html = f"<p>{escaped}</p>"

        now = self._now_fn().astimezone(TAIPEI_TZ)
        token, _, base_url, _ = self._get_moodle_credentials()

        draft_itemid: int | None = None
        if file_bytes is not None:
            draft_itemid = await upload_moodle_draft_file(
                token,
                safe_filename,
                file_bytes,
                base_url=base_url,
            )

        res = await submit_token_assignment(
            token,
            assignment_id,
            text_html=text_html,
            draft_itemid=draft_itemid,
            submit_for_grading=not draft_only,
            base_url=base_url,
        )

        return {
            "submitted_at": _format_dt(now),
            "assignment_id": assignment_id,
            "mode": "draft" if draft_only else "submitted_for_grading",
            "uploaded_file": safe_filename or None,
            "uploaded_bytes": len(file_bytes) if file_bytes is not None else 0,
            "has_online_text": has_text,
            "saved": bool(res.get("saved")),
            "submitted_for_grading": bool(res.get("submitted_for_grading")),
            "warnings": res.get("warnings") or [],
        }

    async def moodle_course_materials(self, args: dict[str, Any]) -> dict[str, Any]:
        course_id_raw = args.get("course_id")
        course_filter = str(args.get("course_filter") or "").strip().lower()
        now = self._now_fn().astimezone(TAIPEI_TZ)

        token, moodle_userid, base_url, _ = self._get_moodle_credentials()
        all_courses = await fetch_token_courses(token, moodle_userid, base_url=base_url)

        target_courses = all_courses
        if course_id_raw is not None and str(course_id_raw).strip() != "":
            try:
                cid = int(course_id_raw)
            except (TypeError, ValueError):
                raise ValueError("參數 course_id 必須為整數。")
            target_courses = [c for c in all_courses if c.course_id == cid]
        elif course_filter:
            target_courses = [
                c for c in all_courses
                if course_filter in c.fullname.lower() or course_filter in c.shortname.lower()
            ]
        else:
            # 未指定課程時，先回傳所有進行中課程與 course_id（最多同時展開前 6 門課的檔案清單）
            target_courses = all_courses[:6]

        if not target_courses:
            return {
                "checked_at": _format_dt(now),
                "course_count": 0,
                "courses": [],
                "available_courses": [
                    {"course_id": c.course_id, "course_name": c.fullname, "shortname": c.shortname}
                    for c in all_courses
                ],
                "message": "找不到符合條件的 Moodle 課程。",
            }

        results = await asyncio.gather(
            *(
                fetch_token_course_contents(token, c.course_id, base_url=base_url, include_fileurls=False)
                for c in target_courses
            ),
            return_exceptions=True,
        )

        courses_out: list[dict[str, Any]] = []
        for course, res in zip(target_courses, results):
            if isinstance(res, Exception):
                courses_out.append(
                    {
                        "course_id": course.course_id,
                        "course_name": course.fullname,
                        "error": str(res),
                        "sections": [],
                    }
                )
                continue
            cleaned_sections = []
            for sec in res:
                mods = [
                    {
                        "name": m.get("name", ""),
                        "modname": m.get("modname", ""),
                        "files": m.get("files") or [],
                    }
                    for m in (sec.get("modules") or [])
                    if (m.get("files") or m.get("modname") in {"resource", "folder", "url", "page"})
                ]
                if mods:
                    cleaned_sections.append({"section": sec.get("name", ""), "items": mods})
            courses_out.append(
                {
                    "course_id": course.course_id,
                    "course_name": course.fullname,
                    "sections": cleaned_sections,
                }
            )

        return {
            "checked_at": _format_dt(now),
            "course_count": len(courses_out),
            "total_enrolled_courses": len(all_courses),
            "courses": courses_out,
        }

    async def moodle_read_material(self, args: dict[str, Any]) -> dict[str, Any]:
        target_name = str(args.get("filename") or "").strip()
        if not target_name:
            raise ValueError("參數 filename 不可為空。")
        course_id_raw = args.get("course_id")
        course_filter = str(args.get("course_filter") or "").strip().lower()
        max_chars = _clamp_int(args.get("max_chars", 15000), default=15000, min_val=1000, max_val=30000)
        now = self._now_fn().astimezone(TAIPEI_TZ)

        token, moodle_userid, base_url, _ = self._get_moodle_credentials()
        all_courses = await fetch_token_courses(token, moodle_userid, base_url=base_url)

        target_courses = all_courses
        if course_id_raw is not None and str(course_id_raw).strip() != "":
            try:
                cid = int(course_id_raw)
            except (TypeError, ValueError):
                raise ValueError("參數 course_id 必須為整數。")
            target_courses = [c for c in all_courses if c.course_id == cid]
        elif course_filter:
            target_courses = [
                c for c in all_courses
                if course_filter in c.fullname.lower() or course_filter in c.shortname.lower()
            ]
        target_courses = target_courses[:12]

        contents_list = await asyncio.gather(
            *(
                fetch_token_course_contents(token, c.course_id, base_url=base_url, include_fileurls=True)
                for c in target_courses
            ),
            return_exceptions=True,
        )

        needle = target_name.lower()
        exact_match: tuple[Any, str, str, dict[str, Any]] | None = None
        partial_matches: list[tuple[Any, str, str, dict[str, Any]]] = []

        for course, sections in zip(target_courses, contents_list):
            if isinstance(sections, Exception):
                continue
            for sec in sections:
                sec_name = str(sec.get("name") or "")
                for mod in sec.get("modules") or []:
                    mod_name = str(mod.get("name") or "")
                    for fe in mod.get("file_entries") or []:
                        fname = str(fe.get("filename") or "").strip()
                        if not fname or not fe.get("fileurl"):
                            continue
                        low_fname = fname.lower()
                        low_mod = mod_name.lower()
                        if low_fname == needle or low_mod == needle:
                            exact_match = (course, sec_name, mod_name, fe)
                            break
                        if needle in low_fname or needle in low_mod:
                            partial_matches.append((course, sec_name, mod_name, fe))
                    if exact_match is not None:
                        break
                if exact_match is not None:
                    break
            if exact_match is not None:
                break

        chosen = exact_match or (partial_matches[0] if partial_matches else None)
        if chosen is None:
            raise MoodleError(f"在課程教材區找不到名稱包含「{target_name}」的檔案。")

        course, sec_name, mod_name, fe = chosen
        fname = str(fe["filename"])
        mime = str(fe.get("mimetype") or "")
        fsize = int(fe.get("filesize") or 0)

        raw_bytes = await download_moodle_file(token, str(fe["fileurl"]))
        extracted = await _extract_material_text_async(fname, raw_bytes, mimetype=mime, max_chars=max_chars)

        return {
            "checked_at": _format_dt(now),
            "course_id": course.course_id,
            "course_name": course.fullname,
            "section": sec_name,
            "module_name": mod_name,
            "filename": fname,
            "filesize": fsize,
            "mimetype": mime,
            "other_matches": [
                {"course_name": c.fullname, "filename": entry["filename"]}
                for c, _, _, entry in partial_matches[1:6]
            ],
            **extracted,
        }

    async def moodle_grades(self, args: dict[str, Any]) -> dict[str, Any]:
        course_filter = str(args.get("course_filter") or "").strip().lower()
        now = self._now_fn().astimezone(TAIPEI_TZ)

        token, moodle_userid, base_url, _ = self._get_moodle_credentials()
        courses = await fetch_token_courses(token, moodle_userid, base_url=base_url)
        if course_filter:
            courses = [
                c for c in courses
                if course_filter in c.fullname.lower() or course_filter in c.shortname.lower()
            ]
        courses = courses[:15]
        if not courses:
            return {
                "checked_at": _format_dt(now),
                "course_count": 0,
                "courses": [],
                "message": "找不到符合條件的 Moodle 課程。",
            }

        results = await asyncio.gather(
            *(
                fetch_token_grades(token, c.course_id, moodle_userid, base_url=base_url)
                for c in courses
            ),
            return_exceptions=True,
        )

        course_grades: list[dict[str, Any]] = []
        for course, res in zip(courses, results):
            if isinstance(res, Exception):
                course_grades.append(
                    {
                        "course_id": course.course_id,
                        "course_name": course.fullname,
                        "error": str(res),
                        "items": [],
                    }
                )
            else:
                course_grades.append(
                    {
                        "course_id": course.course_id,
                        "course_name": course.fullname,
                        "items": res,
                    }
                )

        return {
            "checked_at": _format_dt(now),
            "course_count": len(course_grades),
            "courses": course_grades,
        }

    async def moodle_notifications(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = _clamp_int(args.get("limit", 10), default=10, min_val=1, max_val=30)
        unread_only = bool(args.get("unread_only", False))
        now = self._now_fn().astimezone(TAIPEI_TZ)

        token, moodle_userid, base_url, _ = self._get_moodle_credentials()
        raw = await fetch_token_notifications(
            token,
            moodle_userid,
            limit=limit,
            base_url=base_url,
        )
        items: list[dict[str, Any]] = []
        for n in raw:
            if unread_only and n.get("read"):
                continue
            items.append(
                {
                    "subject": n.get("subject", ""),
                    "message": n.get("message", ""),
                    "created_at": _format_dt(n.get("timecreated")),
                    "read": bool(n.get("read")),
                    "url": n.get("contexturl", ""),
                }
            )

        return {
            "checked_at": _format_dt(now),
            "count": len(items),
            "notifications": items,
        }

    async def search_courses(self, args: dict[str, Any]) -> dict[str, Any]:
        query_text = str(args.get("query") or "").strip()
        if not query_text:
            raise ValueError("參數 query 不可為空。")
        semester = str(args.get("semester") or "").strip() or bot_config.COURSE_SEMESTER
        only_available = bool(args.get("only_available", False))
        limit = _clamp_int(args.get("limit", 10), default=10, min_val=1, max_val=25)

        parsed = parse_query_rules(query_text)
        q = query_from_parsed(
            parsed,
            only_available=only_available,
            semester=semester,
        )
        outcome = await run_search(q)

        courses_out: list[dict[str, Any]] = []
        for c in outcome.courses[:limit]:
            si = seat_info(c)
            courses_out.append(
                {
                    "course_no": str(c.get("CourseNo") or "").strip(),
                    "course_name": str(c.get("CourseName") or "").strip(),
                    "teacher": str(c.get("CourseTeacher") or "").strip(),
                    "credits": str(c.get("CreditPoint") or "").strip(),
                    "time_slots": str(c.get("Node") or "").strip(),
                    "classroom": str(c.get("ClassRoomNo") or "").strip(),
                    "dimension": str(c.get("Dimension") or "").strip(),
                    "enrolled": si.enrolled,
                    "capacity": si.capacity,
                    "remaining": si.remaining,
                    "is_unlimited": si.unlimited,
                    "notes": str(c.get("Contents") or c.get("CourseNotes") or "").strip()[:200],
                }
            )

        return {
            "query": query_text,
            "semester": semester,
            "total_matched": len(outcome.courses),
            "returned": len(courses_out),
            "api_failed": outcome.api_failed,
            "courses": courses_out,
        }

    async def my_timetable(self, args: dict[str, Any]) -> dict[str, Any]:
        semester = str(args.get("semester") or "").strip() or bot_config.COURSE_SEMESTER
        day_filter_raw = args.get("day")
        day_filter = _normalize_day_filter(day_filter_raw)
        if day_filter_raw and day_filter is None:
            raise ValueError(f"無法辨識星期參數：{day_filter_raw}（請使用 M/T/W/R/F/S/U 或 星期一~星期日）。")

        user_id = self.resolve_user_id()
        self.timetable_store.reload()
        courses = self.timetable_store.get_courses(user_id, semester=semester)

        schedule_by_day: dict[str, list[dict[str, Any]]] = {d: [] for d in _DAY_ORDER}
        course_list: list[dict[str, Any]] = []

        for c in courses:
            cno = str(c.get("course_no") or c.get("CourseNo") or "").strip()
            cname = str(c.get("course_name") or c.get("CourseName") or "").strip()
            teacher = str(c.get("teacher") or c.get("CourseTeacher") or "").strip()
            node = str(c.get("node") or c.get("Node") or "").strip()
            room = str(c.get("classroom") or c.get("ClassRoomNo") or "").strip()
            credits = str(c.get("credits") or c.get("CreditPoint") or "").strip()

            intervals = node_to_intervals(node, course_no=cno)
            if day_filter and not any(iv.day == day_filter for iv in intervals):
                continue

            course_list.append(
                {
                    "course_no": cno,
                    "course_name": cname,
                    "teacher": teacher,
                    "credits": credits,
                    "time_slots": node,
                    "classroom": room,
                }
            )
            for iv in intervals:
                if day_filter and iv.day != day_filter:
                    continue
                schedule_by_day.setdefault(iv.day, []).append(
                    {
                        "slot": iv.slot,
                        "time": f"{format_minutes(iv.start_min)}-{format_minutes(iv.end_min)}",
                        "start_min": iv.start_min,
                        "course_no": cno,
                        "course_name": cname,
                        "teacher": teacher,
                        "classroom": room,
                    }
                )

        ordered_schedule: list[dict[str, Any]] = []
        for d in _DAY_ORDER:
            if day_filter and d != day_filter:
                continue
            day_items = sorted(schedule_by_day.get(d, []), key=lambda x: (x["start_min"], x["course_no"]))
            if day_items:
                ordered_schedule.append(
                    {
                        "day_code": d,
                        "day_label": _DAY_LABELS[d],
                        "classes": [
                            {k: v for k, v in item.items() if k != "start_min"}
                            for item in day_items
                        ],
                    }
                )

        return {
            "semester": semester,
            "day_filter": _DAY_LABELS[day_filter] if day_filter else None,
            "course_count": len(course_list),
            "courses": course_list,
            "schedule": ordered_schedule,
        }

    async def call_tool(self, name: str, arguments: dict[str, Any] | None, *, user_id: str = "") -> dict[str, Any]:
        handlers: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = {
            "moodle_assignments": self.moodle_assignments,
            "moodle_assignment_detail": self.moodle_assignment_detail,
            "moodle_submit_assignment": self.moodle_submit_assignment,
            "moodle_course_materials": self.moodle_course_materials,
            "moodle_read_material": self.moodle_read_material,
            "moodle_grades": self.moodle_grades,
            "moodle_notifications": self.moodle_notifications,
            "search_courses": self.search_courses,
            "my_timetable": self.my_timetable,
        }
        handler = handlers.get(name)
        if handler is None:
            raise KeyError(f"未知的工具：{name}")
        token = _current_user_id.set((user_id or "").strip())
        try:
            return await handler(arguments or {})
        finally:
            _current_user_id.reset(token)
