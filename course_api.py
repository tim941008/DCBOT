import asyncio
import json
import logging
import os
from pathlib import Path
import re
import ssl
import time
from typing import Any
import unicodedata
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
    semester: str = COURSE_SEMESTER,
    dimension="",
    foreign_language=0,
    only_general=0,
    only_master=0,
    only_undergraduate=0,
):
    target_semester = str(semester or COURSE_SEMESTER).strip() or COURSE_SEMESTER
    return {
        "Semester": target_semester,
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
        from config import get_proxy_url

        proxy = get_proxy_url()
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


EDU_TREE_SCHEMA_VERSION = 2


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
        # 預設快取路徑強制檢查 schema_version，避免舊版殘留快取缺少中文系名與年級導致解析失敗
        if cache_path is None and (
            not isinstance(raw, dict)
            or int(raw.get("schema_version") or 0) < EDU_TREE_SCHEMA_VERSION
        ):
            logger.info("偵測到舊版 EduCode 快取（%s），將自動重新建立。", path)
            return []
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
    payload = {
        "schema_version": EDU_TREE_SCHEMA_VERSION,
        "semester": sem,
        "updated_at": time.time(),
        "entries": entries,
    }
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    if cache_path is None:
        _edu_tree_memory[sem] = list(entries)
    return path


DEPT_ALIASES: dict[str, str] = {
    "電機": "EE",
    "資工": "CS",
    "電子": "ET",
    "機械": "ME",
    "化工": "CH",
    "材料": "MS",
    "營建": "CI",
    "工管": "IM",
    "企管": "BA",
    "資管": "MI",
    "設計": "DT",
    "建築": "AD",
    "應外": "FL",
    "電資": "EC",
}

_DEPT_SUFFIX_RE = re.compile(r"(?:工程學系|工程系|學系|研究所|學程|系|所)+$")
_CN_GRADE_MAP = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5"}
_DIGIT_TO_CN_GRADE = {"1": "一年級", "2": "二年級", "3": "三年級", "4": "四年級", "5": "五年級"}
_PERIOD_SORT_ORDER = {"B0": 0, "BB": 0, "A0": 1, "B2": 1, "MM": 2, "EM": 3, "DD": 4}


def _format_grade_label(grade_code: str, raw_grade_name: str = "") -> str:
    label = str(raw_grade_name or "").strip()
    code = str(grade_code or "").strip()
    if label in _CN_GRADE_MAP:
        return f"{label}年級"
    if label and ("年級" in label or "不分" in label):
        return label
    if code in _DIGIT_TO_CN_GRADE:
        return _DIGIT_TO_CN_GRADE[code]
    return label or ("不分年級" if not code or code == "*" else f"{code}年級")


def _normalize_dept_text(text: str) -> str:
    norm = unicodedata.normalize("NFKC", str(text or "")).strip()
    norm = re.sub(r"\s+", "", norm)
    return _DEPT_SUFFIX_RE.sub("", norm).lower()


_BUILTIN_CORE_DEPTS: list[tuple[str, str, str]] = [
    ("2", "EE", "電機工程系"),
    ("2", "CS", "資訊工程系"),
    ("2", "ET", "電子工程系"),
    ("2", "EC", "電資學士班"),
    ("1", "ME", "機械工程系"),
    ("1", "CH", "化學工程系"),
    ("1", "MS", "材料科學與工程系"),
    ("1", "CT", "營建工程系"),
    ("3", "IM", "工業管理系"),
    ("3", "BA", "企業管理系"),
    ("3", "MI", "資訊管理系"),
    ("4", "DT", "設計系"),
    ("4", "AD", "建築系"),
    ("5", "FL", "應用外語系"),
]


def _fallback_entries_from_catalog() -> list[dict[str, Any]]:
    """當 .cache/edu_tree_{semester}.json 尚未建立時，先以內建台科核心系所表＋本地課程目錄建立保底清單。"""
    entries: list[dict[str, Any]] = []
    seen_depts: set[str] = set()

    for col_no, dept_no, dept_name in _BUILTIN_CORE_DEPTS:
        seen_depts.add(dept_no)
        for grade in ("1", "2", "3", "4"):
            entries.append(
                {
                    "edu_code": f"{col_no}B0{dept_no}{grade}",
                    "label": f"{dept_name} 四技 {_DIGIT_TO_CN_GRADE[grade]}",
                    "college_no": col_no,
                    "college_name": "",
                    "dept_no": dept_no,
                    "dept_name": dept_name,
                    "period_code": "B0",
                    "period_name": "四技",
                    "grade": grade,
                    "grade_name": _DIGIT_TO_CN_GRADE[grade],
                }
            )
        entries.append(
            {
                "edu_code": f"{col_no}MM{dept_no}*",
                "label": f"{dept_name} 研究所",
                "college_no": col_no,
                "college_name": "",
                "dept_no": dept_no,
                "dept_name": dept_name,
                "period_code": "MM",
                "period_name": "研究所",
                "grade": "*",
                "grade_name": "不分年級",
            }
        )

    try:
        from course_search import catalog
        if not catalog.ready:
            catalog.load_from_disk()
        courses = catalog.courses or []
    except Exception:
        courses = []

    rev_aliases = {code: name for name, code in DEPT_ALIASES.items()}
    for course in courses:
        no = str(course.get("CourseNo") or "").strip().upper()
        if len(no) < 3 or no.startswith(("3T", "3N")):
            continue
        prefix = no[:2]
        if not prefix.isalpha() or prefix in seen_depts:
            continue
        seen_depts.add(prefix)
        dept_name = rev_aliases.get(prefix, prefix)
        for grade in ("1", "2", "3", "4"):
            entries.append(
                {
                    "edu_code": f"0B0{prefix}{grade}",
                    "label": f"{dept_name} 四技 {_DIGIT_TO_CN_GRADE[grade]}",
                    "college_no": "0",
                    "college_name": "",
                    "dept_no": prefix,
                    "dept_name": dept_name,
                    "period_code": "B0",
                    "period_name": "四技",
                    "grade": grade,
                    "grade_name": _DIGIT_TO_CN_GRADE[grade],
                }
            )
    return entries


async def build_edu_tree(
    semester: str = COURSE_SEMESTER,
    *,
    cache_path: Path | None = None,
    force_refresh: bool = False,
) -> list[dict[str, Any]]:
    """逐層呼叫 Colleges/ -> departments -> Period -> Grade 建立全校 EduCode 字典樹並快取。"""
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
            dept_no = _first_val(dept, "DeptNo", "deptNo", "Code", "Value", "id").upper()
            dept_name = _first_val(dept, "Department", "DeptName", "deptName", "Name", "Text") or dept_no
            if not dept_no:
                continue

            periods = await fetch_periods(dept_no)
            for period in periods:
                period_code = _first_val(period, "PeriodCode", "periodCode", "Code", "Value", "id").upper()
                period_name = _first_val(period, "Period", "PeriodName", "periodName", "Name", "Text") or period_code
                if not period_code:
                    continue

                prefix = f"{col_no}{period_code}{dept_no}"
                grades = await fetch_grades(prefix)
                is_grad = (
                    any(tok in period_name for tok in ("碩", "博", "研究"))
                    or period_code in {"MM", "DD", "EM"}
                    or period_code.startswith(("M", "D"))
                )

                if grades:
                    for gr in grades:
                        grade_code = _first_val(gr, "GradeCode", "gradeCode", "GradeNo", "Code", "Grade", "grade", "Value", "id")
                        raw_grade_name = _first_val(gr, "Grade", "GradeName", "gradeName", "Name", "Text")
                        grade_label = _format_grade_label(grade_code, raw_grade_name)
                        edu_code = build_edu_code(col_no, period_code, dept_no, grade_code)
                        if edu_code in seen_codes:
                            continue
                        seen_codes.add(edu_code)
                        entries.append(
                            {
                                "edu_code": edu_code,
                                "label": f"{dept_name} {period_name} {grade_label}",
                                "college_no": col_no,
                                "college_name": col_name,
                                "dept_no": dept_no,
                                "dept_name": dept_name,
                                "period_code": period_code,
                                "period_name": period_name,
                                "grade": grade_code or "*",
                                "grade_name": grade_label,
                            }
                        )

                # 研究所或查無年級清單時，自動產生末碼為 `*` 的節點（如 2MMEE*）
                if not grades or is_grad:
                    wildcard_code = build_edu_code(col_no, period_code, dept_no, "")
                    if wildcard_code not in seen_codes:
                        seen_codes.add(wildcard_code)
                        entries.append(
                            {
                                "edu_code": wildcard_code,
                                "label": f"{dept_name} {period_name}",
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


def _entry_period_matches(entry: dict[str, Any], period_hint: str) -> bool:
    pcode = str(entry.get("period_code") or "").upper()
    pname = str(entry.get("period_name") or "")
    if period_hint == "B0":
        return pcode in {"B0", "BB"} or ("四技" in pname) or ("大學部" in pname)
    if period_hint == "B2":
        return pcode in {"A0", "B2"} or ("二技" in pname)
    if period_hint == "MM":
        return pcode == "MM" or ("碩士" in pname) or ("研究所" in pname)
    if period_hint == "DD":
        return pcode == "DD" or ("博士" in pname)
    if period_hint == "EM":
        return pcode == "EM" or ("碩專" in pname) or ("在職" in pname)
    return True


def _entry_sort_key(entry: dict[str, Any]) -> tuple[int, str, str]:
    pcode = str(entry.get("period_code") or "").upper()
    p_rank = _PERIOD_SORT_ORDER.get(pcode, 9)
    grade = str(entry.get("grade") or "")
    g_rank = grade if grade.isdigit() else "9"
    return (p_rank, g_rank, str(entry.get("edu_code") or ""))


def resolve_edu_input(
    raw_text: str,
    semester: str = COURSE_SEMESTER,
    *,
    cache_path: Path | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """自然中文／英文系碼／EduCode 智慧解析器。

    回傳 dict：
    - `status`: `"exact"` | `"ambiguous"` | `"not_found"`
    - `match`: 唯一命中時的 `{edu_code, dept_label, grade, ...}`，否則 `None`
    - `candidates`: 候選清單（最多 `limit` 筆，供前端下拉選單使用）
    """
    raw = unicodedata.normalize("NFKC", str(raw_text or "")).strip()
    if not raw:
        return {"status": "not_found", "match": None, "candidates": []}

    entries = load_edu_tree(semester, cache_path=cache_path)
    if not entries and cache_path is None:
        entries = _fallback_entries_from_catalog()

    upper = raw.upper()

    # 1. 精確比對 EduCode
    for entry in entries:
        if str(entry.get("edu_code") or "").upper() == upper:
            matched = dict(entry)
            matched.setdefault("dept_label", matched.get("label") or matched["edu_code"])
            return {"status": "exact", "match": matched, "candidates": [matched]}

    # 2. 萃取學制與年級
    cleaned = raw
    period_hint = ""
    if any(tok in cleaned for tok in ("碩專", "在職專班")):
        period_hint = "EM"
        cleaned = re.sub(r"碩專班?|在職專班", "", cleaned)
    elif "二技" in cleaned:
        period_hint = "B2"
        cleaned = cleaned.replace("二技", "")
    elif any(tok in cleaned for tok in ("博士班", "博士", "博班", "博")):
        period_hint = "DD"
        cleaned = re.sub(r"博士班|博士|博班|博", "", cleaned)
    elif any(tok in cleaned for tok in ("研究所", "碩士班", "碩士", "碩班", "碩", "研")):
        period_hint = "MM"
        cleaned = re.sub(r"研究所|碩士班|碩士|碩班|碩|研", "", cleaned)
    elif any(tok in cleaned for tok in ("四技", "大學部")):
        period_hint = "B0"
        cleaned = re.sub(r"四技|大學部", "", cleaned)

    want_grade = ""
    # 支援「大三」「三年級」「三」「3」「3年級」
    m_grade = re.search(r"(?:大)?([一二三四五12345])(?:年級)?$", cleaned.strip())
    if m_grade:
        g_tok = m_grade.group(1)
        want_grade = _CN_GRADE_MAP.get(g_tok, g_tok)
        if "大" in m_grade.group(0) and not period_hint:
            period_hint = "B0"
        cleaned = cleaned[: m_grade.start()].strip()
    else:
        m_mid = re.search(r"([一二三四五12345])年級", cleaned)
        if m_mid:
            g_tok = m_mid.group(1)
            want_grade = _CN_GRADE_MAP.get(g_tok, g_tok)
            cleaned = (cleaned[: m_mid.start()] + cleaned[m_mid.end() :]).strip()

    # 3. 系所正規化與別名對照（支援「電機」->「EE」、英文系碼「EE」與中文名稱）
    dept_norm = _normalize_dept_text(cleaned)
    dept_upper = re.sub(r"[^A-Za-z0-9]", "", cleaned).upper()
    target_dept_no = DEPT_ALIASES.get(dept_norm, "")
    if not target_dept_no and len(dept_upper) == 2 and dept_upper.isalpha():
        target_dept_no = dept_upper

    dept_matches: list[dict[str, Any]] = []
    for entry in entries:
        e_dept_no = str(entry.get("dept_no") or "").upper()
        e_dept_norm = _normalize_dept_text(str(entry.get("dept_name") or ""))
        e_label_lower = str(entry.get("label") or "").lower()

        if target_dept_no:
            if e_dept_no == target_dept_no:
                dept_matches.append(dict(entry))
                continue
            # 容錯：若測試資料未填 dept_no，嘗試以別名中文比對 dept_name / label
            if dept_norm and (dept_norm in e_dept_norm or dept_norm in e_label_lower):
                dept_matches.append(dict(entry))
        elif dept_norm:
            if dept_norm in e_dept_norm or dept_norm in e_label_lower:
                dept_matches.append(dict(entry))

    if not dept_matches:
        # 容錯：看起來像合法 EduCode 時回傳 exact（例如本地樹尚未建好）
        if len(upper) >= 4 and upper[0].isalnum() and all(ch.isalnum() or ch == "*" for ch in upper):
            inferred_grade = upper[-1] if upper[-1].isdigit() else ("*" if upper.endswith("*") else "")
            fallback = {"edu_code": upper, "label": upper, "dept_label": upper, "grade": inferred_grade}
            return {"status": "exact", "match": fallback, "candidates": [fallback]}
        return {"status": "not_found", "match": None, "candidates": []}

    # 4. 套用學制與年級過濾
    filtered = list(dept_matches)
    if period_hint:
        period_filtered = [e for e in filtered if _entry_period_matches(e, period_hint)]
        if period_filtered:
            filtered = period_filtered

    if want_grade:
        grade_exact = [e for e in filtered if str(e.get("grade") or "") == want_grade]
        if grade_exact:
            filtered = grade_exact
            # 未指定學制但指定了年級（如「電機三」「EE3」）：優先匹配四技（B0 / BB）
            if not period_hint and len(filtered) > 1:
                b0_only = [e for e in filtered if _entry_period_matches(e, "B0")]
                if b0_only:
                    filtered = b0_only
        elif period_hint in {"MM", "DD", "EM"}:
            # 研究所（如「電機碩一」）若無年級節點，自動回退至末碼 `*` 通配節點（2MMEE*）
            wildcards = [e for e in filtered if str(e.get("grade") or "") == "*" or str(e.get("edu_code") or "").endswith("*")]
            if wildcards:
                filtered = wildcards
        else:
            filtered = []

    filtered.sort(key=_entry_sort_key)
    for item in filtered:
        item.setdefault("dept_label", item.get("label") or item.get("edu_code") or "")

    cap = max(1, min(limit, 25))
    limited = filtered[:cap]
    if len(limited) == 1:
        return {"status": "exact", "match": limited[0], "candidates": limited}
    if len(limited) > 1:
        return {"status": "ambiguous", "match": None, "candidates": limited}
    return {"status": "not_found", "match": None, "candidates": []}


def suggest_edu_code_choices(
    prefix: str,
    *,
    semester: str = COURSE_SEMESTER,
    limit: int = 25,
    cache_path: Path | None = None,
) -> list[tuple[str, str]]:
    """依使用者輸入的中文系名（如「電機」「電機三」）、系碼或 EduCode 回傳 Discord Autocomplete 選項。"""
    cap = max(1, min(limit, 25))
    raw = str(prefix or "").strip()
    if raw:
        resolved = resolve_edu_input(raw, semester=semester, cache_path=cache_path, limit=cap)
        if resolved["candidates"]:
            return [
                (str(e.get("label") or e["edu_code"])[:100], str(e["edu_code"])[:100])
                for e in resolved["candidates"][:cap]
            ]

    entries = load_edu_tree(semester, cache_path=cache_path)
    if not entries and cache_path is None:
        entries = _fallback_entries_from_catalog()
    if not entries:
        return []

    q = raw.lower()
    scored: list[tuple[int, tuple[int, str, str], str, str]] = []
    for entry in entries:
        code = str(entry.get("edu_code") or "")
        label = str(entry.get("label") or code)
        haystack = " ".join(
            str(entry.get(k) or "")
            for k in ("dept_name", "dept_no", "period_name", "grade_name", "college_name", "edu_code", "label")
        ).lower()
        if not q:
            pri = 2
        elif code.lower().startswith(q) or str(entry.get("dept_name") or "").lower().startswith(q):
            pri = 0
        elif q in haystack:
            pri = 1
        else:
            continue
        scored.append((pri, _entry_sort_key(entry), label[:100], code[:100]))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [(label, code) for _, _, label, code in scored[:cap]]


def resolve_edu_code_candidates(
    text: str,
    *,
    semester: str = COURSE_SEMESTER,
    cache_path: Path | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """回傳自然中文或 EduCode 解析出的所有候選系級清單（委派給 resolve_edu_input）。"""
    return resolve_edu_input(text, semester=semester, cache_path=cache_path, limit=limit)["candidates"]


def resolve_edu_code_from_text(
    text: str,
    *,
    semester: str = COURSE_SEMESTER,
    cache_path: Path | None = None,
) -> dict[str, Any] | None:
    """回傳最符合的單一系級條目（相容既有呼叫端）。"""
    resolved = resolve_edu_input(text, semester=semester, cache_path=cache_path, limit=1)
    if resolved["match"] is not None:
        return resolved["match"]
    return resolved["candidates"][0] if resolved["candidates"] else None