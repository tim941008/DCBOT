import asyncio
import json
import logging
import os
from pathlib import Path
import ssl
import time
from typing import Any
import aiohttp
import urllib3
from config import COURSE_API_URL, COURSE_SEMESTER, ROOT_DIR

# 關閉不必要的安全警告
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)

COURSE_API_BASE_URL = COURSE_API_URL.rsplit("/", 1)[0]

# 全域 Session 管理
_session: aiohttp.ClientSession | None = None
_edu_tree_memory: dict[str, list[dict[str, Any]]] = {}

def build_course_payload(
    course_no="",
    course_name="",
    course_teacher="",
    *,
    dimension="",
    foreign_language=0,
    only_general=0,
    only_master=0,
    only_undergraduate=0,
):
    return {
        "Semester": COURSE_SEMESTER,
        "CourseNo": course_no,
        "CourseName": course_name,
        "CourseTeacher": course_teacher,
        "Dimension": dimension,
        "CourseNotes": "",
        "ForeignLanguage": int(bool(foreign_language)),
        "OnlyGeneral": int(bool(only_general)),
        "OnleyNTUST": 0,
        "OnlyMaster": int(bool(only_master)),
        "OnlyUnderGraduate": int(bool(only_undergraduate)),
        "Language": "zh"
    }

def normalize_course_no(course_no: str) -> str:
    return course_no.strip().upper()

async def get_course_api_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        # 強制關閉 SSL 驗證，對齊測試腳本
        ssl_context = ssl.create_default_context()
        ssl_context.check_hostname = False
        ssl_context.verify_mode = ssl.CERT_NONE
        
        # 定義模擬瀏覽器的 Headers
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json"
        }
        
        connector = aiohttp.TCPConnector(ssl=ssl_context)
        # 本機 VM 直連出站會被攔截，aiohttp 不會自己讀 proxy 環境變數，
        # 必須明確傳 proxy，否則會 SSL WRONG_VERSION_NUMBER、查課永遠回空。
        # proxy 取自環境變數（服務檔設的是無認證的 egress proxy），不寫死在程式裡。
        proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or os.environ.get("http_proxy") or os.environ.get("HTTP_PROXY")
        _session = aiohttp.ClientSession(
            connector=connector,
            headers=headers,
            proxy=proxy,
            timeout=aiohttp.ClientTimeout(total=60, connect=30, sock_read=60)
        )
    return _session

async def close_course_api_session() -> None:
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None

async def fetch_course_data(payload: dict, timeout: float | None = None) -> list[dict]:
    """呼叫查課 API。同一課號拆成多筆（不同時段）的資料會合併成一筆。

    timeout：覆寫單次請求逾時秒數（拉全部課程約需 100 秒，預設 60 秒不夠）。
    """
    from course_search import merge_course_rows

    try:
        session = await get_course_api_session()
        request_kwargs = {}
        if timeout:
            request_kwargs["timeout"] = aiohttp.ClientTimeout(total=timeout, connect=30, sock_read=timeout)
        # 注意：走代理時不能再傳 ssl=False，否則會 Server disconnected。
        # connector 已經用 CERT_NONE 的 context，夠用了。
        async with session.post(COURSE_API_URL, json=payload, **request_kwargs) as response:
            if response.status == 200:
                data = await response.json(content_type=None)
                print(f"DEBUG: API 成功，回傳筆數: {len(data) if isinstance(data, list) else 0}")
                return merge_course_rows(data) if isinstance(data, list) else []
            else:
                text = await response.text()
                print(f"DEBUG: API 失敗，狀態碼: {response.status}, 內容: {text}")
                return []
    except Exception as e:
        print(f"DEBUG: 非同步請求異常: {e}")
        return []


# ---------------------------------------------------------------------------
# NTUST 延伸 RESTful API 封裝
# ---------------------------------------------------------------------------


