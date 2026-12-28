# course_search.py
"""
查課核心演算法：資料正規化、本地課程目錄快取、規則式查詢解析、篩選與相關度排序。

根據 1151 學期實際 API 資料（4442 筆）觀察到的特性：
- 同一課號可能拆成多筆（不同上課時段各一筆），必須依課號合併節次。
- AllStudent = ChooseStudent（本校）+ ThreeStudent（台大／師大），
  外校生另有名額（NTURestrict / NTNURestrict），本校餘額應以 ChooseStudent 對 Restrict2 計算；
  Restrict2 >= 9999 代表不限人數。
- 約一半資料是台大(3T)/師大(3N)課程，應排在本校課程之後。
- API 的 ForeignLanguage 旗標回傳的是華語／外語課（FE/FL），不是英語授課；
  英語授課要看 Contents 是否含「英語授課」或「EMI」。
- 課號第 3 碼 1-4/G 為大學部、5-9 為研究所。
- API 課名只做「連續子字串」比對：空白、縮寫（計概→計算機概論）、錯字都會查不到。
- 不帶條件拉全部課程約需 100 秒，因此用背景定期刷新的本地目錄做模糊搜尋。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

from filter_utils import PERIOD_MAP, parse_time_slots

logger = logging.getLogger(__name__)

UNLIMITED_CAPACITY = 9999
OTHER_SCHOOL_PREFIXES = ("3T", "3N")
_DAY_ORDER = {d: i for i, d in enumerate("MTWRFSU")}
_PERIOD_ORDER = {p: i for i, p in enumerate(["1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "A", "B", "C", "D"])}


# ---------------------------------------------------------------------------
# 資料正規化
# ---------------------------------------------------------------------------

def _safe_int(value, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


_STRIP_RE = re.compile(r"[\s()\[\]{}（）【】「」『』〈〉《》・·\-_/\\,，.。:：;；'\"、~～!！?？]+")


def normalize_text(text) -> str:
    """全半形統一（NFKC）、轉小寫、移除空白與標點，用於比對。"""
    if not text:
        return ""
    return _STRIP_RE.sub("", unicodedata.normalize("NFKC", str(text)).lower())


def split_teachers(teacher_field) -> list[str]:
    raw = unicodedata.normalize("NFKC", str(teacher_field or ""))
    # 多位教師以逗號／頓號分隔；單一姓名內的空白（如「張  晨」）要去掉
    parts = re.split(r"[,、;；/]+", raw)
    names = [re.sub(r"\s+", "", p) for p in parts]
    if len(names) == 1 and re.search(r"[\u4e00-\u9fff]\s+[\u4e00-\u9fff]{2,}\s+[\u4e00-\u9fff]", raw):
        # 外校資料用空白分隔多位教師（如「呂國棟 林豊益 陳某均」）
        names = [n for n in raw.split() if n]
    return [n.lower() for n in names if n]


def course_slot_codes(course: dict) -> list[str]:
    return [f"{d}{p}" for d, p in parse_time_slots(str(course.get("Node") or ""))]


def merge_course_rows(rows: list[dict]) -> list[dict]:
    """同一課號的多筆資料合併成一筆，Node 取所有時段聯集（保持原本順序）。"""
    merged: dict[str, dict] = {}
    order: list[str] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        key = str(row.get("CourseNo") or "").strip().upper()
        if not key:
            continue
        if key not in merged:
            merged[key] = dict(row)
            order.append(key)
            continue
        base = merged[key]
        codes = course_slot_codes(base)
        for code in course_slot_codes(row):
            if code not in codes:
                codes.append(code)
        base["Node"] = ",".join(codes) if codes else base.get("Node")
    return [merged[k] for k in order]


@dataclass(frozen=True)
class SeatInfo:
    enrolled: int
    capacity: int
    remaining: int
    unlimited: bool


def seat_info(course: dict) -> SeatInfo:
    """本校選課餘額：ChooseStudent（本校已選）對 Restrict2（人數上限）。"""
    if course.get("ChooseStudent") is not None:
        enrolled = _safe_int(course.get("ChooseStudent"))
    else:
        enrolled = _safe_int(course.get("AllStudent"))
    capacity = _safe_int(course.get("Restrict2"))
    unlimited = capacity >= UNLIMITED_CAPACITY
    remaining = UNLIMITED_CAPACITY if unlimited else max(0, capacity - enrolled)
    return SeatInfo(enrolled, capacity, remaining, unlimited)


def is_other_school(course: dict) -> bool:
    return str(course.get("CourseNo") or "").upper().startswith(OTHER_SCHOOL_PREFIXES)


def course_level(course: dict) -> str:
    """回傳 'undergraduate' / 'graduate' / ''（無法判斷）。"""
    no = str(course.get("CourseNo") or "").upper()
    if len(no) < 3:
        return ""
    ch = no[2]
    if ch in "1234G":
        return "undergraduate"
    if ch in "56789":
        return "graduate"
    return ""


def is_general_course(course: dict) -> bool:
    return bool(str(course.get("Dimension") or "").strip())


def is_english_taught(course: dict) -> bool:
    contents = str(course.get("Contents") or "")
    return "英語授課" in contents or "EMI" in contents.upper()


# ---------------------------------------------------------------------------
# 學號後兩碼分流規則解析（支援除N餘R、除N整除、單號/單數、雙號/雙數與全形數字）
# ---------------------------------------------------------------------------

_STUDENT_ID_MOD_RE = re.compile(r"除(?:以)?\s*(\d+)\s*餘\s*(\d+)")
_STUDENT_ID_DIVISIBLE_RE = re.compile(r"除(?:以)?\s*(\d+)\s*整除")
_STUDENT_ID_ODD_RE = re.compile(r"(?:單號|單數)")
_STUDENT_ID_EVEN_RE = re.compile(r"(?:雙號|雙數)")


def normalize_student_id_suffix(suffix: str | int | None) -> str:
    """將輸入的學號或後兩碼正規化為 2 位數字字串（支援全形數字與完整學號，如 B11215008 -> '08'）。"""
    if suffix is None:
        return ""
    raw = unicodedata.normalize("NFKC", str(suffix)).strip()
    digits = re.sub(r"\D+", "", raw)
    if not digits:
        return ""
    if len(digits) == 1:
        return f"0{digits}"
    return digits[-2:]


def _course_or_text_to_str(source: str | dict | None) -> str:
    if isinstance(source, dict):
        return f"{source.get('Contents') or ''} {source.get('OpenClass') or ''}".strip()
    return str(source or "")


def extract_student_id_rule(text: str | dict | None) -> dict | None:
    """從課程 Contents/OpenClass 文字解析學號後兩碼分流規則。

    支援：
    - 除N餘R / 除以N餘R（含全形數字）
    - 除N整除 / 除以N整除（等同 % N == 0）
    - 單號 / 單數（% 2 == 1）與 雙號 / 雙數（% 2 == 0）
    若無任何分流限制回傳 None。
    """
    raw = unicodedata.normalize("NFKC", _course_or_text_to_str(text)).strip()
    if not raw:
        return None

    rules: list[dict] = []
    seen: set[tuple[int, int]] = set()

    def _add(divisor: int, remainder: int, label: str) -> None:
        if divisor < 2 or remainder < 0 or remainder >= divisor:
            return
        key = (divisor, remainder)
        if key not in seen:
            seen.add(key)
            rules.append({"divisor": divisor, "remainder": remainder, "label": label})

    for match in _STUDENT_ID_MOD_RE.finditer(raw):
        div = int(match.group(1))
        rem = int(match.group(2))
        _add(div, rem, f"學號除{div}餘{rem}")

    for match in _STUDENT_ID_DIVISIBLE_RE.finditer(raw):
        div = int(match.group(1))
        _add(div, 0, f"學號除{div}整除")

    if _STUDENT_ID_ODD_RE.search(raw):
        _add(2, 1, "學號單號")

    if _STUDENT_ID_EVEN_RE.search(raw):
        _add(2, 0, "學號雙號")

    if not rules:
        return None

    return {
        "rules": rules,
        "divisor": rules[0]["divisor"],
        "remainder": rules[0]["remainder"],
        "label": " / ".join(r["label"] for r in rules),
    }


def matches_student_id(text: str | dict | None, suffix: str | int | None) -> bool:
    """檢查學號後兩碼是否符合課程分流規則；若課程無任何學號限制，預設回傳 True。"""
    rule = extract_student_id_rule(text)
    if rule is None:
        return True
    norm_suffix = normalize_student_id_suffix(suffix)
    if not norm_suffix:
        return True
    num = int(norm_suffix)
    return any(num % r["divisor"] == r["remainder"] for r in rule["rules"])


def pe_category(course: dict) -> str:
    """依課號區分體育類別：PE111 為大一體育，PE112/PE113 為興趣選項。"""
    no = str(course.get("CourseNo") or "").upper()
    if no.startswith("PE111"):
        return "大一體育"
    if no.startswith(("PE112", "PE113")):
        return "興趣選項"
    return ""


# ---------------------------------------------------------------------------
# 查詢條件
# ---------------------------------------------------------------------------

@dataclass
class CourseQuery:
    keyword: str = ""
    course_no: str = ""
    teacher: str = ""
    code_prefixes: tuple[str, ...] = ()
    day: str = ""
    periods: set[str] = field(default_factory=set)
    only_general: bool = False
    dimension: str = ""
    english_taught: bool = False
    only_undergraduate: bool = False
    only_master: bool = False
    only_available: bool = False
    exclude_slots: set[str] = field(default_factory=set)
    exclude_external: bool = False
    user_grade: str = ""
    semester: str = ""

    @property
    def has_text(self) -> bool:
        return bool(self.keyword or self.course_no or self.teacher)


# 常見縮寫 / 英文簡稱 → 課名關鍵字（值以實際課名為準）
ALIASES: dict[str, list[str]] = {
    "計概": ["計算機概論"],
    "普物": ["物理"],
    "普化": ["化學"],
    "工數": ["工程數學"],
    "微積": ["微積分"],
    "資結": ["資料結構"],
    "演算": ["演算法"],
    "計組": ["計算機組織"],
    "機統": ["機率與統計"],
    "機率": ["機率與統計"],
    "離散": ["離散數學"],
    "線代": ["線性代數"],
    "數邏": ["數位邏輯"],
    "計程": ["計算機程式"],
    "程設": ["程式設計"],
    "計網": ["網路"],
    "資料庫": ["資料庫系統", "資料庫"],
    "電子": ["電子學"],
    "電路": ["電路學"],
    "熱力": ["熱力學"],
    "流力": ["流體力學"],
    "材力": ["材料力學"],
    "靜力": ["靜力學"],
    "動力": ["動力學"],
    "電磁": ["電磁學"],
    "會計": ["會計學"],
    "經濟": ["經濟學"],
    "國文": ["文學閱讀", "經典閱讀", "中文說寫"],
    "os": ["作業系統"],
    "ai": ["人工智慧"],
    "ml": ["機器學習"],
    "dl": ["深度學習"],
    "ds": ["資料結構"],
    "db": ["資料庫"],
    "pe": ["體育"],
}


# ---------------------------------------------------------------------------
# 規則式查詢解析（LLM 失敗時的備援，也用於簡單查詢的快速路徑，省下模型延遲與額度）
# ---------------------------------------------------------------------------

COURSE_NO_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z0-9]{6}\d{3})(?![A-Za-z0-9])")
_DAY_WORDS = {"一": "M", "二": "T", "三": "W", "四": "R", "五": "F", "六": "S", "日": "U", "天": "U"}
_DAY_RE = re.compile(r"(?:週|周|星期|禮拜|礼拜)([一二三四五六日天])")
_PERIOD_RANGE_RE = re.compile(r"(?:第)?([0-9]{1,2}|[A-Da-d])\s*[-~到至]\s*([0-9]{1,2}|[A-Da-d])\s*節")
_PERIOD_LIST_RE = re.compile(r"(?:第)?([0-9A-Da-d、,]{1,12})節")
_DIMENSION_RE = re.compile(r"(?:向度\s*([A-Fa-f])|([A-Fa-f])\s*向度)")
_TEACHER_RE = re.compile(r"([\u4e00-\u9fff]{2,4})\s*(?:老師|教授|講師)")

# 臺科大通識六大向度對照（根據 1151 學期實際 206 門通識課 Dimension 欄位 A–F）
GENERAL_DIMENSION_LABELS: dict[str, str] = {
    "A": "哲學、邏輯與倫理",
    "B": "科技、經濟與全球化",
    "C": "文學與藝術",
    "D": "歷史與文化",
    "E": "社會、法律與管理",
    "F": "自然與生命科學",
}

# 明確帶「通識／領域」或專屬複詞的通識領域規則（不需另寫「通識」也會啟用 only_general）
GENERAL_DOMAIN_RULES: list[tuple[str, re.Pattern]] = [
    ("C,D", re.compile(r"人文(?:與藝術|藝術|歷史|領域|通識)")),
    ("A", re.compile(r"(?:哲學|邏輯|倫理|道德)(?:領域|通識)|邏輯與倫理|哲學與邏輯")),
    ("B", re.compile(r"(?:科技與社會|科技領域|科技通識|經濟與管理|產業經濟)")),
    ("C", re.compile(r"(?:藝術|美學|文學)(?:領域|通識)|文學與藝術|藝術與美學")),
    ("D", re.compile(r"(?:歷史|文化|文史)(?:領域|通識)|歷史與文化")),
    ("E", re.compile(r"(?:社會科學|社會領域|社會通識|法律通識|公民通識|公民與法律)")),
    ("F", re.compile(r"(?:自然科學|生命科學|自然領域|自然通識|環境生態|自然與生命)")),
]

# 當查詢已包含「通識」時，支援簡稱（如「通識 自然」「週四人文的通識」「社會類通識」）
_GENERAL_SHORT_DOMAIN_RULES: list[tuple[str, re.Pattern]] = [
    ("C,D", re.compile(r"人文(?:類)?")),
    ("A", re.compile(r"(?:哲學|邏輯|倫理)(?:類)?")),
    ("B", re.compile(r"(?:科技|經濟|全球化)(?:類)?")),
    ("C", re.compile(r"(?:藝術|美學|文學)(?:類)?")),
    ("D", re.compile(r"(?:歷史|文化|文史)(?:類)?")),
    ("E", re.compile(r"(?:社會|法律|公民)(?:類)?")),
    ("F", re.compile(r"(?:自然|生態|環境)(?:類)?")),
]

# 類別詞 → (課號前綴, 額外保留的課名關鍵字)（依序比對，長詞優先於短詞）
CATEGORY_PREFIX_RULES: list[tuple[tuple[str, ...], str, re.Pattern]] = [
    (("PE111",), "", re.compile(r"大一體育")),
    (("PE112", "PE113"), "", re.compile(r"興趣選項體育|興趣體育|興趣選項")),
    (("CC",), "英文", re.compile(r"大一英文")),
    (("PE",), "", re.compile(r"體育課|體育|(?<![A-Za-z0-9])PE(?![A-Za-z0-9])", re.IGNORECASE)),
    (("FE", "FL"), "", re.compile(r"外語課|外語")),
]

_FLAG_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("english_taught", re.compile(r"英語授課|英文授課|全英|英文教學|英語教學|emi", re.IGNORECASE)),
    ("exclude_conflicts", re.compile(r"不衝堂|不撞堂|不會衝|沒衝堂|空堂|避開我的課|不跟我的課衝")),
    ("only_available", re.compile(r"有空位|有名額|還有位|還有名額|未額滿|沒額滿|沒滿|有缺|還能選")),
    ("only_general", re.compile(r"通識")),
    ("only_undergraduate", re.compile(r"大學部")),
    ("only_master", re.compile(r"研究所|碩士班|碩博|碩班|博班")),
]
_PERIOD_WORDS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"早八"), "early"),
    (re.compile(r"早上|上午|早晨"), "morning"),
    (re.compile(r"下午"), "afternoon"),
    (re.compile(r"晚上|夜間|晚間"), "evening"),
]
_FILLER_RE = re.compile(
    r"請問|請幫我|幫我|我想要|我想|想要|想找|我要|有沒有|有哪些|哪些|推薦|查詢|搜尋|查一下|找一下|查|找|"
    r"開的|的課程|的課|課程|一下|可以選|能選|嗎|呢|吧|的|課"
)


def _expand_periods(start: str, end: str) -> set[str]:
    order = list(_PERIOD_ORDER)
    s, e = start.upper(), end.upper()
    if s in _PERIOD_ORDER and e in _PERIOD_ORDER:
        i, j = sorted((_PERIOD_ORDER[s], _PERIOD_ORDER[e]))
        return set(order[i:j + 1])
    return set()


def _split_period_list(text: str) -> set[str]:
    text = text.replace("、", ",").upper()
    out: set[str] = set()
    for chunk in text.split(","):
        i = 0
        while i < len(chunk):
            if chunk.startswith("10", i):
                out.add("10"); i += 2
            elif chunk[i] in "123456789ABCD":
                out.add(chunk[i]); i += 1
            else:
                i += 1
    return out


def parse_query_rules(text: str) -> dict:
    """以規則解析查詢；回傳與 parse_course_query 相容的 dict，另含 recognized（是否辨識到篩選詞）。"""
    raw = unicodedata.normalize("NFKC", str(text or "")).strip()
    rest = raw
    result: dict = {
        "course_no": "", "course_name": "", "course_teacher": "", "code_prefixes": [],
        "day": "", "period_type": "none", "periods": [], "only_general": False,
        "english_taught": False, "dimension": "", "only_undergraduate": False,
        "only_master": False, "exclude_conflicts": False, "only_available": False,
        "recognized": False,
    }

    m = COURSE_NO_RE.search(rest)
    if m and re.search(r"[A-Za-z]", m.group(1)):
        result["course_no"] = m.group(1).upper()
        rest = rest.replace(m.group(0), " ")

    prefixes: list[str] = []
    extra_keywords: list[str] = []
    for rule_prefixes, extra_kw, pattern in CATEGORY_PREFIX_RULES:
        if pattern.search(rest):
            for p in rule_prefixes:
                if p not in prefixes:
                    prefixes.append(p)
            if extra_kw and extra_kw not in extra_keywords:
                extra_keywords.append(extra_kw)
            result["recognized"] = True
            rest = pattern.sub(" ", rest)
    result["code_prefixes"] = prefixes

    for key, pattern in _FLAG_PATTERNS:
        if pattern.search(rest):
            result[key] = True
            result["recognized"] = True
            rest = pattern.sub(" ", rest)

    m = _DIMENSION_RE.search(rest)
    if m:
        result["dimension"] = (m.group(1) or m.group(2)).upper()
        result["only_general"] = True
        result["recognized"] = True
        rest = _DIMENSION_RE.sub(" ", rest)

    if not result["dimension"]:
        for dim_code, pattern in GENERAL_DOMAIN_RULES:
            if pattern.search(rest):
                result["dimension"] = dim_code
                result["only_general"] = True
                result["recognized"] = True
                rest = pattern.sub(" ", rest)
                break

    if result["only_general"] and not result["dimension"]:
        for dim_code, pattern in _GENERAL_SHORT_DOMAIN_RULES:
            if pattern.search(rest):
                result["dimension"] = dim_code
                result["recognized"] = True
                rest = pattern.sub(" ", rest)
                break

    m = _DAY_RE.search(rest)
    if m:
        result["day"] = _DAY_WORDS[m.group(1)]
        result["recognized"] = True
        rest = _DAY_RE.sub(" ", rest)

    m = _PERIOD_RANGE_RE.search(rest)
    if m:
        result["periods"] = sorted(_expand_periods(m.group(1), m.group(2)), key=_PERIOD_ORDER.get)
        result["recognized"] = True
        rest = _PERIOD_RANGE_RE.sub(" ", rest)
    else:
        m = _PERIOD_LIST_RE.search(rest)
        if m:
            periods = _split_period_list(m.group(1))
            if periods:
                result["periods"] = sorted(periods, key=_PERIOD_ORDER.get)
                result["recognized"] = True
                rest = _PERIOD_LIST_RE.sub(" ", rest)

    for pattern, kind in _PERIOD_WORDS:
        if pattern.search(rest):
            if kind == "early":
                result["periods"] = result["periods"] or ["1", "2"]
            elif result["period_type"] == "none":
                result["period_type"] = kind
            result["recognized"] = True
            rest = pattern.sub(" ", rest)

    m = _TEACHER_RE.search(rest)
    if m:
        result["course_teacher"] = m.group(1)
        result["recognized"] = True
        rest = _TEACHER_RE.sub(" ", rest)

    rest = _FILLER_RE.sub(" ", rest)
    cleaned_name = re.sub(r"\s+", " ", rest).strip()
    if extra_keywords:
        combined = [cleaned_name] if cleaned_name else []
        combined.extend(kw for kw in extra_keywords if kw not in cleaned_name)
        result["course_name"] = " ".join(combined).strip()
    else:
        result["course_name"] = cleaned_name
    return result


def query_from_parsed(
    parsed: dict,
    *,
    only_available: bool = False,
    exclude_slots: set[str] | None = None,
    exclude_external: bool = False,
    user_grade: str = "",
    semester: str = "",
) -> CourseQuery:
    explicit = [str(p).strip().upper() for p in parsed.get("periods") or [] if str(p).strip()]
    periods = set(explicit) if explicit else set(PERIOD_MAP.get(parsed.get("period_type") or "none", set()))
    prefixes = tuple(
        dict.fromkeys(
            str(p).strip().upper()
            for p in (parsed.get("code_prefixes") or [])
            if str(p).strip()
        )
    )
    return CourseQuery(
        keyword=str(parsed.get("course_name") or "").strip(),
        course_no=str(parsed.get("course_no") or "").strip().upper(),
        teacher=str(parsed.get("course_teacher") or "").strip(),
        code_prefixes=prefixes,
        day=str(parsed.get("day") or "").strip().upper(),
        periods=periods,
        only_general=bool(parsed.get("only_general")),
        dimension=str(parsed.get("dimension") or "").strip().upper(),
        english_taught=bool(parsed.get("english_taught")),
        only_undergraduate=bool(parsed.get("only_undergraduate")),
        only_master=bool(parsed.get("only_master")),
        only_available=only_available or bool(parsed.get("only_available")),
        exclude_slots=set(exclude_slots or set()),
        exclude_external=bool(exclude_external),
        user_grade=str(user_grade or "").strip(),
        semester=str(semester or "").strip(),
    )


# ---------------------------------------------------------------------------
# 篩選
# ---------------------------------------------------------------------------

def time_fit(course: dict, day: str, periods: set[str]) -> int:
    """0 = 不符合；1 = 部分節次符合；2 = 所有節次都落在指定時間內。無時間條件時回傳 2。"""
    if not day and not periods:
        return 2
    slots = parse_time_slots(str(course.get("Node") or ""))
    if not slots:
        return 0
    hits = [(not day or d == day) and (not periods or p in periods) for d, p in slots]
    if all(hits):
        return 2
    return 1 if any(hits) else 0


def passes_filters(course: dict, q: CourseQuery) -> bool:
    no = str(course.get("CourseNo") or "").upper()
    if q.exclude_external and is_other_school(course):
        return False
    if q.course_no and no != q.course_no:
        return False
    if q.code_prefixes and not any(no.startswith(p) for p in q.code_prefixes):
        return False
    if q.only_general and not is_general_course(course):
        return False
    if q.dimension:
        allowed_dims = {d.strip().upper() for d in q.dimension.split(",") if d.strip()}
        if str(course.get("Dimension") or "").strip().upper() not in allowed_dims:
            return False
    if q.english_taught and not is_english_taught(course):
        return False
    level = course_level(course)
    if q.only_undergraduate and not q.only_master and level != "undergraduate":
        return False
    if q.only_master and not q.only_undergraduate and level != "graduate":
        return False
    if q.only_available and seat_info(course).remaining <= 0:
        return False
    if q.exclude_slots and set(course_slot_codes(course)) & q.exclude_slots:
        return False
    if time_fit(course, q.day, q.periods) == 0:
        return False
    return True


# ---------------------------------------------------------------------------
# 相關度
# ---------------------------------------------------------------------------

def _subsequence_span(term: str, text: str) -> tuple[int, int] | None:
    """term 的字元依序出現在 text 中時，回傳 (起點, 跨度)；取最緊湊的一組。"""
    best: tuple[int, int] | None = None
    for start in [i for i, ch in enumerate(text) if ch == term[0]]:
        pos = start
        ok = True
        for ch in term[1:]:
            pos = text.find(ch, pos + 1)
            if pos == -1:
                ok = False
                break
        if ok:
            span = pos - start + 1
            if best is None or span < best[1]:
                best = (start, span)
    return best


def _window_ratio(term: str, text: str) -> float:
    """term 與 text 中任一等長片段的最高相似度（容忍錯字）。"""
    n = len(term)
    if n == 0 or not text:
        return 0.0
    if len(text) <= n:
        return SequenceMatcher(None, term, text).ratio()
    best = 0.0
    for i in range(len(text) - n + 1):
        r = SequenceMatcher(None, term, text[i:i + n]).ratio()
        if r > best:
            best = r
    return best


def _name_score(t: str, name: str) -> float:
    if not t or not name:
        return 0.0
    if name == t:
        return 900
    if name.startswith(t):
        return 760 - min(60, (len(name) - len(t)) * 3)
    if t in name:
        return 660 - min(60, (len(name) - len(t)) * 3)
    best = 0.0
    for alias in ALIASES.get(t, []):
        a = normalize_text(alias)
        if name.startswith(a):
            best = max(best, 740 - min(40, (len(name) - len(a)) * 2))
        elif a in name:
            best = max(best, 640 - min(40, (len(name) - len(a)) * 2))
    if best:
        return best
    if len(t) >= 2:
        sub = _subsequence_span(t, name)
        if sub:
            start, span = sub
            return 300 + (100 if start == 0 else 0) + 50 * len(t) / span
    if len(t) >= 3:
        ratio = _window_ratio(t, name)
        if ratio >= 0.66:
            return 250 * ratio
    return 0.0


def term_score(term: str, course: dict) -> float:
    t = normalize_text(term)
    if not t:
        return 0.0
    no = str(course.get("CourseNo") or "").lower()
    if t == no:
        return 1000
    score = 0.0
    if len(t) >= 4 and no.startswith(t):
        score = 700
    score = max(score, _name_score(t, normalize_text(course.get("CourseName"))))
    if len(t) >= 2:
        teachers = split_teachers(course.get("CourseTeacher"))
        if t in teachers:
            score = max(score, 820)
        elif any(t in name for name in teachers):
            score = max(score, 600)
    return score


def relevance(course: dict, q: CourseQuery) -> float:
    """所有詞都要命中（AND）；回傳平均分數，0 表示不相關。"""
    parts: list[float] = []
    if q.keyword:
        whole = term_score(q.keyword, course)
        terms = [w for w in re.split(r"\s+", q.keyword.strip()) if w]
        if len(terms) > 1:
            per_term = [term_score(w, course) for w in terms]
            split_score = 0.0 if min(per_term) <= 0 else sum(per_term) / len(per_term)
            whole = max(whole, split_score)
        if whole <= 0:
            return 0.0
        parts.append(whole)
    if q.teacher:
        teachers = split_teachers(course.get("CourseTeacher"))
        t = normalize_text(q.teacher)
        if t in teachers:
            parts.append(820)
        elif any(t in name or name in t for name in teachers if name):
            parts.append(600)
        else:
            return 0.0
    if q.course_no:
        parts.append(1000 if str(course.get("CourseNo") or "").upper() == q.course_no else 0)
        if not parts[-1]:
            return 0.0
    return sum(parts) / len(parts) if parts else 0.0


def rank_score(course: dict, q: CourseQuery, rel: float) -> float:
    score = rel
    if not is_other_school(course):
        score += 40
    seats = seat_info(course)
    if seats.remaining > 0:
        score += 15
    if time_fit(course, q.day, q.periods) == 2 and (q.day or q.periods):
        score += 30
    if not str(course.get("Node") or "").strip():
        score -= 20
    # 依使用者年級調整大一體育（PE111）與興趣體育（PE112/PE113）排序權重
    grade = str(q.user_grade or "").strip()
    if grade:
        no = str(course.get("CourseNo") or "").upper()
        if grade == "1":
            if no.startswith("PE111"):
                score += 35
            elif no.startswith(("PE112", "PE113")):
                score -= 15
        elif grade in {"2", "3", "4"}:
            if no.startswith(("PE112", "PE113")):
                score += 35
            elif no.startswith("PE111"):
                score -= 15
    return score


def search_courses(courses: list[dict], q: CourseQuery, *, min_relevance: float = 1.0) -> list[dict]:
    """篩選 + 相關度排序。courses 會先依課號合併。"""
    scored: list[tuple[float, int, str, dict]] = []
    for course in merge_course_rows(courses):
        if not passes_filters(course, q):
            continue
        rel = relevance(course, q) if q.has_text else 1.0
        if rel < min_relevance:
            continue
        remaining = min(seat_info(course).remaining, 500)
        scored.append((rank_score(course, q, rel), remaining, str(course.get("CourseNo") or ""), course))
    scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
    return [item[3] for item in scored]


# ---------------------------------------------------------------------------
# 本地課程目錄（全學期資料快取）
# ---------------------------------------------------------------------------

class CourseCatalog:
    def __init__(self, cache_path: Path | None = None):
        self.cache_path = cache_path
        self.courses: list[dict] = []
        self.updated_at: float = 0.0
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None

    @property
    def ready(self) -> bool:
        return bool(self.courses)

    @property
    def age_seconds(self) -> float:
        return time.time() - self.updated_at if self.updated_at else float("inf")

    def load_from_disk(self) -> bool:
        if not self.cache_path or not self.cache_path.exists():
            return False
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            courses = data.get("courses") or []
            if courses:
                self.courses = merge_course_rows(courses)
                self.updated_at = float(data.get("updated_at") or self.cache_path.stat().st_mtime)
                logger.info("已從磁碟載入課程目錄：%d 門課（%.0f 分鐘前）", len(self.courses), self.age_seconds / 60)
                return True
        except Exception:
            logger.exception("讀取課程目錄快取失敗")
        return False

    def _save_to_disk(self) -> None:
        if not self.cache_path:
            return
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"updated_at": self.updated_at, "courses": self.courses}, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.cache_path)
        except Exception:
            logger.exception("寫入課程目錄快取失敗")

    async def refresh(self) -> bool:
        from course_api import build_course_payload, fetch_course_data

        async with self._lock:
            started = time.perf_counter()
            rows = await fetch_course_data(build_course_payload(), timeout=300)
            if not rows:
                logger.warning("課程目錄刷新失敗（API 無資料），沿用舊資料")
                return False
            self.courses = merge_course_rows(rows)
            self.updated_at = time.time()
            self._save_to_disk()
            logger.info("課程目錄已刷新：%d 門課，耗時 %.0f 秒", len(self.courses), time.perf_counter() - started)
            return True

    def update_rows(self, rows: list[dict]) -> None:
        """用即時查到的資料覆蓋目錄中的同課號資料（讓名額保持較新）。"""
        if not self.courses or not rows:
            return
        fresh = {str(r.get("CourseNo") or "").upper(): r for r in merge_course_rows(rows)}
        self.courses = [fresh.pop(str(c.get("CourseNo") or "").upper(), c) for c in self.courses] + list(fresh.values())

    def get_course(self, course_no: str) -> dict | None:
        """依課號從本地快取目錄快速查詢單一課程。"""
        target = str(course_no or "").strip().upper()
        if not target:
            return None
        if not self.ready:
            self.load_from_disk()
        for course in self.courses:
            if str(course.get("CourseNo") or "").strip().upper() == target:
                return course
        return None

    def suggest_autocomplete(
        self,
        prefix: str,
        *,
        mode: str = "query",
        limit: int = 25,
    ) -> list[tuple[str, str]]:
        """利用 .cache/ 本地課程目錄提供 Discord Slash Command Autocomplete 候選項目。

        mode="query": 回傳課名、教師或課號建議 (label, query_value)，供 /查課 使用。
        mode="course": 回傳單一課程建議 (label, course_no)，供 /大綱、/加追蹤、/個人課表 使用。
        """
        if not self.ready:
            self.load_from_disk()
        if not self.courses:
            return []

        cap = max(1, min(limit, 25))
        raw = str(prefix or "").strip()
        norm = normalize_text(raw)
        raw_upper = raw.upper()

        if mode == "course":
            scored: list[tuple[int, str, str, str]] = []
            for course in self.courses:
                no = str(course.get("CourseNo") or "").strip().upper()
                name = str(course.get("CourseName") or "").strip()
                teacher = str(course.get("CourseTeacher") or "").strip()
                if not no:
                    continue
                other_penalty = 1 if is_other_school(course) else 0
                if not norm:
                    priority = 5 + other_penalty
                elif no.startswith(raw_upper):
                    priority = 0 + other_penalty
                elif normalize_text(name).startswith(norm):
                    priority = 1 + other_penalty
                elif norm in normalize_text(name):
                    priority = 2 + other_penalty
                elif any(norm in t for t in split_teachers(teacher)):
                    priority = 3 + other_penalty
                elif raw_upper in no:
                    priority = 4 + other_penalty
                else:
                    continue
                teacher_suffix = f" ({teacher})" if teacher else ""
                label = f"{no} {name}{teacher_suffix}"[:100]
                scored.append((priority, no, label, no[:100]))
            scored.sort(key=lambda x: (x[0], x[1]))
            return [(label, value) for _, _, label, value in scored[:cap]]

        # mode == "query"：同時提供課名與教師建議，去重後回傳
        seen_values: set[str] = set()
        candidates: list[tuple[int, str, str]] = []
        for course in self.courses:
            no = str(course.get("CourseNo") or "").strip().upper()
            name = str(course.get("CourseName") or "").strip()
            teacher = str(course.get("CourseTeacher") or "").strip()
            other_penalty = 2 if is_other_school(course) else 0

            if name:
                norm_name = normalize_text(name)
                if not norm:
                    if name not in seen_values:
                        seen_values.add(name)
                        candidates.append((10 + other_penalty, f"📘 {name}"[:100], name[:100]))
                elif norm_name.startswith(norm) or norm in norm_name:
                    pri = (0 if norm_name.startswith(norm) else 2) + other_penalty
                    if name not in seen_values:
                        seen_values.add(name)
                        candidates.append((pri, f"📘 {name}"[:100], name[:100]))

            if norm and teacher:
                for t_raw in re.split(r"[,、;；/]+", teacher):
                    t_clean = re.sub(r"\s+", "", t_raw).strip()
                    if not t_clean:
                        continue
                    t_norm = normalize_text(t_clean)
                    if norm in t_norm and t_clean not in seen_values:
                        seen_values.add(t_clean)
                        pri = (1 if t_norm.startswith(norm) else 3) + other_penalty
                        candidates.append((pri, f"👨‍🏫 {t_clean} 老師"[:100], t_clean[:100]))

            if norm and no and (no.startswith(raw_upper) or raw_upper in no) and no not in seen_values:
                seen_values.add(no)
                pri = (0 if no.startswith(raw_upper) else 4) + other_penalty
                candidates.append((pri, f"🔖 {no} {name}"[:100], no[:100]))

        candidates.sort(key=lambda x: (x[0], x[2]))
        return [(label, value) for _, label, value in candidates[:cap]]

    def start(self, interval_minutes: float = 30) -> None:
        if self._task and not self._task.done():
            return
        self.load_from_disk()

        async def loop():
            if self.age_seconds < interval_minutes * 60:
                await asyncio.sleep(interval_minutes * 60 - self.age_seconds)
            while True:
                try:
                    await self.refresh()
                except Exception:
                    logger.exception("課程目錄刷新發生錯誤")
                await asyncio.sleep(interval_minutes * 60)

        self._task = asyncio.create_task(loop())


def _default_cache_path() -> Path:
    from config import COURSE_SEMESTER, ROOT_DIR

    return ROOT_DIR / ".cache" / f"course_catalog_{COURSE_SEMESTER}.json"


catalog = CourseCatalog(_default_cache_path())


def autocomplete_query_choices(prefix: str, *, limit: int = 25) -> list[tuple[str, str]]:
    """供 /查課 Autocomplete 使用的課名／教師／課號建議。"""
    return catalog.suggest_autocomplete(prefix, mode="query", limit=limit)


def autocomplete_course_choices(prefix: str, *, limit: int = 25) -> list[tuple[str, str]]:
    """供 /大綱、/加追蹤、/個人課表 Autocomplete 使用的單一課程建議。"""
    return catalog.suggest_autocomplete(prefix, mode="course", limit=limit)


# ---------------------------------------------------------------------------
# 查詢流程：即時 API（名額最新）+ 本地目錄（模糊比對）
# ---------------------------------------------------------------------------

@dataclass
class SearchOutcome:
    courses: list[dict]
    used_catalog: bool
    catalog_age_seconds: float
    api_failed: bool = False


async def run_search(q: CourseQuery) -> SearchOutcome:
    from config import COURSE_SEMESTER
    from course_api import build_course_payload, fetch_course_data

    target_semester = str(q.semester or "").strip() or COURSE_SEMESTER
    use_default_catalog = target_semester == COURSE_SEMESTER

    api_tasks = []
    if q.course_no:
        api_tasks.append(fetch_course_data(build_course_payload(course_no=q.course_no, semester=target_semester)))
    else:
        if q.keyword:
            api_tasks.append(fetch_course_data(build_course_payload(course_name=q.keyword.replace(" ", ""), semester=target_semester)))
        if q.teacher:
            api_tasks.append(fetch_course_data(build_course_payload(course_teacher=q.teacher, semester=target_semester)))
        if not q.keyword and not q.teacher and q.code_prefixes:
            for prefix in q.code_prefixes[:2]:
                api_tasks.append(fetch_course_data(build_course_payload(course_no=prefix, semester=target_semester)))
        if not api_tasks and (not use_default_catalog or not catalog.ready) and (q.only_general or q.dimension):
            api_dim = "" if "," in q.dimension else q.dimension
            api_tasks.append(fetch_course_data(build_course_payload(dimension=api_dim, only_general=1, semester=target_semester)))
        if not api_tasks and (not use_default_catalog or not catalog.ready):
            # 沒有關鍵字也沒有目錄：只能拉全部（很慢，但 Discord 延遲回覆允許 15 分鐘）
            api_tasks.append(fetch_course_data(build_course_payload(semester=target_semester), timeout=300))

    results = await asyncio.gather(*api_tasks, return_exceptions=True) if api_tasks else []
    api_rows: list[dict] = []
    for r in results:
        if isinstance(r, list):
            api_rows.extend(r)
    api_failed = bool(api_tasks) and not api_rows

    used_catalog = False
    candidates: dict[str, dict] = {}
    if use_default_catalog and catalog.ready:
        if q.has_text or not api_rows:
            used_catalog = True
            for c in catalog.courses:
                candidates[str(c.get("CourseNo") or "").upper()] = c
        catalog.update_rows(api_rows)
    for c in merge_course_rows(api_rows):
        candidates[str(c.get("CourseNo") or "").upper()] = c  # 即時資料優先

    ranked = search_courses(list(candidates.values()), q)
    return SearchOutcome(ranked, used_catalog, catalog.age_seconds, api_failed)
