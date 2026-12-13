"""候選清單與輕量排課產生器（支援 4 大偏好開關、回溯剪枝與 Top-3 差異化組合）。"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from pathlib import Path
import threading
from typing import Any

from config import COURSE_SEMESTER, ROOT_DIR
from course_api import normalize_course_no
from filter_utils import parse_time_slots

logger = logging.getLogger(__name__)

MAX_CANDIDATES = 15
DEFAULT_CANDIDATE_FILE = ROOT_DIR / ".cache" / "candidate_wishlists.json"
_PERIOD_INDEX = {p: i for i, p in enumerate(["0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "A", "B", "C", "D"])}


@dataclass
class SchedulePrefs:
    """排課 4 大二元偏好開關。"""

    avoid_early: bool = False   # 避開早八（第 0、1 節）
    compact: bool = False       # 課程集中（減少上課天數與空堂）
    keep_lunch: bool = False    # 保留午休（第 5 節）
    free_friday: bool = False   # 週五盡量空（F）

    def active_labels(self) -> list[str]:
        labels: list[str] = []
        if self.avoid_early:
            labels.append("避開早八")
        if self.compact:
            labels.append("課程集中")
        if self.keep_lunch:
            labels.append("保留午休")
        if self.free_friday:
            labels.append("週五盡量空")
        return labels


def _normalize_candidate(course: dict[str, Any], *, priority: str = "flexible") -> dict[str, Any]:
    cno = normalize_course_no(str(course.get("course_no") or course.get("CourseNo") or ""))
    name = str(course.get("course_name") or course.get("CourseName") or cno or "未知課程").strip()
    node = str(course.get("node") or course.get("Node") or course.get("time_str") or "").strip()
    room = str(course.get("room") or course.get("ClassRoomNo") or course.get("Room") or "").strip()
    teacher = str(course.get("teacher") or course.get("CourseTeacher") or "").strip()
    try:
        credit = float(course.get("credit") or course.get("CreditPoint") or 0)
    except (TypeError, ValueError):
        credit = 0.0
    prio = "required" if str(priority or course.get("priority") or "").strip().lower() in {"required", "必排"} else "flexible"
    return {
        "course_no": cno,
        "course_name": name,
        "node": node,
        "room": room,
        "teacher": teacher,
        "credit": credit,
        "priority": prio,
    }


def _course_slots(course: dict[str, Any]) -> frozenset[tuple[str, str]]:
    return frozenset(parse_time_slots(str(course.get("node") or course.get("Node") or "")))


class CandidateStore:
    """使用者候選課程清單儲存（每位使用者每學期上限 15 門）。"""

    def __init__(self, storage_path: Path | None = DEFAULT_CANDIDATE_FILE) -> None:
        self.storage_path = Path(storage_path) if storage_path is not None else None
        self._lock = threading.RLock()
        self._data: dict[str, list[dict[str, Any]]] = {}
        self._load()

    def _key(self, user_id: int | str, semester: str) -> str:
        sem = str(semester or COURSE_SEMESTER).strip() or COURSE_SEMESTER
        return f"{str(user_id).strip()}:{sem}"

    def _load(self) -> None:
        if self.storage_path is None or not self.storage_path.exists():
            return
        try:
            raw = json.loads(self.storage_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data = {k: list(v) for k, v in raw.items() if isinstance(v, list)}
        except Exception:
            logger.debug("讀取候選清單快取失敗：%s", self.storage_path, exc_info=True)

    def _save(self) -> None:
        if self.storage_path is None:
            return
        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.storage_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.storage_path)
        except Exception:
            logger.debug("寫入候選清單快取失敗：%s", self.storage_path, exc_info=True)

    def list_candidates(self, user_id: int | str, *, semester: str = COURSE_SEMESTER) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(c) for c in self._data.get(self._key(user_id, semester), [])]

    def add_candidate(
        self,
        user_id: int | str,
        course: dict[str, Any],
        *,
        semester: str = COURSE_SEMESTER,
        priority: str = "flexible",
    ) -> tuple[bool, str]:
        item = _normalize_candidate(course, priority=priority)
        if not item["course_no"]:
            return False, "缺少有效課號。"
        with self._lock:
            key = self._key(user_id, semester)
            items = self._data.setdefault(key, [])
            for idx, existing in enumerate(items):
                if existing["course_no"] == item["course_no"]:
                    items[idx] = item
                    self._save()
                    return True, f"已更新候選課程 **{item['course_name']} ({item['course_no']})**。"
            if len(items) >= MAX_CANDIDATES:
                return False, f"候選清單最多只能加入 {MAX_CANDIDATES} 門課，請先移除部分課程。"
            items.append(item)
            self._save()
            return True, f"已加入候選清單：**{item['course_name']} ({item['course_no']})**。"

    def remove_candidate(self, user_id: int | str, course_no: str, *, semester: str = COURSE_SEMESTER) -> bool:
        cno = normalize_course_no(course_no)
        with self._lock:
            key = self._key(user_id, semester)
            items = self._data.get(key, [])
            kept = [c for c in items if c["course_no"] != cno]
            if len(kept) == len(items):
                return False
            self._data[key] = kept
            self._save()
            return True

    def clear_candidates(self, user_id: int | str, *, semester: str = COURSE_SEMESTER) -> int:
        with self._lock:
            key = self._key(user_id, semester)
            count = len(self._data.get(key, []))
            self._data.pop(key, None)
            self._save()
            return count


default_candidate_store = CandidateStore()


def _score_combination(courses: list[dict[str, Any]], prefs: SchedulePrefs) -> tuple[float, dict[str, Any]]:
    all_slots: set[tuple[str, str]] = set()
    for c in courses:
        all_slots.update(_course_slots(c))

    days_used = {d for d, _ in all_slots}
    early_slots = sum(1 for _, p in all_slots if p in {"0", "1"})
    lunch_slots = sum(1 for _, p in all_slots if p == "5")
    friday_slots = sum(1 for d, _ in all_slots if d == "F")

    # 計算每日空堂數（介於當日首尾節之間的空節）
    gaps = 0
    by_day: dict[str, list[int]] = {}
    for d, p in all_slots:
        if p in _PERIOD_INDEX:
            by_day.setdefault(d, []).append(_PERIOD_INDEX[p])
    for indices in by_day.values():
        if len(indices) >= 2:
            span = max(indices) - min(indices) + 1
            gaps += max(0, span - len(set(indices)))

    total_credits = sum(float(c.get("credit") or 0) for c in courses)
    score = len(courses) * 20.0 + total_credits * 1.5

    if prefs.avoid_early:
        score -= early_slots * 14.0
    if prefs.keep_lunch:
        score -= lunch_slots * 12.0
    if prefs.free_friday:
        score -= (18.0 if friday_slots else 0.0) + friday_slots * 5.0
    if prefs.compact:
        score -= len(days_used) * 6.0 + gaps * 4.0

    metrics = {
        "days": len(days_used),
        "gaps": gaps,
        "early_slots": early_slots,
        "lunch_slots": lunch_slots,
        "friday_slots": friday_slots,
        "total_credits": total_credits,
    }
    return round(score, 2), metrics


def generate_top_combinations(
    candidates: list[dict[str, Any]],
    *,
    base_courses: list[dict[str, Any]] | None = None,
    prefs: SchedulePrefs | None = None,
    top_k: int = 3,
    max_states: int = 2000,
) -> list[dict[str, Any]]:
    """
    從候選清單（最多 15 門）以回溯剪枝產出最多 top_k 組具差異性的不衝堂排課組合。
    - 保留既有的 base_courses 時段，不與現有課表衝堂。
    - priority == 'required'（必排）課程優先鎖定；若彼此衝突則自動降為彈性候選。
    - 輸出優先確保組合間至少差異 >= 2 門課（不足時放寬至 >= 1 門）。
    """
    if not candidates:
        return []

    prefs = prefs or SchedulePrefs()
    norm_candidates = [_normalize_candidate(c) for c in candidates[:MAX_CANDIDATES]]

    base_slots: set[tuple[str, str]] = set()
    base_nos: set[str] = set()
    for bc in base_courses or []:
        cno = normalize_course_no(str(bc.get("course_no") or bc.get("CourseNo") or ""))
        if cno:
            base_nos.add(cno)
        base_slots.update(_course_slots(bc))

    # 排除已在既有課表中的課號，並預先計算每門候選的時段
    filtered: list[tuple[dict[str, Any], frozenset[tuple[str, str]]]] = []
    for c in norm_candidates:
        if c["course_no"] in base_nos:
            continue
        slots = _course_slots(c)
        if slots & base_slots:
            continue  # 與現有已鎖定課表衝堂
        filtered.append((c, slots))

    if not filtered:
        return []

    req_items = [(c, s) for c, s in filtered if c["priority"] == "required"]
    flex_items = [(c, s) for c, s in filtered if c["priority"] != "required"]

    # 嘗試鎖定必排課程；若必排彼此衝堂則全轉彈性
    locked_courses: list[dict[str, Any]] = []
    locked_slots: set[tuple[str, str]] = set(base_slots)
    req_conflict = False
    for c, s in req_items:
        if s & locked_slots:
            req_conflict = True
            break
        locked_courses.append(c)
        locked_slots.update(s)

    if req_conflict:
        locked_courses = []
        locked_slots = set(base_slots)
        pool = filtered
    else:
        pool = flex_items

    # 回溯搜尋所有無衝堂子集合（含最大剪枝上限保護）
    found: list[tuple[float, list[dict[str, Any]], dict[str, Any]]] = []
    visited = 0

    def backtrack(idx: int, chosen: list[dict[str, Any]], used_slots: set[tuple[str, str]]) -> None:
        nonlocal visited
        if visited >= max_states:
            return
        if idx == len(pool):
            if not chosen:
                return
            visited += 1
            full_list = list(base_courses or []) + chosen
            score, metrics = _score_combination(full_list, prefs)
            found.append((score, list(chosen), metrics))
            return

        course, slots = pool[idx]
        # 分支 1：選這門課（若不衝堂）
        if not (slots & used_slots):
            chosen.append(course)
            backtrack(idx + 1, chosen, used_slots | set(slots))
            chosen.pop()
        # 分支 2：不選這門課
        backtrack(idx + 1, chosen, used_slots)

    backtrack(0, list(locked_courses), set(locked_slots))
    if not found:
        return []

    found.sort(key=lambda x: (-x[0], -len(x[1]), [c["course_no"] for c in x[1]]))

    # 挑選差異化 Top-K（先要求對稱差 >= 2 門，不足再放寬至 >= 1 門）
    selected: list[tuple[float, list[dict[str, Any]], dict[str, Any]]] = []
    selected_sets: list[set[str]] = []

    for min_diff in (2, 1):
        for entry in found:
            if len(selected) >= top_k:
                break
            cset = {c["course_no"] for c in entry[1]}
            if any(cset == s for s in selected_sets):
                continue
            if all(len(cset ^ s) >= min_diff for s in selected_sets):
                selected.append(entry)
                selected_sets.append(cset)
        if len(selected) >= top_k:
            break

    results: list[dict[str, Any]] = []
    for rank, (score, chosen, metrics) in enumerate(selected, start=1):
        results.append(
            {
                "rank": rank,
                "score": score,
                "courses": chosen,
                "course_nos": [c["course_no"] for c in chosen],
                "metrics": metrics,
            }
        )
    return results
