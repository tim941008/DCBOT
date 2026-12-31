"""Moodle 5.1 Web Services 整合客戶端（SSO Token）。"""
from __future__ import annotations

import asyncio
import base64
import binascii
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from typing import Any, Iterable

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
MAX_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MB 安全上限（site_info 含全部函式清單，回應很大）
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # 作業附件下載上限 10 MB
MAX_REDIRECTS = 2

_AUTH_ERROR_CODES = {
    "invalidtoken",
    "accessexception",
    "nopermissions",
    "requireloginerror",
    "servicenotavailable",
    "webservicetokenerror",
}


@dataclass(frozen=True)
class MoodleEvent:
    """Moodle 待辦事件模型。"""

    event_id: str
    title: str
    course_name: str
    due_at: datetime
    url: str
    submitted: bool | None = None
    module_name: str = ""


@dataclass(frozen=True)
class MoodleCourse:
    """Moodle 修課清單項目。"""

    course_id: int
    shortname: str
    fullname: str
    idnumber: str = ""
    visible: bool = True
    startdate: int = 0
    enddate: int = 0


async def _safe_request_bytes(
    method: str,
    url: str,
    *,
    data: dict[str, Any] | None = None,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT,
    allowed_hosts: Iterable[str] | None = None,
    secrets_to_redact: Iterable[str] = (),
    session: aiohttp.ClientSession | None = None,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> tuple[int, bytes]:
    """帶 SSRF 防護、不跨網域重導向、且不洩漏憑證的 HTTP 請求函式（bytes 版）。"""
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
                        if total > max_bytes:
                            break
                        chunks.append(chunk)
                    raw = b"".join(chunks)
                    if total > max_bytes:
                        raise MoodleParseError(
                            f"Moodle 回傳內容超過大小上限（{max_bytes // (1024 * 1024)} MB）。"
                        )
                    return resp.status, raw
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
    status, raw = await _safe_request_bytes(
        method,
        url,
        data=data,
        timeout_seconds=timeout_seconds,
        allowed_hosts=allowed_hosts,
        secrets_to_redact=secrets_to_redact,
        session=session,
    )
    return status, raw.decode("utf-8", errors="replace")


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

def _check_moodle_json_error(payload: Any, *, token: str = "") -> None:
    """Moodle Web Services 錯誤通常以 HTTP 200 JSON 回傳 exception/errorcode。"""
    if isinstance(payload, dict) and ("exception" in payload or "errorcode" in payload):
        errorcode = str(payload.get("errorcode") or "").strip().lower()
        raw_msg = str(payload.get("message") or payload.get("exception") or "Moodle API 錯誤")
        safe_msg = redact_secret(raw_msg, (token,))
        if errorcode in _AUTH_ERROR_CODES or "token" in errorcode or "access" in errorcode:
            raise MoodleAuthError(
                f"Moodle Token 無效或權限不足（{errorcode or 'auth_error'}）。請重新 SSO 登入綁定。"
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


async def fetch_token_submission_status(
    token: str,
    assignid: int,
    *,
    base_url: str = MOODLE_BASE_URL,
    allowed_hosts: Iterable[str] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> bool | None:
    """查單份作業繳交狀態（mod_assign_get_submission_status）。

    True=已繳交、False=未繳交（含草稿）、None=查不到。
    """
    try:
        sub_info = await call_moodle_ws(
            "mod_assign_get_submission_status",
            token,
            params={"assignid": int(assignid)},
            base_url=base_url,
            allowed_hosts=allowed_hosts,
            session=session,
        )
    except MoodleError:
        return None
    if not isinstance(sub_info, dict):
        return None
    last_attempt = sub_info.get("lastattempt") or {}
    submission = last_attempt.get("submission") or {}
    status = str(submission.get("status") or "").strip().lower()
    if status == "submitted":
        return True
    if status in {"new", "draft", "reopened", ""}:
        return False
    return None


async def fetch_token_events(
    token: str,
    *,
    now: datetime | None = None,
    days_ahead: int = 30,
    days_past: int = 7,
    limitnum: int = 50,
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
            "limitnum": limitnum,
        },
        base_url=base_url,
        allowed_hosts=allowed_hosts,
        session=session,
    )
    raw_events = data.get("events", []) if isinstance(data, dict) else []
    events: list[MoodleEvent] = []
    pending_status: list[tuple[int, int]] = []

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

        events.append(
            MoodleEvent(
                event_id=event_id,
                title=title,
                course_name=course_name,
                due_at=due_at,
                url=url,
                submitted=None,
                module_name=modname,
            )
        )
        if modname == "assign" and instance_id:
            pending_status.append((len(events) - 1, int(instance_id)))

    # 繳交狀態平行查詢（原本逐份串行 await，作業多時整段卡住）
    if pending_status:
        semaphore = asyncio.Semaphore(8)

        async def _status(assignid: int) -> bool | None:
            async with semaphore:
                return await fetch_token_submission_status(
                    token,
                    assignid,
                    base_url=base_url,
                    allowed_hosts=allowed_hosts,
                    session=session,
                )

        statuses = await asyncio.gather(
            *(_status(assignid) for _idx, assignid in pending_status)
        )
        for (idx, _assignid), submitted in zip(pending_status, statuses):
            ev = events[idx]
            events[idx] = MoodleEvent(
                event_id=ev.event_id,
                title=ev.title,
                course_name=ev.course_name,
                due_at=ev.due_at,
                url=ev.url,
                submitted=submitted,
                module_name=ev.module_name,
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
    include_fileurls: bool = False,
) -> list[dict[str, Any]]:
    """取得課程章節與教材清單（core_course_get_contents）。

    預設只回傳名稱／類型／檔案數，絕不回傳含 token 的 fileurl；
    僅當伺服器端需要自行下載教材檔案時才傳入 include_fileurls=True（且絕不對外輸出）。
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
            mod_record: dict[str, Any] = {
                "name": str(module.get("name") or "未命名教材").strip(),
                "modname": str(module.get("modname") or "").strip(),
                "url": str(module.get("url") or "").strip(),
                "file_count": len(files),
                "files": files,
            }
            if include_fileurls:
                mod_record["file_entries"] = [
                    {
                        "filename": str(c.get("filename") or "").strip(),
                        "filesize": int(c.get("filesize") or 0),
                        "mimetype": str(c.get("mimetype") or "").strip(),
                        "fileurl": str(c.get("fileurl") or "").strip(),
                    }
                    for c in contents
                    if isinstance(c, dict) and c.get("type") == "file" and c.get("filename")
                ]
            modules.append(mod_record)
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
                    "id": int(item.get("id") or 0),
                    "course_id": int(course.get("id") or 0),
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


def _strip_html_blocks(text: Any) -> str:
    """去除 HTML 標籤但保留段落／換行（作業 intro 用）。"""
    raw = re.sub(r"(?i)<br\s*/?>", "\n", str(text or ""))
    raw = re.sub(r"(?i)</(p|div|li|tr|h[1-6])>", "\n", raw)
    cleaned = re.sub(r"<[^>]+>", " ", raw)
    lines = [" ".join(line.split()) for line in cleaned.split("\n")]
    return "\n".join(line for line in lines if line).strip()


async def fetch_token_assignment_detail(
    token: str,
    course_id: int,
    assignment_id: int,
    *,
    base_url: str = MOODLE_BASE_URL,
    allowed_hosts: Iterable[str] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> dict[str, Any] | None:
    """取得單份作業詳情（intro 說明＋附件清單）。

    附件的 fileurl 只供主機端下載使用，絕不可輸出到 Discord 或日誌。
    """
    data = await call_moodle_ws(
        "mod_assign_get_assignments",
        token,
        params={"courseids[0]": int(course_id)},
        base_url=base_url,
        allowed_hosts=allowed_hosts,
        session=session,
    )
    courses = data.get("courses", []) if isinstance(data, dict) else []
    for course in courses if isinstance(courses, list) else []:
        if not isinstance(course, dict):
            continue
        for item in course.get("assignments", []) or []:
            if not isinstance(item, dict) or int(item.get("id") or 0) != int(assignment_id):
                continue

            def _to_dt(ts: Any) -> datetime | None:
                return (
                    datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(TAIPEI_TZ)
                    if ts
                    else None
                )

            attachments = []
            for att in item.get("introattachments", []) or []:
                if not isinstance(att, dict) or not att.get("filename"):
                    continue
                attachments.append(
                    {
                        "filename": str(att.get("filename")).strip(),
                        "filesize": int(att.get("filesize") or 0),
                        "mimetype": str(att.get("mimetype") or "").strip(),
                        # 僅主機端下載用，絕不輸出
                        "fileurl": str(att.get("fileurl") or "").strip(),
                    }
                )
            return {
                "id": int(item.get("id") or 0),
                "course_id": int(course.get("id") or course_id),
                "course_name": str(course.get("fullname") or course.get("shortname") or "").strip(),
                "name": str(item.get("name") or "未命名作業").strip(),
                "intro": _strip_html_blocks(item.get("intro")),
                "duedate": _to_dt(item.get("duedate")),
                "cutoffdate": _to_dt(item.get("cutoffdate")),
                "attachments": attachments,
            }
    return None


async def download_moodle_file(
    token: str,
    fileurl: str,
    *,
    max_bytes: int = MAX_ATTACHMENT_BYTES,
    allowed_hosts: Iterable[str] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> bytes:
    """在主機端下載 Moodle 檔案（token 只在伺服器端附加，絕不外洩）。

    fileurl 先經 SSRF 白名單驗證；token 以 query 附加供 pluginfile 驗證，
    錯誤訊息與日誌一律遮罩 token 與完整網址。
    """
    clean_token = str(token or "").strip()
    if not clean_token:
        raise MoodleAuthError("Moodle Token 不可為空。")
    validated = validate_moodle_url(str(fileurl or "").strip(), allowed_hosts=allowed_hosts)
    separator = "&" if "?" in validated else "?"
    download_url = f"{validated}{separator}token={clean_token}"
    status, raw = await _safe_request_bytes(
        "GET",
        download_url,
        allowed_hosts=allowed_hosts,
        secrets_to_redact=(clean_token, download_url, validated),
        session=session,
        max_bytes=max_bytes,
    )
    if status in {401, 403}:
        raise MoodleAuthError("Moodle 拒絕下載附件（HTTP 401/403），請重新 SSO 登入綁定。")
    if status != 200:
        raise MoodleNetworkError(f"Moodle 附件下載異常（HTTP {status}），請稍後再試。")
    return raw


async def upload_moodle_draft_file(
    token: str,
    filename: str,
    content: bytes,
    *,
    itemid: int = 0,
    base_url: str = MOODLE_BASE_URL,
    allowed_hosts: Iterable[str] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> int:
    """上傳檔案至 Moodle 使用者 draft area（webservice/upload.php），回傳 draft itemid。"""
    clean_token = str(token or "").strip()
    if not clean_token:
        raise MoodleAuthError("Moodle Token 不可為空。")
    safe_name = filename.replace("\\", "/").split("/")[-1].strip() or "submission.txt"
    if len(content) > MAX_ATTACHMENT_BYTES:
        raise MoodleError("上傳檔案超過 10 MB 上限。")

    root = validate_moodle_url(base_url, allowed_hosts=allowed_hosts).rstrip("/")
    upload_url = f"{root}/webservice/upload.php"
    params = {"token": clean_token, "filearea": "draft", "itemid": str(int(itemid))}

    form = aiohttp.FormData()
    form.add_field("file_1", content, filename=safe_name, content_type="application/octet-stream")

    proxy = get_proxy_url()
    timeout = aiohttp.ClientTimeout(total=DEFAULT_HTTP_TIMEOUT * 2)
    own_session = session is None
    sess = session or aiohttp.ClientSession(timeout=timeout)
    try:
        async with sess.post(
            upload_url,
            params=params,
            data=form,
            proxy=proxy,
            allow_redirects=False,
        ) as resp:
            raw_text = await resp.text(errors="replace")
            if resp.status in {401, 403}:
                raise MoodleAuthError("Moodle 拒絕檔案上傳（HTTP 401/403），請重新綁定。")
            if resp.status != 200:
                raise MoodleNetworkError(f"Moodle 檔案上傳異常（HTTP {resp.status}）。")
    except (MoodleError,):
        raise
    except Exception as exc:
        raise MoodleNetworkError(f"Moodle 檔案上傳連線失敗：{type(exc).__name__}") from exc
    finally:
        if own_session:
            await sess.close()

    try:
        payload = json.loads(raw_text)
    except Exception as exc:
        raise MoodleNetworkError("Moodle 上傳回應格式異常。") from exc

    _check_moodle_json_error(payload, token=clean_token)
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        uploaded_itemid = payload[0].get("itemid")
        if uploaded_itemid is not None:
            return int(uploaded_itemid)
    raise MoodleNetworkError("Moodle 上傳未回傳有效的 draft itemid。")


async def submit_token_assignment(
    token: str,
    assignment_id: int,
    *,
    text_html: str | None = None,
    draft_itemid: int | None = None,
    submit_for_grading: bool = False,
    base_url: str = MOODLE_BASE_URL,
    allowed_hosts: Iterable[str] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> dict[str, Any]:
    """儲存並可選正式繳交 Moodle 作業（mod_assign_save_submission / submit_for_grading）。"""
    params: dict[str, Any] = {"assignmentid": int(assignment_id)}
    if text_html is not None:
        params["plugindata[onlinetext_editor][text]"] = str(text_html)
        params["plugindata[onlinetext_editor][format]"] = 1
        params["plugindata[onlinetext_editor][itemid]"] = 0
    if draft_itemid is not None:
        params["plugindata[files_filemanager]"] = int(draft_itemid)

    save_resp = await call_moodle_ws(
        "mod_assign_save_submission",
        token,
        params=params,
        base_url=base_url,
        allowed_hosts=allowed_hosts,
        session=session,
    )
    warnings: list[str] = []
    if isinstance(save_resp, list):
        for w in save_resp:
            if isinstance(w, dict) and w.get("message"):
                warnings.append(str(w["message"]))

    submitted = False
    if submit_for_grading:
        submit_resp = await call_moodle_ws(
            "mod_assign_submit_for_grading",
            token,
            params={
                "assignmentid": int(assignment_id),
                "acceptsubmissionstatement": 1,
            },
            base_url=base_url,
            allowed_hosts=allowed_hosts,
            session=session,
        )
        submitted = True
        if isinstance(submit_resp, list):
            for w in submit_resp:
                if isinstance(w, dict) and w.get("message"):
                    warnings.append(str(w["message"]))

    return {
        "assignment_id": int(assignment_id),
        "saved": True,
        "submitted_for_grading": submitted,
        "warnings": warnings,
    }
