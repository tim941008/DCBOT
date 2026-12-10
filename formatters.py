from math import ceil

import discord

from course_api import normalize_course_no
from course_search import (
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
        return "🟢 不限人數"
    remaining = maximum - current
    if remaining > 0:
        return f"🟢 還有空位！剩 {remaining} 個位子"
    return "🔴 已額滿"


def format_course_card(
    course: dict,
    tracker_count: int = 0,
    *,
    student_id_suffix: str = "",
) -> str:
    name = course.get("CourseName", "未知")
    course_no = course.get("CourseNo", "未知")
    teacher = course.get("CourseTeacher", "未知")
    node = course.get("Node") or course.get("Time") or "未定"
    room = str(course.get("ClassRoomNo") or course.get("Room") or course.get("room") or "").strip()
    room_text = f" | 教室: {room}" if room else ""
    seats = seat_info(course)
    status = format_course_status(seats.enrolled, seats.capacity, unlimited=seats.unlimited)
    capacity_text = "不限" if seats.unlimited else str(seats.capacity)
    heat = f" | 🔥 {tracker_count} 人追蹤" if tracker_count > 0 else ""
    school = " | 🏫 外校課程" if is_other_school(course) else ""
    pe_tag = pe_category(course)
    pe_label = f" | 🏃 {pe_tag}" if pe_tag else ""

    split_badge = ""
    rule = extract_student_id_rule(course)
    if rule is not None:
        norm_suffix = normalize_student_id_suffix(student_id_suffix)
        if norm_suffix:
            is_match = matches_student_id(course, norm_suffix)
            split_badge = f" | 🎫 {rule['label']}（{'✅ 符合你的學號' if is_match else '⚠️ 學號不符'}）"
        else:
            split_badge = f" | 🎫 {rule['label']}"

    return (
        f"**{name}** ({course_no}) | {teacher} 老師 | 時間: {node}{room_text}{pe_label}{school}{split_badge}\n"
        f"👥 人數: {seats.enrolled}/{capacity_text} ➡️ {status}{heat}\n"
        "──────────────────\n"
    )


def format_search_results(
    courses: list[dict],
    keyword: str,
    page: int = 0,
    limit: int = 5,
    tracker_counts: dict[str, int] | None = None,
    *,
    student_id_suffix: str = "",
) -> str:
    if not courses:
        return "❌ 找不到相關課程，請換個關鍵字再試試。"

    counts = tracker_counts or {}
    total_pages = max(1, ceil(len(courses) / limit))
    page = min(max(page, 0), total_pages - 1)
    start = page * limit
    page_courses = courses[start:start + limit]
    result_lines = [
        f"✅ 找到了！以下是 **{keyword}** 的第 {page + 1}/{total_pages} 頁，顯示 {len(page_courses)} 筆搜尋結果（共 {len(courses)} 筆）：\n\n"
    ]
    for course in page_courses:
        course_no = normalize_course_no(course.get("CourseNo", ""))
        result_lines.append(
            format_course_card(
                course,
                tracker_count=counts.get(course_no, 0),
                student_id_suffix=student_id_suffix,
            )
        )
    if total_pages > 1:
        result_lines.append("如需查看更多結果，請使用「上一頁」與「下一頁」按鈕瀏覽。\n")
    return "".join(result_lines)


def format_tracking_overview(records: list[dict]) -> str:
    if not records:
        return "📭 你的追蹤清單目前是空的喔！"

    return "\n".join(records)


def normalize_course_input(course_no: str) -> str:
    return normalize_course_no(course_no)


def create_course_embed(course: dict, title: str = "課程即時狀態") -> discord.Embed:
    name = course.get("CourseName", "未知")
    course_no = course.get("CourseNo", "未知")
    teacher = course.get("CourseTeacher", "未知")
    node = course.get("Node") or course.get("Time") or "未定"
    seats = seat_info(course)

    color = discord.Color.green() if seats.remaining > 0 else discord.Color.red()
    status_text = f"{seats.enrolled}/不限 (不限人數)" if seats.unlimited else f"{seats.enrolled}/{seats.capacity} (剩餘 {seats.remaining})"

    embed = discord.Embed(title=title, color=color)
    embed.add_field(name="課程名稱", value=f"{name} ({course_no})", inline=False)
    embed.add_field(name="授課教師", value=teacher, inline=True)
    embed.add_field(name="上課時間", value=node, inline=True)
    embed.add_field(name="名額狀態", value=status_text, inline=False)

    return embed


def _bool_badge(value: bool | None) -> str:
    if value is True:
        return "✅ 有"
    if value is False:
        return "❌ 無"
    return "❓ 未明寫"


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
        title=f"📖 課程大綱重點｜{name} ({course_no})",
        color=discord.Color.blurple(),
    )
    info_parts = [f"教師：{teacher}", f"時間：{node}"]
    if room:
        info_parts.append(f"教室：{room}")
    embed.description = " ｜ ".join(info_parts)

    grading = analysis.get("grading") or []
    if grading:
        grading_text = "\n".join(
            f"• {item.get('item', '評分項目')}：**{item.get('percent')}%**"
            for item in grading
            if isinstance(item, dict)
        )
    else:
        grading_text = "（大綱未明確列出百分比）"
    embed.add_field(name="📊 評分比例", value=grading_text[:1024], inline=False)

    embed.add_field(name="📝 期中考", value=_bool_badge(analysis.get("has_midterm")), inline=True)
    embed.add_field(name="📝 期末考", value=_bool_badge(analysis.get("has_final")), inline=True)
    embed.add_field(name="👥 分組報告", value=_bool_badge(analysis.get("has_group_project")), inline=True)

    highlights = analysis.get("highlights") or []
    if highlights:
        embed.add_field(
            name="💡 課程重點",
            value="\n".join(f"• {h}" for h in highlights[:5])[:1024],
            inline=False,
        )

    class_labels = [
        label for label in (_format_class_entry(c) for c in (course_classes or []) if isinstance(c, dict)) if label
    ]
    if class_labels:
        embed.add_field(
            name="🏫 開課班級",
            value="、".join(dict.fromkeys(class_labels))[:1024],
            inline=False,
        )

    merge_labels = [
        label for label in (_format_merge_entry(m) for m in (merge_courses or []) if isinstance(m, dict)) if label
    ]
    if merge_labels:
        embed.add_field(
            name="🔗 合開課程",
            value="\n".join(f"• {label}" for label in dict.fromkeys(merge_labels))[:1024],
            inline=False,
        )

    source = analysis.get("source") or "rules"
    details_tag = "+coursedetials" if analysis.get("used_details_api") else ""
    cached_tag = "（快取命中）" if analysis.get("cached") else ""
    embed.set_footer(text=f"解析來源：{source}{details_tag}{cached_tag}")
    return embed