async def _api_get_json(
    endpoint: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> Any:
    url = f"{COURSE_API_BASE_URL}/{endpoint.lstrip('/')}"
    try:
        session = await get_course_api_session()
        request_kwargs: dict[str, Any] = {}
        if params is not None:
            request_kwargs["params"] = params
        if timeout:
            request_kwargs["timeout"] = aiohttp.ClientTimeout(total=timeout, connect=30, sock_read=timeout)
        async with session.get(url, **request_kwargs) as response:
            if response.status == 200:
                return await response.json(content_type=None)
            text = await response.text()
            logger.warning("GET %s 失敗 (%s): %s", endpoint, response.status, text[:200])
            return None
    except Exception as exc:
        logger.warning("GET %s 異常: %s", endpoint, exc)
        return None


async def _api_post_json(
    endpoint: str,
    payload: dict[str, Any],
    *,
    timeout: float | None = None,
) -> Any:
    url = f"{COURSE_API_BASE_URL}/{endpoint.lstrip('/')}"
    try:
        session = await get_course_api_session()
        request_kwargs: dict[str, Any] = {"json": payload}
        if timeout:
            request_kwargs["timeout"] = aiohttp.ClientTimeout(total=timeout, connect=30, sock_read=timeout)
        async with session.post(url, **request_kwargs) as response:
            if response.status == 200:
                return await response.json(content_type=None)
            text = await response.text()
            logger.warning("POST %s 失敗 (%s): %s", endpoint, response.status, text[:200])
            return None
    except Exception as exc:
        logger.warning("POST %s 異常: %s", endpoint, exc)
        return None


async def fetch_semesters_info() -> list[dict[str, Any]]:
    data = await _api_get_json("semestersinfo")
    return data if isinstance(data, list) else []


async def fetch_colleges() -> list[dict[str, Any]]:
    data = await _api_get_json("Colleges/")
    return data if isinstance(data, list) else []


async def fetch_departments(college_no: str) -> list[dict[str, Any]]:
    data = await _api_get_json("departments", params={"collegeNo": str(college_no).strip()})
    return data if isinstance(data, list) else []


async def fetch_periods(dept_no: str) -> list[dict[str, Any]]:
    data = await _api_get_json("Period", params={"deptNo": str(dept_no).strip()})
    return data if isinstance(data, list) else []


async def fetch_grades(edu_code_prefix: str) -> list[dict[str, Any]]:
    data = await _api_get_json("Grade", params={"eduCode": str(edu_code_prefix).strip()})
    return data if isinstance(data, list) else []


async def fetch_class_schedule(
    semester: str,
    edu_code: str,
    language: str = "zh",
) -> list[dict[str, Any]]:
    """呼叫 POST CourseSchedule 取得官方班級課表（含 RequireOption、OpenClass 與系統提醒列）。"""
    payload = {
        "Semester": str(semester).strip(),
        "Language": str(language).strip() or "zh",
        "EduCode": str(edu_code).strip(),
    }
    data = await _api_post_json("CourseSchedule", payload)
    return data if isinstance(data, list) else []


async def fetch_course_classes(semester: str, course_no: str) -> list[dict[str, Any]]:
    """呼叫 GET courseclasses 取得課程開課班級清單。"""
    data = await _api_get_json(
        "courseclasses",
        params={"semester": str(semester).strip(), "course_no": normalize_course_no(course_no)},
    )
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return [data]
    return []


async def fetch_course_details(
    semester: str,
    course_no: str,
    language: str = "zh",
) -> dict[str, Any] | None:
    """呼叫 GET coursedetials（注意後端原始拼字）取得完整課程大綱與評分方式。"""
    data = await _api_get_json(
        "coursedetials",
        params={
            "semester": str(semester).strip(),
            "course_no": normalize_course_no(course_no),
            "language": str(language).strip() or "zh",
        },
    )
    if isinstance(data, dict):
        return data
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    return None


async def fetch_seat_limit(
    semester: str,
    course_no: str,
    language: str = "zh",
) -> list[dict[str, Any]] | dict[str, Any] | None:
    """呼叫 GET LimitOnTheNumber 取得單科即時名額限制資訊。"""
    return await _api_get_json(
        "LimitOnTheNumber",
        params={
            "semester": str(semester).strip(),
            "courseNo": normalize_course_no(course_no),
            "mylanguage": str(language).strip() or "zh",
        },
    )


async def fetch_merge_courses(
    semester: str,
    course_no: str,
    language: str = "zh",
) -> list[dict[str, Any]]:
    """呼叫 GET MergeCourse 取得合開課程清單。"""
    data = await _api_get_json(
        "MergeCourse",
        params={
            "semester": str(semester).strip(),
            "courseNo": normalize_course_no(course_no),
            "mylanguage": str(language).strip() or "zh",
        },
    )
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return [data]
    return []


# ---------------------------------------------------------------------------
# EduCode 階層樹快取（.cache/edu_tree_{semester}.json）
# ---------------------------------------------------------------------------


def _first_val(item: dict[str, Any], *keys: str) -> str:
    for key in keys:
        val = item.get(key)
        if val is not None:
            text = str(val).strip()
            if text:
                return text
    return ""


def build_edu_code(college_no: str, period_code: str, dept_no: str, grade: str = "") -> str:
    """組合臺科大 EduCode；研究所或未指定年級時末碼補 `*`（如 `2MMCS*`）。"""
    prefix = f"{str(college_no).strip()}{str(period_code).strip()}{str(dept_no).strip()}"
    g = str(grade or "").strip()
    return f"{prefix}{g if g else '*'}"


def edu_tree_cache_path(semester: str = COURSE_SEMESTER) -> Path:
    return ROOT_DIR / ".cache" / f"edu_tree_{str(semester).strip()}.json"


def load_edu_tree(
    semester: str = COURSE_SEMESTER,
    *,
    cache_path: Path | None = None,
) -> list[dict[str, Any]]:
    sem = str(semester).strip()
    if cache_path is None and sem in _edu_tree_memory:
        return list(_edu_tree_memory[sem])

    path = Path(cache_path) if cache_path is not None else edu_tree_cache_path(sem)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        entries = raw.get("entries", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        valid = [dict(e) for e in entries if isinstance(e, dict) and e.get("edu_code")]
        if cache_path is None:
            _edu_tree_memory[sem] = valid
        return list(valid)
    except Exception:
        logger.exception("讀取 EduCode 快取失敗：%s", path)
        return []


def save_edu_tree(
    entries: list[dict[str, Any]],
    semester: str = COURSE_SEMESTER,
    *,
    cache_path: Path | None = None,
) -> Path:
    sem = str(semester).strip()
    path = Path(cache_path) if cache_path is not None else edu_tree_cache_path(sem)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    payload = {"semester": sem, "updated_at": time.time(), "entries": entries}
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    if cache_path is None:
        _edu_tree_memory[sem] = list(entries)
    return path


async def build_edu_tree(
    semester: str = COURSE_SEMESTER,
    *,
    cache_path: Path | None = None,
    force_refresh: bool = False,
) -> list[dict[str, Any]]:
    """逐層呼叫 Colleges -> departments -> Period -> Grade 建立全校 EduCode 對照樹並快取。"""
    if not force_refresh:
        existing = load_edu_tree(semester, cache_path=cache_path)
        if existing:
            return existing

    colleges = await fetch_colleges()
    entries: list[dict[str, Any]] = []
    seen_codes: set[str] = set()

    for col in colleges:
        col_no = _first_val(col, "CollegeNo", "collegeNo", "Code", "Value", "id")
        col_name = _first_val(col, "CollegeName", "collegeName", "Name", "Text") or col_no
        if not col_no:
            continue

        depts = await fetch_departments(col_no)
        for dept in depts:
            dept_no = _first_val(dept, "DeptNo", "deptNo", "Code", "Value", "id")
            dept_name = _first_val(dept, "DeptName", "deptName", "Name", "Text") or dept_no
            if not dept_no:
                continue

            periods = await fetch_periods(dept_no)
            for period in periods:
                period_code = _first_val(period, "PeriodCode", "periodCode", "Period", "Code", "Value", "id")
                period_name = _first_val(period, "PeriodName", "periodName", "Name", "Text") or period_code
                if not period_code:
                    continue

                prefix = f"{col_no}{period_code}{dept_no}"
                grades = await fetch_grades(prefix)
                is_grad = any(tok in period_name for tok in ("碩", "博", "研究")) or period_code.upper().startswith(("M", "D"))

                if grades:
                    for gr in grades:
                        grade_code = _first_val(gr, "Grade", "grade", "GradeNo", "Code", "Value", "id")
                        grade_name = _first_val(gr, "GradeName", "gradeName", "Name", "Text") or (f"{grade_code}年級" if grade_code else "不分年級")
                        edu_code = build_edu_code(col_no, period_code, dept_no, grade_code)
                        if edu_code in seen_codes:
                            continue
                        seen_codes.add(edu_code)
                        entries.append(
                            {
                                "edu_code": edu_code,
                                "label": f"{dept_name} / {period_name} / {grade_name} ({edu_code})",
                                "college_no": col_no,
                                "college_name": col_name,
                                "dept_no": dept_no,
                                "dept_name": dept_name,
                                "period_code": period_code,
                                "period_name": period_name,
                                "grade": grade_code or "*",
                                "grade_name": grade_name,
                            }
                        )

                # 研究所或查無年級清單時，額外提供末碼補 `*` 的通配代碼（如 2MMCS*）
                if not grades or is_grad:
                    wildcard_code = build_edu_code(col_no, period_code, dept_no, "")
                    if wildcard_code not in seen_codes:
                        seen_codes.add(wildcard_code)
                        entries.append(
                            {
                                "edu_code": wildcard_code,
                                "label": f"{dept_name} / {period_name} / 不分年級 ({wildcard_code})",
                                "college_no": col_no,
                                "college_name": col_name,
                                "dept_no": dept_no,
                                "dept_name": dept_name,
                                "period_code": period_code,
                                "period_name": period_name,
                                "grade": "*",
                                "grade_name": "不分年級",
                            }
                        )

    if entries:
        save_edu_tree(entries, semester, cache_path=cache_path)
    return entries


def suggest_edu_code_choices(
    prefix: str,
    *,
    semester: str = COURSE_SEMESTER,
    limit: int = 25,
    cache_path: Path | None = None,
) -> list[tuple[str, str]]:
    """依使用者輸入的系所／學制／年級或 EduCode 前綴回傳 Discord Autocomplete 選項。"""
    entries = load_edu_tree(semester, cache_path=cache_path)
    if not entries:
        return []
    cap = max(1, min(limit, 25))
    q = str(prefix or "").strip().lower()
    scored: list[tuple[int, str, str, str]] = []
    for entry in entries:
        code = str(entry.get("edu_code") or "")
        label = str(entry.get("label") or code)
        haystack = " ".join(
            str(entry.get(k) or "")
            for k in ("dept_name", "period_name", "grade_name", "college_name", "edu_code", "label")
        ).lower()
        if not q:
            pri = 2
        elif code.lower().startswith(q) or str(entry.get("dept_name") or "").lower().startswith(q):
            pri = 0
        elif q in haystack:
            pri = 1
        else:
            continue
        scored.append((pri, code, label[:100], code[:100]))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [(label, code) for _, _, label, code in scored[:cap]]


_CN_GRADE_MAP = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5"}


def resolve_edu_code_candidates(
    text: str,
    *,
    semester: str = COURSE_SEMESTER,
    cache_path: Path | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """從精確 EduCode 或口語系級（如「電機三」、「資工四」、「資工碩」）回傳所有符合的候選系級清單。

    - 若精確命中 edu_code，僅回傳單一項目 `[entry]`。
    - 若口語比對命中多個相似系級（例如多個學制或相近系所），依相關度排序回傳供下拉選單確認。
    """
    raw = str(text or "").strip()
    if not raw:
        return []
    entries = load_edu_tree(semester, cache_path=cache_path)
    upper = raw.upper()

    # 1. 精確比對 edu_code
    for entry in entries:
        if str(entry.get("edu_code") or "").upper() == upper:
            return [dict(entry)]

    # 2. 口語解析（擷取年級字元與系所關鍵字）
    want_grade = ""
    want_grad = False
    cleaned = raw
    for cn, digit in _CN_GRADE_MAP.items():
        if cleaned.endswith(cn) or f"{cn}年級" in cleaned:
            want_grade = digit
            cleaned = cleaned.replace(f"{cn}年級", "").rstrip(cn)
            break
    if not want_grade:
        for digit in ("1", "2", "3", "4", "5"):
            if cleaned.endswith(digit) or f"{digit}年級" in cleaned:
                want_grade = digit
                cleaned = cleaned.replace(f"{digit}年級", "").rstrip(digit)
                break
    for grad_tok in ("碩士班", "碩士", "碩班", "碩", "博士班", "博士", "博班", "博", "研究所"):
        if grad_tok in cleaned:
            want_grad = True
            cleaned = cleaned.replace(grad_tok, "")
            break

    dept_kw = cleaned.replace("大學部", "").replace("四技", "").replace("系", "").strip().lower()
    scored: list[tuple[int, str, dict[str, Any]]] = []
    for entry in entries:
        dept_name = str(entry.get("dept_name") or "").lower()
        label = str(entry.get("label") or "").lower()
        period_name = str(entry.get("period_name") or "")
        grade = str(entry.get("grade") or "")
        code = str(entry.get("edu_code") or "")

        if dept_kw and dept_kw not in dept_name and dept_kw not in label:
            continue
        score = 0
        if dept_kw and dept_kw in dept_name:
            score += 40
        if want_grad:
            if any(t in period_name for t in ("碩", "博", "研究")) or grade == "*":
                score += 30
            else:
                continue
        elif want_grade:
            if grade == want_grade:
                score += 30
            else:
                continue
        scored.append((score, code, dict(entry)))

    if scored:
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [item[2] for item in scored[: max(1, min(limit, 25))]]

    # 若本地樹尚未建立，但使用者輸入本身像合法 EduCode（如 2BBCS1 / 2MMCS*），仍容錯回傳
    if len(upper) >= 4 and upper[0].isalnum() and all(ch.isalnum() or ch == "*" for ch in upper):
        inferred_grade = upper[-1] if upper[-1].isdigit() else ("*" if upper.endswith("*") else "")
        return [
            {
                "edu_code": upper,
                "label": upper,
                "grade": inferred_grade,
            }
        ]
    return []


def resolve_edu_code_from_text(
    text: str,
    *,
    semester: str = COURSE_SEMESTER,
    cache_path: Path | None = None,
) -> dict[str, Any] | None:
    """回傳最符合的單一系級條目（相容既有呼叫端）。"""
    candidates = resolve_edu_code_candidates(text, semester=semester, cache_path=cache_path, limit=1)
    return candidates[0] if candidates else None