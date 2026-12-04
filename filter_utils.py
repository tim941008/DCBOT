# filter_utils.py
import re

# 節次分類對照表，之後若學校 API 格式有變，只改這裡就好
PERIOD_MAP = {
    "morning": {"1", "2", "3", "4"},
    "afternoon": {"5", "6", "7", "8", "9", "10"},
    "evening": {"A", "B", "C", "D"},
    "none": set(),
}

VALID_DAYS = {"M", "T", "W", "R", "F", "S", "U"}
_SLOT_RE = re.compile(r"^([MTWRFSU])([0-9]{1,2}|[A-D])$", re.IGNORECASE)


def parse_time_slots(course_time_str: str) -> list[tuple[str, str]]:
    """將課程時間字串（如 'W10,W9' 或 'M3, M4'）解析為 [('W', '10'), ('W', '9')]。"""
    if not course_time_str:
        return []

    slots: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in re.split(r"[,;\s/]+", str(course_time_str)):
        token = raw.strip().upper()
        if not token:
            continue
        match = _SLOT_RE.match(token)
        if match:
            pair = (match.group(1), match.group(2))
        elif len(token) >= 2 and token[0] in VALID_DAYS:
            pair = (token[0], token[1:])
        else:
            continue
        if pair not in seen:
            seen.add(pair)
            slots.append(pair)
    return slots


def slot_code(day: str, period: str) -> str:
    return f"{day.upper()}{period.upper()}"


def extract_slot_codes(course_time_str: str) -> set[str]:
    """回傳標準化節次代碼集合，例如 {'W9', 'W10'}。"""
    return {slot_code(day, period) for day, period in parse_time_slots(course_time_str)}


def find_time_conflicts(course_entries: list[tuple[str, str]]) -> dict[str, list[str]]:
    """
    依單一節次比對衝堂。
    course_entries: [(課程顯示名稱, 時間字串), ...]
    回傳：{節次代碼: [衝堂課程名稱清單]}
    """
    by_slot: dict[str, list[str]] = {}
    for label, time_str in course_entries:
        for day, period in parse_time_slots(time_str):
            code = slot_code(day, period)
            by_slot.setdefault(code, []).append(label)
    return {code: labels for code, labels in by_slot.items() if len(labels) > 1}


def has_slot_conflict(course_time_str: str, occupied_slots: set[str]) -> bool:
    """檢查課程時間是否與已佔用節次重疊。"""
    if not occupied_slots:
        return False
    return bool(extract_slot_codes(course_time_str) & occupied_slots)


def get_target_periods(period_group: str, explicit_periods: list) -> set:
    """整合優先級：若有 explicit_periods 則優先使用，否則才用分類對照。"""
    if explicit_periods:
        return {str(p).strip().upper() for p in explicit_periods if str(p).strip()}
    return set(PERIOD_MAP.get(period_group, set()))


def is_course_match(course_time_str: str, target_day: str, target_periods: set) -> bool:
    """
    比對課程時間是否符合星期與節次條件。
    - target_day 與 target_periods 皆空時回傳 True
    - 支援只指定星期（如 'W'）或只指定時段（如 afternoon）
    """
    normalized_day = str(target_day or "").strip().upper()
    normalized_periods = {str(p).strip().upper() for p in (target_periods or set()) if str(p).strip()}

    if not normalized_day and not normalized_periods:
        return True

    slots = parse_time_slots(course_time_str)
    for day, period in slots:
        day_ok = (not normalized_day) or (day == normalized_day)
        period_ok = (not normalized_periods) or (period in normalized_periods)
        if day_ok and period_ok:
            return True
    return False
