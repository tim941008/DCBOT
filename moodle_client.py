"""Moodle 5.1 Web Services 與 ICS 行事曆整合客戶端。"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from typing import Any, Iterable, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp

from config import MOODLE_BASE_URL, get_proxy_url
from moodle_security import (
    MoodleAuthError,
    MoodleError,
    MoodleNetworkError,
    MoodleParseError,
    MoodleSSRFError,
    redact_secret,
    validate_moodle_url,
    validate_redirect_target,
)

logger = logging.getLogger(__name__)

TAIPEI_TZ = timezone(timedelta(hours=8), "Asia/Taipei")
DEFAULT_HTTP_TIMEOUT = 15.0
MAX_ICS_BYTES = 16 * 1024 * 1024  # 16 MB 安全上限（site_info 含全部函式清單，回應很大）
MAX_REDIRECTS = 2

_AUTH_ERROR_CODES = {
    "invalidtoken",
    "accessexception",
    "nopermissions",
    "requireloginerror",
    "servicenotavailable",
    "webservicetokenerror",
}

_ICS_ESCAPES = (
    ("\\n", "\n"),
    ("\\N", "\n"),
    ("\\,", ","),
    ("\\;", ";"),
    ("\\\\", "\\"),
)


@dataclass(frozen=True)
class MoodleEvent:
    """統一的 Moodle 待辦／行事曆事件模型（ICS 與 Token 模式共用）。"""

    event_id: str
    title: str
    course_name: str
    due_at: datetime
    url: str
    source_mode: Literal["ics", "token"]
    submitted: bool | None = None
    module_name: str = ""


@dataclass(frozen=True)
class MoodleCourse:
    """Moodle 修課清單項目（Token 模式）。"""

    course_id: int
    shortname: str
    fullname: str
    idnumber: str = ""
    visible: bool = True
    startdate: int = 0
    enddate: int = 0


def _resolve_tz(tzid: str | None) -> timezone | ZoneInfo:
    if not tzid:
        return TAIPEI_TZ
    cleaned = tzid.strip().strip('"')
    if cleaned.upper() in {"UTC", "GMT", "Z"}:
        return timezone.utc
    if cleaned in {"Asia/Taipei", "Taipei Standard Time", "CST", "UTC+8"}:
        return TAIPEI_TZ
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return TAIPEI_TZ


def _unescape_ics_text(value: str) -> str:
    text = str(value or "")
    for src, dst in _ICS_ESCAPES:
        text = text.replace(src, dst)
    return text.strip()


def _unfold_ics_lines(ics_text: str) -> list[str]:
    """依 RFC 5545 展開折行（CRLF/LF 後接空白或 Tab 視為上一行延續）。"""
    normalized = str(ics_text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for raw_line in normalized.split("\n"):
        if raw_line.startswith((" ", "\t")) and lines:
            lines[-1] += raw_line[1:]
        else:
            lines.append(raw_line)
    return lines


def _parse_ics_datetime(raw_value: str, params: dict[str, str]) -> datetime | None:
    """解析 ICS 時間格式（UTC Z、TZID、floating time、全天 DATE），統一轉為 Asia/Taipei。"""
    val = str(raw_value or "").strip()
    if not val:
        return None

    value_type = (params.get("VALUE") or "").upper()
    tzid = params.get("TZID")

    # 全天日期 YYYYMMDD（當作當日 23:59 台北時間，避免當天提早被標為逾期）
    if value_type == "DATE" or re.fullmatch(r"\d{8}", val):
        try:
            dt = datetime.strptime(val[:8], "%Y%m%d")
            return dt.replace(hour=23, minute=59, second=0, tzinfo=TAIPEI_TZ)
        except ValueError:
            return None

    # UTC 格式 YYYYMMDDTHHMMSSZ
    if val.endswith("Z"):
        for fmt in ("%Y%m%dT%H%M%SZ", "%Y%m%dT%H%MZ"):
            try:
                dt = datetime.strptime(val, fmt).replace(tzinfo=timezone.utc)
                return dt.astimezone(TAIPEI_TZ)
            except ValueError:
                continue
        return None

    # TZID 或 floating time（floating time 依臺科大所在地視為 Asia/Taipei）
    tz = _resolve_tz(tzid)
    for fmt in ("%Y%m%dT%H%M%S", "%Y%m%dT%H%M"):
        try:
            dt = datetime.strptime(val, fmt).replace(tzinfo=tz)
            return dt.astimezone(TAIPEI_TZ)
        except ValueError:
            continue
    return None


def _parse_ics_property(line: str) -> tuple[str, dict[str, str], str] | None:
    if ":" not in line:
        return None
    left, value = line.split(":", 1)
    parts = left.split(";")
    name = parts[0].strip().upper()
    params: dict[str, str] = {}
    for param in parts[1:]:
        if "=" in param:
            k, v = param.split("=", 1)
            params[k.strip().upper()] = v.strip().strip('"')
    return name, params, value


def parse_ics_events(
    ics_text: str,
    *,
    default_url: str = f"{MOODLE_BASE_URL}/calendar/view.php",
) -> list[MoodleEvent]:
    """解析 Moodle 匯出的 ICS 行事曆字串為 MoodleEvent 清單。"""
    text = str(ics_text or "").lstrip("\ufeff").strip()
    if "BEGIN:VCALENDAR" not in text:
        raise MoodleParseError(
            "這不是有效的 Moodle 行事曆（.ics）檔案，請確認在 Moodle「匯出行事曆」點的是「取得行事曆網址」。"
        )

    lines = _unfold_ics_lines(text)
    events: list[MoodleEvent] = []
    in_event = False
    current: dict[str, Any] = {}

    for line in lines:
        stripped = line.strip()
        if stripped == "BEGIN:VEVENT":
            in_event = True
            current = {}
            continue
        if stripped == "END:VEVENT":
            if in_event:
                due_at = current.get("DUE") or current.get("DTSTART") or current.get("DTEND")
                title = _unescape_ics_text(current.get("SUMMARY") or "")
                if due_at is not None and title:
                    uid = str(current.get("UID") or "").strip()
                    if not uid:
                        uid = f"ics:{title}:{int(due_at.timestamp())}"
                    course_name = _unescape_ics_text(current.get("CATEGORIES") or "") or "未分類課程"
                    event_url = _unescape_ics_text(current.get("URL") or "") or default_url
                    events.append(
                        MoodleEvent(
                            event_id=uid,
                            title=title,
                            course_name=course_name,
                            due_at=due_at,
                            url=event_url,
                            source_mode="ics",
                            submitted=None,
                            module_name="ics",
                        )
                    )
            in_event = False
            current = {}
            continue

        if not in_event:
            continue

        parsed = _parse_ics_property(line)
        if parsed is None:
            continue
        prop, params, value = parsed
        if prop in {"DTSTART", "DTEND", "DUE"}:
            dt = _parse_ics_datetime(value, params)
            if dt is not None:
                current[prop] = dt
        elif prop in {"UID", "SUMMARY", "CATEGORIES", "URL", "DESCRIPTION"}:
            current[prop] = value

    events.sort(key=lambda e: (e.due_at, e.title))
    return events


async def _safe_request(
    method: str,
    url: str,
    *,
    data: dict[str, Any] | None = None,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT,
    allowed_hosts: Iterable[str] | None = None,
    secrets_to_redact: Iterable[str] = (),
    session: aiohttp.ClientSession | None = None,
) -> tuple[int, str]:
    """帶 SSRF 防護、不跨網域重導向、且不洩漏憑證的 HTTP 請求函式。"""
    current_url = validate_moodle_url(url, allowed_hosts=allowed_hosts)
    proxy = get_proxy_url()
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    own_session = session is None
    client = session or aiohttp.ClientSession(timeout=timeout)

    try:
        for _ in range(MAX_REDIRECTS + 1):
            try:
                async with client.request(
                    method,
                    current_url,
                    data=data if method.upper() == "POST" else None,
                    headers={"User-Agent": "MoodleMobile"},
                    proxy=proxy,
                    allow_redirects=False,
                    timeout=timeout,
                ) as resp:
                    if resp.status in {301, 302, 303, 307, 308}:
                        location = resp.headers.get("Location", "")
                        if not location:
                            raise MoodleNetworkError("Moodle 回傳重導向但缺少目標網址。")
                        current_url = validate_redirect_target(
                            current_url,
                            location,
                            allowed_hosts=allowed_hosts,
                        )
                        continue

                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        chunk = await resp.content.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_ICS_BYTES:
                            break
                        chunks.append(chunk)
                    raw = b"".join(chunks)
                    if total > MAX_ICS_BYTES:
                        raise MoodleParseError("Moodle 回傳內容超過大小上限（16 MB）。")
                    text = raw.decode("utf-8", errors="replace")
                    return resp.status, text
            except (MoodleSSRFError, MoodleParseError, MoodleNetworkError):
                raise
            except aiohttp.ClientError as exc:
                safe_msg = redact_secret(str(exc), secrets_to_redact)
                logger.warning("連線 Moodle 失敗：%s", safe_msg)
                raise MoodleNetworkError("目前無法連線到 Moodle，請稍後再試。") from None
            except TimeoutError:
                logger.warning("連線 Moodle 逾時")
                raise MoodleNetworkError("連線 Moodle 逾時，請稍後再試。") from None

        raise MoodleNetworkError("Moodle 重導向次數過多，請確認網址是否正確。")
    finally:
        if own_session:
            await client.close()


def parse_sso_launch_token(text: str) -> str:
    """從 SSO 登入後複製的 moodlemobile://token=... 連結解出 wstoken。

    launch.php 回傳 base64(siteid:::token:::privatetoken)；也接受
    使用者直接貼上 base64 本身或 32 字元 token。
    """
    value = (text or "").strip()
    if "token=" in value:
        value = value.split("token=", 1)[1].split("&", 1)[0].strip()
    if len(value) == 32 and all(c in "0123456789abcdef" for c in value.lower()):
        return value
    # 補齊 base64 padding（複製時可能漏掉尾巴的 =）
    padded = value + "=" * (-len(value) % 4)
    try:
        decoded = base64.b64decode(padded, validate=False).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        raise MoodleParseError("無法解析貼上的連結，請複製完整的 moodlemobile://token=... 連結。") from None
    parts = decoded.split(":::")
    if len(parts) >= 2 and parts[1].strip():
        return parts[1].strip()
    raise MoodleParseError("貼上的內容不是 Moodle SSO Token 連結，請重新複製。")

async def fetch_ics_events(
    ics_url: str,
    *,
    allowed_hosts: Iterable[str] | None = None,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT,
    session: aiohttp.ClientSession | None = None,
) -> list[MoodleEvent]:
    """下載並解析 Moodle ICS 行事曆（含 SSRF 驗證與錯誤分類）。"""
    validated_url = validate_moodle_url(ics_url, allowed_hosts=allowed_hosts)
    status, body = await _safe_request(
        "GET",
        validated_url,
        timeout_seconds=timeout_seconds,
        allowed_hosts=allowed_hosts,
        secrets_to_redact=(validated_url,),
        session=session,
    )
    if status in {401, 403}:
        raise MoodleAuthError("ICS 網址權限失效或 authtoken 過期，請到 Moodle 重新匯出網址。")
    if status != 200:
        raise MoodleNetworkError(f"Moodle 行事曆回應異常（HTTP {status}），請稍後再試。")

    return parse_ics_events(body)


def _check_moodle_json_error(payload: Any, *, token: str = "") -> None:
    """Moodle Web Services 錯誤通常以 HTTP 200 JSON 回傳 exception/errorcode。"""
    if isinstance(payload, dict) and ("exception" in payload or "errorcode" in payload):
        errorcode = str(payload.get("errorcode") or "").strip().lower()
        raw_msg = str(payload.get("message") or payload.get("exception") or "Moodle API 錯誤")
        safe_msg = redact_secret(raw_msg, (token,))
        if errorcode in _AUTH_ERROR_CODES or "token" in errorcode or "access" in errorcode:
            raise MoodleAuthError(
                f"Moodle Token 無效或權限不足（{errorcode or 'auth_error'}）。請確認安全金鑰正確且未過期。"
            )
        raise MoodleError(f"Moodle API 回傳錯誤（{errorcode or 'error'}）：{safe_msg}")


async def call_moodle_ws(
    wsfunction: str,
    token: str,
    *,
    params: dict[str, Any] | None = None,
    base_url: str = MOODLE_BASE_URL,
    allowed_hosts: Iterable[str] | None = None,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT,
    session: aiohttp.ClientSession | None = None,
) -> Any:
    """呼叫 Moodle 5.1 REST Web Service（POST body 傳送 wstoken，處理 HTTP 200 exception）。"""
    clean_token = str(token or "").strip()
    if not clean_token:
        raise MoodleAuthError("Moodle Token 不可為空。")

    endpoint = validate_moodle_url(
        f"{base_url.rstrip('/')}/webservice/rest/server.php",
        allowed_hosts=allowed_hosts,
    )
    form_data: dict[str, Any] = {
        "wstoken": clean_token,
        "wsfunction": wsfunction,
        "moodlewsrestformat": "json",
    }
    if params:
        form_data.update(params)

    status, body = await _safe_request(
        "POST",
        endpoint,
        data=form_data,
        timeout_seconds=timeout_seconds,
        allowed_hosts=allowed_hosts,
        secrets_to_redact=(clean_token,),
        session=session,
    )
    if status in {401, 403}:
        raise MoodleAuthError("Moodle 拒絕存取（HTTP 401/403），請確認 Token 是否有效。")
    if status != 200:
        raise MoodleNetworkError(f"Moodle API 回應異常（HTTP {status}），請稍後再試。")

    try:
        payload = json.loads(body)
    except ValueError:
        # 部分站台會在 JSON 後面附加 PHP 警告等雜訊，嘗試只解第一個 JSON 物件。
        try:
            payload, _ = json.JSONDecoder().raw_decode(body.lstrip("\ufeff \t\r\n"))
        except ValueError as exc:
            snippet = re.sub(r"<[^>]+>", " ", body or "")
            tail = redact_secret(" ".join(re.sub(r"<[^>]+>", " ", body or "").split())[-120:], (clean_token,))
            snippet = redact_secret(" ".join(snippet.split())[:160], (clean_token,)) + f" …尾段：{tail}"
            raise MoodleParseError(
                f"Moodle API 回傳了非 JSON 內容（HTTP {status}）：{snippet or '（空白回應）'}"
            ) from exc

    _check_moodle_json_error(payload, token=clean_token)
    return payload


async def fetch_token_site_info(
    token: str,
    *,
    base_url: str = MOODLE_BASE_URL,
    allowed_hosts: Iterable[str] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> dict[str, Any]:
    """驗證 Token 並取得 Moodle 使用者資訊（core_webservice_get_site_info）。"""
    data = await call_moodle_ws(
        "core_webservice_get_site_info",
        token,
        base_url=base_url,
        allowed_hosts=allowed_hosts,
        session=session,
    )
    if not isinstance(data, dict) or not data.get("userid"):
        raise MoodleAuthError("無法從 Moodle 取得使用者資訊，請確認 Token 權限。")
    return data


async def fetch_token_courses(
    token: str,
    userid: int,
    *,
    base_url: str = MOODLE_BASE_URL,
    allowed_hosts: Iterable[str] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> list[MoodleCourse]:
    """取得 Moodle 使用者修課清單（core_enrol_get_users_courses）。"""
    data = await call_moodle_ws(
        "core_enrol_get_users_courses",
        token,
        params={"userid": int(userid)},
        base_url=base_url,
        allowed_hosts=allowed_hosts,
        session=session,
    )
    if not isinstance(data, list):
        return []
    courses: list[MoodleCourse] = []
    for item in data:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        courses.append(
            MoodleCourse(
                course_id=int(item["id"]),
                shortname=str(item.get("shortname") or "").strip(),
                fullname=str(item.get("fullname") or "").strip(),
                idnumber=str(item.get("idnumber") or "").strip(),
                visible=bool(item.get("visible", True)),
                startdate=int(item.get("startdate") or 0),
                enddate=int(item.get("enddate") or 0),
            )
        )
    return courses


async def fetch_token_events(
    token: str,
    *,
    now: datetime | None = None,
    days_ahead: int = 30,
    days_past: int = 7,
    base_url: str = MOODLE_BASE_URL,
    allowed_hosts: Iterable[str] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> list[MoodleEvent]:
    """透過 Moodle Calendar API 取得待辦動作事件，並嘗試查詢作業繳交狀態。"""
    ref_now = (now or datetime.now(TAIPEI_TZ)).astimezone(TAIPEI_TZ)
    ts_from = int((ref_now - timedelta(days=days_past)).timestamp())
    ts_to = int((ref_now + timedelta(days=days_ahead)).timestamp())

    data = await call_moodle_ws(
        "core_calendar_get_action_events_by_timesort",
        token,
        params={
            "timesortfrom": ts_from,
            "timesortto": ts_to,
            "limitnum": 50,
        },
        base_url=base_url,
        allowed_hosts=allowed_hosts,
        session=session,
    )
    raw_events = data.get("events", []) if isinstance(data, dict) else []
    events: list[MoodleEvent] = []

    for item in raw_events:
        if not isinstance(item, dict):
            continue
        ts = item.get("timesort") or item.get("timestart")
        if not ts:
            continue
        due_at = datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(TAIPEI_TZ)
        event_id = f"ws:{item.get('id', int(ts))}"
        title = str(item.get("name") or item.get("activityname") or "未命名待辦").strip()
        course_obj = item.get("course") if isinstance(item.get("course"), dict) else {}
        course_name = str(
            course_obj.get("fullname") or course_obj.get("shortname") or "未分類課程"
        ).strip()
        url = str(item.get("url") or f"{base_url.rstrip('/')}/calendar/view.php").strip()
        modname = str(item.get("modulename") or "").strip().lower()
        instance_id = item.get("instance")

        submitted: bool | None = None
        if modname == "assign" and instance_id:
            try:
                sub_info = await call_moodle_ws(
                    "mod_assign_get_submission_status",
                    token,
                    params={"assignid": int(instance_id)},
                    base_url=base_url,
                    allowed_hosts=allowed_hosts,
                    session=session,
                )
                if isinstance(sub_info, dict):
                    last_attempt = sub_info.get("lastattempt") or {}
                    submission = last_attempt.get("submission") or {}
                    status = str(submission.get("status") or "").strip().lower()
                    if status == "submitted":
                        submitted = True
                    elif status in {"new", "draft", "reopened", ""}:
                        submitted = False
            except MoodleError:
                submitted = None

        events.append(
            MoodleEvent(
                event_id=event_id,
                title=title,
                course_name=course_name,
                due_at=due_at,
                url=url,
                source_mode="token",
                submitted=submitted,
                module_name=modname,
            )
        )

    events.sort(key=lambda e: (e.due_at, e.title))
    return events


def _strip_html(text: Any) -> str:
    """去除 Moodle 回傳的 HTML 標籤並壓縮空白（回饋／通知內文用）。"""
    cleaned = re.sub(r"<[^>]+>", " ", str(text or ""))
    return " ".join(cleaned.split()).strip()


async def fetch_token_grades(
    token: str,
    courseid: int,
    userid: int,
    *,
    base_url: str = MOODLE_BASE_URL,
    allowed_hosts: Iterable[str] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> list[dict[str, Any]]:
    """取得單一課程成績（gradereport_user_get_grade_items），回傳整理後的成績項目。"""
    data = await call_moodle_ws(
        "gradereport_user_get_grade_items",
        token,
        params={"courseid": int(courseid), "userid": int(userid)},
        base_url=base_url,
        allowed_hosts=allowed_hosts,
        session=session,
    )
    grades: list[dict[str, Any]] = []
    usergrades = data.get("usergrades", []) if isinstance(data, dict) else []
    for usergrade in usergrades if isinstance(usergrades, list) else []:
        if not isinstance(usergrade, dict):
            continue
        for item in usergrade.get("gradeitems", []) or []:
            if not isinstance(item, dict):
                continue
            grades.append(
                {
                    "itemname": str(item.get("itemname") or "未命名項目").strip(),
                    "itemtype": str(item.get("itemtype") or "").strip(),
                    "gradeformatted": str(item.get("gradeformatted") or "").strip(),
                    "percentageformatted": str(item.get("percentageformatted") or "").strip(),
                    "feedback": _strip_html(item.get("feedback")),
                }
            )
    return grades


async def fetch_token_notifications(
    token: str,
    userid: int,
    *,
    limit: int = 10,
    base_url: str = MOODLE_BASE_URL,
    allowed_hosts: Iterable[str] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> list[dict[str, Any]]:
    """取得站內通知（message_popup_get_popup_notifications），最新在前。"""
    data = await call_moodle_ws(
        "message_popup_get_popup_notifications",
        token,
        params={
            "useridto": int(userid),
            "newestfirst": 1,
            "limit": int(limit),
            "offset": 0,
        },
        base_url=base_url,
        allowed_hosts=allowed_hosts,
        session=session,
    )
    notifications: list[dict[str, Any]] = []
    raw = data.get("notifications", []) if isinstance(data, dict) else []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        message = _strip_html(item.get("smallmessage")) or _strip_html(item.get("fullmessage"))
        ts = item.get("timecreated")
        created = (
            datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(TAIPEI_TZ)
            if ts
            else None
        )
        notifications.append(
            {
                "subject": _strip_html(item.get("subject")) or "（無主旨）",
                "message": message,
                "timecreated": created,
                "contexturl": str(item.get("contexturl") or "").strip(),
                "read": bool(item.get("read")),
            }
        )
    return notifications


async def fetch_token_course_contents(
    token: str,
    courseid: int,
    *,
    base_url: str = MOODLE_BASE_URL,
    allowed_hosts: Iterable[str] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> list[dict[str, Any]]:
    """取得課程章節與教材清單（core_course_get_contents）。

    只回傳名稱／類型／檔案數，絕不回傳含 token 的 fileurl，
    也不把 wstoken 拼進任何連結。
    """
    data = await call_moodle_ws(
        "core_course_get_contents",
        token,
        params={"courseid": int(courseid)},
        base_url=base_url,
        allowed_hosts=allowed_hosts,
        session=session,
    )
    sections: list[dict[str, Any]] = []
    for section in data if isinstance(data, list) else []:
        if not isinstance(section, dict):
            continue
        modules: list[dict[str, Any]] = []
        for module in section.get("modules", []) or []:
            if not isinstance(module, dict):
                continue
            contents = module.get("contents") or []
            files = [
                str(c.get("filename") or "").strip()
                for c in contents
                if isinstance(c, dict) and c.get("type") == "file" and c.get("filename")
            ]
            modules.append(
                {
                    "name": str(module.get("name") or "未命名教材").strip(),
                    "modname": str(module.get("modname") or "").strip(),
                    "url": str(module.get("url") or "").strip(),
                    "file_count": len(files),
                    "files": files,
                }
            )
        sections.append(
            {
                "name": str(section.get("name") or "未命名章節").strip(),
                "modules": modules,
            }
        )
    return sections


async def fetch_token_assignments(
    token: str,
    courseids: Iterable[int],
    *,
    base_url: str = MOODLE_BASE_URL,
    allowed_hosts: Iterable[str] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> list[dict[str, Any]]:
    """取得多門課程作業清單（mod_assign_get_assignments），依截止時間排序（無截止排最後）。"""
    ids = [int(cid) for cid in courseids]
    if not ids:
        return []
    params = {f"courseids[{i}]": cid for i, cid in enumerate(ids)}
    data = await call_moodle_ws(
        "mod_assign_get_assignments",
        token,
        params=params,
        base_url=base_url,
        allowed_hosts=allowed_hosts,
        session=session,
    )
    assignments: list[dict[str, Any]] = []
    courses = data.get("courses", []) if isinstance(data, dict) else []
    for course in courses if isinstance(courses, list) else []:
        if not isinstance(course, dict):
            continue
        course_name = str(course.get("fullname") or course.get("shortname") or "").strip()
        for item in course.get("assignments", []) or []:
            if not isinstance(item, dict):
                continue
            def _to_dt(ts: Any) -> datetime | None:
                return (
                    datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(TAIPEI_TZ)
                    if ts
                    else None
                )

            assignments.append(
                {
                    "course_name": course_name,
                    "name": str(item.get("name") or "未命名作業").strip(),
                    "duedate": _to_dt(item.get("duedate")),
                    "cutoffdate": _to_dt(item.get("cutoffdate")),
                }
            )
    assignments.sort(
        key=lambda a: (a["duedate"] is None, a["duedate"] or datetime.max.replace(tzinfo=TAIPEI_TZ))
    )
    return assignments
