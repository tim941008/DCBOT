from math import ceil

import discord

from course_api import normalize_course_no
from lottery_estimate import format_lottery_estimate
from course_search import (
    GENERAL_DIMENSION_LABELS,
    extract_student_id_rule,
    is_other_school,
    matches_student_id,
    normalize_student_id_suffix,
    pe_category,
    seat_info,
)


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def format_course_status(current: int, maximum: int, *, unlimited: bool = False) -> str:
    if unlimited:
        return "🟢 不限"
    remaining = maximum - current
    if remaining > 0:
        return f"🟢 剩 {remaining} 位"
    return "🔴 已額滿"


def _conflict_badge(course: dict, personal_courses: list[dict] | None) -> str:
    if not personal_courses:
        return ""
    node = str(course.get("Node") or course.get("Time") or "").strip()
    if not node or node == "未定":
        return ""
    from timetable_service import find_course_conflicts

    cno = normalize_course_no(str(course.get("CourseNo") or ""))
    others = [
        c for c in personal_courses
        if normalize_course_no(str(c.get("course_no") or c.get("CourseNo") or "")) != cno
    ]
    if not others:
        return "✅ 無衝堂"
    conflicts = find_course_conflicts(others, course)
    if conflicts:
        first_name = str(conflicts[0].get("course_name") or conflicts[0].get("course_no") or "已選課程")
        return f"⚠️ 與《{first_name}》衝堂"
    return "✅ 無衝堂"


def format_course_card(
    course: dict,
    tracker_count: int = 0,
    *,
    student_id_suffix: str = "",
    personal_courses: list[dict] | None = None,
) -> str:
    name = course.get("CourseName", "未知")
    course_no = course.get("CourseNo", "未知")
    teacher = course.get("CourseTeacher", "未知")
    node = course.get("Node") or course.get("Time") or "未定"
    room = str(course.get("ClassRoomNo") or course.get("Room") or course.get("room") or "").strip()
    room_text = f" ({room})" if room else ""
    seats = seat_info(course)
    status = format_course_status(seats.enrolled, seats.capacity, unlimited=seats.unlimited)
    capacity_text = "不限" if seats.unlimited else str(seats.capacity)

    badges: list[str] = ["🏫 外校"] if is_other_school(course) else []

    dimension = str(course.get("Dimension") or "").strip().upper()
    if dimension in GENERAL_DIMENSION_LABELS:
        badges.append(f"🧭 向度{dimension}・{GENERAL_DIMENSION_LABELS[dimension]}")

    pe_tag = pe_category(course)
    if pe_tag:
        badges.append(f"🏃 {pe_tag}")

    conflict_text = _conflict_badge(course, personal_courses)
    if conflict_text:
        badges.append(conflict_text)

    rule = extract_student_id_rule(course)
    if rule is not None:
        norm_suffix = normalize_student_id_suffix(student_id_suffix)
        if norm_suffix:
            is_match = matches_student_id(course, norm_suffix)
            badges.append(f"🎫 {rule['label']}（{'✅ 符合學號' if is_match else '⚠️ 學號不符'}）")
        else:
            badges.append(f"🎫 {rule['label']}")

    if tracker_count > 0:
        badges.append(f"🔥 {tracker_count} 人追蹤")

    lines = [
        f"**{name}** `{course_no}`",
        f"{teacher}｜{node}{room_text}｜👥 {seats.enrolled}/{capacity_text}｜{status}",
    ]
    if badges:
        lines.append("・".join(badges))
    lottery_text = format_lottery_estimate(
        seats.enrolled, seats.capacity, unlimited=seats.unlimited
    )
    if lottery_text:
        lines.append(lottery_text)
    return "\n".join(lines) + "\n\n"


def format_search_results(
    courses: list[dict],
    keyword: str,
    page: int = 0,
    limit: int = 5,
    tracker_counts: dict[str, int] | None = None,
    *,
    student_id_suffix: str = "",
    personal_courses: list[dict] | None = None,
) -> str:
    if not courses:
        return "❌ 找不到課程，換個關鍵字再試。"

    counts = tracker_counts or {}
    total_pages = max(1, ceil(len(courses) / limit))
    page = min(max(page, 0), total_pages - 1)
    start = page * limit
    page_courses = courses[start:start + limit]
    result_lines = [
        f"🔍 **{keyword}**（共 {len(courses)} 筆｜第 {page + 1}/{total_pages} 頁）\n\n"
    ]
    for course in page_courses:
        course_no = normalize_course_no(course.get("CourseNo", ""))
        result_lines.append(
            format_course_card(
                course,
                tracker_count=counts.get(course_no, 0),
                student_id_suffix=student_id_suffix,
                personal_courses=personal_courses,
            )
        )
    return "".join(result_lines)


def format_tracking_overview(records: list[dict]) -> str:
    if not records:
        return "📭 追蹤清單是空的。"

    return "\n".join(records)


def normalize_course_input(course_no: str) -> str:
    return normalize_course_no(course_no)


