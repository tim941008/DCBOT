"""自動排課：從多門想選的課（每門可有多個班別）中找出所有不衝堂的組合並排序。

此模組為純邏輯，不依賴 Discord 或網路，方便單元測試。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from filter_utils import extract_slot_codes, parse_time_slots

# 節次順序（用於計算空堂）；與 timetable.PERIOD_ORDER 一致
PERIOD_ORDER = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "A", "B", "C", "D"]
PERIOD_INDEX = {period: idx for idx, period in enumerate(PERIOD_ORDER)}
WEEKDAYS = ["M", "T", "W", "R", "F"]
EARLY_PERIODS = {"1"}
EVENING_PERIODS = {"A", "B", "C", "D"}

MAX_GROUPS = 10
MAX_SECTIONS_PER_GROUP = 40
DEFAULT_MAX_COLLECT = 2000
DEFAULT_MAX_STEPS = 200_000

SORT_MODES = {
    "balanced": "綜合推薦",
    "free_days": "最多空閒日",
    "compact": "最少空堂",
    "no_early": "避開早八",
    "seats": "名額最充裕",
}

_ITEM_SPLIT_RE = re.compile(r"[,，、;；\n]+")
_ALT_SPLIT_RE = re.compile(r"[|｜]+")


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class Section:
    """單一可選班別。"""

    course_no: str
    course_name: str
    group: str
    time_str: str = ""
    teacher: str = ""
    credits: float = 0.0
    remaining: int = 0
    capacity: int = 0
    slots: frozenset = field(default_factory=frozenset)

    @property
    def has_fixed_time(self) -> bool:
        return bool(self.slots)


@dataclass
class ScheduleGroup:
    """一門想選的課：從 sections 中挑一個班。"""

    label: str
    sections: list[Section]


@dataclass
class ScheduleOption:
    sections: tuple[Section, ...]
    skipped_groups: tuple[str, ...] = ()
    days_used: int = 0
    free_weekdays: int = 0
    gap_periods: int = 0
    early_classes: int = 0
    evening_classes: int = 0
    total_credits: float = 0.0
    min_remaining: int = 0
    total_remaining: int = 0

    @property
    def course_count(self) -> int:
        return len(self.sections)

    def to_timetable_courses(self) -> list[dict]:
        return [
            {
                "course_no": section.course_no,
                "course_name": section.course_name,
                "time_str": section.time_str,
                "teacher": section.teacher,
            }
            for section in self.sections
        ]


def parse_schedule_request(text: str) -> list[list[str]]:
    """
    解析使用者輸入。
    - 以逗號／頓號／分號／換行分隔「不同的課」
    - 以 | 分隔「同一門課的替代選項」（例如兩個課號擇一）
    例：'微積分, 普通物理, CS1001301|CS1001302'
    -> [['微積分'], ['普通物理'], ['CS1001301', 'CS1001302']]
    """
    groups: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()
    for item in _ITEM_SPLIT_RE.split(text or ""):
        alternatives = [alt.strip() for alt in _ALT_SPLIT_RE.split(item) if alt.strip()]
        if not alternatives:
            continue
        key = tuple(alt.upper() for alt in alternatives)
        if key in seen:
            continue
        seen.add(key)
        groups.append(alternatives)
    return groups


def section_from_course(course: dict, group: str) -> Section:
    """將課程 API 回傳的 dict 轉為 Section。"""
    time_str = str(course.get("Node") or course.get("CourseTimes") or course.get("Time") or "")
    if time_str.strip() == "未定":
        time_str = ""
    current = _safe_int(course.get("AllStudent", 0))
    capacity = _safe_int(course.get("Restrict2", 0))
    return Section(
        course_no=str(course.get("CourseNo", "")).strip().upper(),
        course_name=str(course.get("CourseName", "未知課程")),
        group=group,
        time_str=time_str,
        teacher=str(course.get("CourseTeacher", "") or ""),
        credits=_safe_float(course.get("CreditPoint", 0)),
        remaining=max(0, capacity - current),
        capacity=capacity,
        slots=frozenset(extract_slot_codes(time_str)),
    )


def _evaluate(sections: tuple[Section, ...], skipped: tuple[str, ...]) -> ScheduleOption:
    by_day: dict[str, list[int]] = {}
    early = 0
    evening = 0
    for section in sections:
        for day, period in parse_time_slots(section.time_str):
            idx = PERIOD_INDEX.get(period)
            if idx is None:
                continue
            by_day.setdefault(day, []).append(idx)
            if period in EARLY_PERIODS:
                early += 1
            if period in EVENING_PERIODS:
                evening += 1

    gaps = 0
    for indices in by_day.values():
        unique = sorted(set(indices))
        gaps += (unique[-1] - unique[0] + 1) - len(unique)

    remaining_values = [s.remaining for s in sections if s.capacity > 0]
    return ScheduleOption(
        sections=sections,
        skipped_groups=skipped,
        days_used=len(by_day),
        free_weekdays=sum(1 for day in WEEKDAYS if day not in by_day),
        gap_periods=gaps,
        early_classes=early,
        evening_classes=evening,
        total_credits=sum(s.credits for s in sections),
        min_remaining=min(remaining_values) if remaining_values else 0,
        total_remaining=sum(remaining_values),
    )


def _sort_key(option: ScheduleOption, mode: str):
    base = -option.course_count
    if mode == "free_days":
        return (base, -option.free_weekdays, option.days_used, option.gap_periods, option.early_classes)
    if mode == "compact":
        return (base, option.gap_periods, option.days_used, option.early_classes, -option.min_remaining)
    if mode == "no_early":
        return (base, option.early_classes, option.evening_classes, option.gap_periods, option.days_used)
    if mode == "seats":
        return (base, -option.min_remaining, -option.total_remaining, option.gap_periods)
    # balanced：空堂 + 上課天數 + 早八 加權
    score = option.gap_periods * 2 + option.days_used * 3 + option.early_classes + option.evening_classes
    return (base, score, -option.min_remaining)


def sort_schedules(options: list[ScheduleOption], mode: str = "balanced") -> list[ScheduleOption]:
    if mode not in SORT_MODES:
        mode = "balanced"
    return sorted(options, key=lambda option: _sort_key(option, mode))


@dataclass
class ScheduleResult:
    options: list[ScheduleOption]
    total_found: int
    truncated: bool
    full_match: bool
    group_count: int


def generate_schedules(
    groups: list[ScheduleGroup],
    *,
    sort_mode: str = "balanced",
    max_results: int = 25,
    max_collect: int = DEFAULT_MAX_COLLECT,
    max_steps: int = DEFAULT_MAX_STEPS,
    allow_partial: bool = True,
) -> ScheduleResult:
    """
    回溯搜尋所有不衝堂的組合（每組最多選一個班）。
    - 優先找出涵蓋所有組別的組合；若不存在且 allow_partial，則回傳涵蓋最多組別的組合。
    - 沒有固定時間的班別視為不衝堂。
    - max_collect / max_steps 避免組合爆炸。
    """
    active = [g for g in groups if g.sections]
    if not active:
        return ScheduleResult([], 0, False, False, len(groups))

    # 選項少的組別先排，剪枝效果較好
    ordered = sorted(active, key=lambda g: len(g.sections))
    n = len(ordered)
    best_count = 0
    collected: list[tuple[tuple[Section, ...], tuple[str, ...]]] = []
    steps = 0
    truncated = False  # 搜尋步數用盡，提早停止
    capped = False  # 收集數量已達上限

    def backtrack(idx: int, chosen: list[Section], occupied: frozenset, skipped: list[str]) -> None:
        nonlocal best_count, collected, steps, truncated, capped
        if truncated:
            return
        steps += 1
        if steps > max_steps:
            truncated = True
            return
        # 剪枝：剩下全選也追不上目前最佳
        if len(chosen) + (n - idx) < best_count:
            return
        if idx == n:
            count = len(chosen)
            if count == 0:
                return
            if count > best_count:
                best_count = count
                collected = []
                capped = False
            if len(collected) >= max_collect:
                capped = True
                if best_count == n:
                    truncated = True  # 已是全選且收集已滿，不可能更好
                return
            collected.append((tuple(chosen), tuple(skipped)))
            return

        group = ordered[idx]
        for section in group.sections:
            if section.slots & occupied:
                continue
            chosen.append(section)
            backtrack(idx + 1, chosen, occupied | section.slots, skipped)
            chosen.pop()
            if truncated:
                return

        if allow_partial:
            skipped.append(group.label)
            backtrack(idx + 1, chosen, occupied, skipped)
            skipped.pop()

    backtrack(0, [], frozenset(), [])

    missing_labels = tuple(g.label for g in groups if not g.sections)
    options = [_evaluate(sections, skipped + missing_labels) for sections, skipped in collected]
    options = sort_schedules(options, sort_mode)
    full_match = bool(options) and best_count == len(groups)
    return ScheduleResult(
        options=options[:max_results],
        total_found=len(options),
        truncated=truncated or capped,
        full_match=full_match,
        group_count=len(groups),
    )


def describe_option(option: ScheduleOption) -> str:
    """產生單一方案的摘要文字。"""
    parts = [
        f"{option.course_count} 門課",
        f"上課 {option.days_used} 天（週間空 {option.free_weekdays} 天）",
        f"空堂 {option.gap_periods} 節",
    ]
    if option.early_classes:
        parts.append(f"早八 {option.early_classes} 節")
    if option.evening_classes:
        parts.append(f"夜間 {option.evening_classes} 節")
    if option.total_credits:
        parts.append(f"約 {option.total_credits:g} 學分")
    return "｜".join(parts)