def create_course_embed(course: dict, title: str = "課程即時狀態") -> discord.Embed:
    name = course.get("CourseName", "未知")
    course_no = course.get("CourseNo", "未知")
    teacher = course.get("CourseTeacher", "未知")
    node = course.get("Node") or course.get("Time") or "未定"
    room = str(course.get("ClassRoomNo") or course.get("Room") or "").strip()
    seats = seat_info(course)
    color = discord.Color.green() if seats.remaining > 0 else discord.Color.red()
    status = format_course_status(seats.enrolled, seats.capacity, unlimited=seats.unlimited)
    embed = discord.Embed(
        title=f"{title}｜{name} `{course_no}`"[:256],
        description=f"{teacher}｜{node}" + (f"｜{room}" if room else ""),
        color=color,
    )
    embed.add_field(name="👥 名額", value="不限" if seats.unlimited else f"{seats.enrolled}/{seats.capacity}", inline=True)
    embed.add_field(name="狀態", value=status, inline=True)
    return embed


def _bool_badge(value: bool | None) -> str:
    if value is True:
        return "✅ 有"
    if value is False:
        return "❌ 無"
    return "❓ 未明"


def _format_class_entry(item: dict) -> str:
    for keys in (
        ("ClassName", "ClassNo"),
        ("DeptName", "Grade", "OpenClass"),
        ("Name", "Code"),
    ):
        parts = [str(item.get(k) or "").strip() for k in keys if str(item.get(k) or "").strip()]
        if parts:
            return " ".join(parts)
    vals = [str(v).strip() for v in item.values() if isinstance(v, (str, int)) and str(v).strip()]
    return " ".join(vals[:2]) if vals else ""


def _format_merge_entry(item: dict) -> str:
    no = str(item.get("CourseNo") or item.get("MergeCourseNo") or item.get("courseNo") or "").strip().upper()
    name = str(item.get("CourseName") or item.get("MergeCourseName") or item.get("courseName") or "").strip()
    dept = str(item.get("DeptName") or item.get("ClassName") or "").strip()
    if no and name:
        return f"`{no}` {name}" + (f"（{dept}）" if dept else "")
    if no:
        return f"`{no}`" + (f"（{dept}）" if dept else "")
    return _format_class_entry(item)


def create_syllabus_embed(
    course: dict,
    analysis: dict,
    *,
    merge_courses: list[dict] | None = None,
    course_classes: list[dict] | None = None,
) -> discord.Embed:
    """將 syllabus_service.analyze_syllabus 的結構化結果格式化為 Discord Embed（含合開與開課班級）。"""
    name = analysis.get("course_name") or course.get("CourseName") or "未知課程"
    course_no = analysis.get("course_no") or course.get("CourseNo") or "未知"
    teacher = course.get("CourseTeacher") or "未知"
    node = course.get("Node") or course.get("Time") or "未定"
    room = str(course.get("ClassRoomNo") or course.get("Room") or "").strip()

    embed = discord.Embed(
        title=f"📖 {name} `{course_no}`"[:256],
        color=discord.Color.blurple(),
    )
    info_parts = [teacher, node]
    if room:
        info_parts.append(room)
    dimension = str(course.get("Dimension") or "").strip().upper()
    if dimension in GENERAL_DIMENSION_LABELS:
        info_parts.append(f"🧭 向度{dimension}・{GENERAL_DIMENSION_LABELS[dimension]}")
    embed.description = "｜".join(info_parts)

    grading = analysis.get("grading") or []
    if grading:
        grading_text = "\n".join(
            f"• {item.get('item', '評分項目')}：**{item.get('percent')}%**"
            for item in grading
            if isinstance(item, dict)
        )
    else:
        grading_text = "大綱未列百分比"
    embed.add_field(name="📊 評分比例", value=grading_text[:1024], inline=False)

    embed.add_field(name="期中考", value=_bool_badge(analysis.get("has_midterm")), inline=True)
    embed.add_field(name="期末考", value=_bool_badge(analysis.get("has_final")), inline=True)
    embed.add_field(name="分組報告", value=_bool_badge(analysis.get("has_group_project")), inline=True)

    highlights = analysis.get("highlights") or []
    if highlights:
        embed.add_field(
            name="💡 重點",
            value="\n".join(f"• {h}" for h in highlights[:3])[:1024],
            inline=False,
        )

    class_labels = [
        label for label in (_format_class_entry(c) for c in (course_classes or []) if isinstance(c, dict)) if label
    ]
    if class_labels:
        uniq_classes = list(dict.fromkeys(class_labels))
        class_text = "、".join(uniq_classes[:12])
        if len(uniq_classes) > 12:
            class_text += f"…等共 {len(uniq_classes)} 班"
        embed.add_field(name="🏫 開課班級", value=class_text[:1024], inline=False)

    merge_labels = [
        label for label in (_format_merge_entry(m) for m in (merge_courses or []) if isinstance(m, dict)) if label
    ]
    if merge_labels:
        uniq_merge = list(dict.fromkeys(merge_labels))
        merge_text = "\n".join(f"• {label}" for label in uniq_merge[:8])
        if len(uniq_merge) > 8:
            merge_text += f"\n…等共 {len(uniq_merge)} 門"
        embed.add_field(name="🔗 合開課程", value=merge_text[:1024], inline=False)

    source = analysis.get("source") or "rules"
    details_tag = "+coursedetials" if analysis.get("used_details_api") else ""
    cached_tag = "（快取命中）" if analysis.get("cached") else ""
    embed.set_footer(text=f"來源 {source}{details_tag}{cached_tag}")
    return embed
