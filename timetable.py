"""本地課表圖片渲染模組（使用 Pillow，完全免費無需呼叫付費生圖 API）。"""
from __future__ import annotations

import io
import os
from pathlib import Path

from filter_utils import parse_time_slots

try:
    from PIL import Image, ImageDraw, ImageFont
    PIL_AVAILABLE = True
except ImportError:  # pragma: no cover
    PIL_AVAILABLE = False

DAY_ORDER = ["M", "T", "W", "R", "F", "S", "U"]
DAY_LABELS = {
    "M": "週一 (M)",
    "T": "週二 (T)",
    "W": "週三 (W)",
    "R": "週四 (R)",
    "F": "週五 (F)",
    "S": "週六 (S)",
    "U": "週日 (U)",
}
PERIOD_ORDER = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "A", "B", "C", "D"]
PERIOD_TIMES = {
    "1": "08:10",
    "2": "09:10",
    "3": "10:20",
    "4": "11:20",
    "5": "12:20",
    "6": "13:20",
    "7": "14:20",
    "8": "15:30",
    "9": "16:30",
    "10": "17:30",
    "A": "18:25",
    "B": "19:20",
    "C": "20:15",
    "D": "21:10",
}

# 柔和深色主題配色
BG_COLOR = (24, 27, 36)
HEADER_BG = (35, 40, 54)
GRID_COLOR = (56, 63, 82)
CELL_BG = (30, 34, 46)
TEXT_PRIMARY = (240, 244, 250)
TEXT_MUTED = (165, 174, 192)
CONFLICT_BG = (178, 38, 52)
CONFLICT_BORDER = (255, 107, 121)

COURSE_PALETTE = [
    (46, 114, 178),
    (43, 140, 118),
    (112, 86, 176),
    (176, 112, 46),
    (46, 134, 160),
    (148, 76, 144),
    (82, 138, 68),
    (168, 92, 92),
]

FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msjh.ttc",
    r"C:\Windows\Fonts\msjhbd.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\mingliu.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKtc-Regular.otf",
    "/System/Library/Fonts/PingFang.ttc",
]


def _find_cjk_font_path() -> str | None:
    env_font = os.getenv("TIMETABLE_FONT_PATH", "").strip()
    if env_font and Path(env_font).exists():
        return env_font

    project_fonts_dir = Path(__file__).resolve().parent / "fonts"
    if project_fonts_dir.is_dir():
        for ext in ("*.ttc", "*.ttf", "*.otf"):
            for candidate in sorted(project_fonts_dir.glob(ext)):
                return str(candidate)

    for font_path in FONT_CANDIDATES:
        if Path(font_path).exists():
            return font_path

    linux_fonts = Path("/usr/share/fonts")
    if linux_fonts.is_dir():
        for pattern in ("*NotoSansCJK*.ttc", "*NotoSansTC*.otf", "*NotoSansTC*.ttf", "*CJK*.ttc"):
            for candidate in linux_fonts.rglob(pattern):
                return str(candidate)
    return None


def _load_font(size: int):
    font_path = _find_cjk_font_path()
    if font_path:
        try:
            return ImageFont.truetype(font_path, size=size)
        except OSError:
            pass
    return ImageFont.load_default()


def _truncate_text(draw, text: str, font, max_width: int) -> str:
    if not text:
        return ""
    if draw.textlength(text, font=font) <= max_width:
        return text
    ellipsis = "…"
    trimmed = text
    while trimmed and draw.textlength(trimmed + ellipsis, font=font) > max_width:
        trimmed = trimmed[:-1]
    return (trimmed + ellipsis) if trimmed else ellipsis


def _wrap_text(draw, text: str, font, max_width: int, max_lines: int = 2) -> list[str]:
    lines: list[str] = []
    current = ""
    for ch in text:
        candidate = current + ch
        if draw.textlength(candidate, font=font) <= max_width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = ch
            if len(lines) >= max_lines - 1:
                break
    if current and len(lines) < max_lines:
        lines.append(current)
    if lines:
        consumed = "".join(lines)
        if len(consumed) < len(text):
            lines[-1] = _truncate_text(draw, lines[-1] + "…", font, max_width)
    return lines


def build_timetable_grid(
    courses: list[dict],
) -> tuple[list[str], list[str], dict[tuple[str, str], list[dict]], list[dict]]:
    """
    將課程資料整理為週課表網格。
    每筆 course 需包含：course_no, course_name, time_str（可選 teacher, room, is_wishlist）
    回傳：(顯示星期清單, 顯示節次清單, grid[(day, period)] -> [course, ...], 未定時間課程清單)
    """
    grid: dict[tuple[str, str], list[dict]] = {}
    unscheduled: list[dict] = []
    used_days: set[str] = set()
    used_periods: set[str] = set()

    for course in courses:
        slots = parse_time_slots(course.get("time_str", ""))
        if not slots:
            unscheduled.append(course)
            continue
        for day, period in slots:
            if day in DAY_LABELS and period in PERIOD_ORDER:
                used_days.add(day)
                used_periods.add(period)
                grid.setdefault((day, period), []).append(course)

    days = ["M", "T", "W", "R", "F"]
    if "S" in used_days:
        days.append("S")
    if "U" in used_days:
        days.append("U")

    # 預設顯示 1~10 節，若有夜間課程 (A~D) 再自動展開
    periods = list(PERIOD_ORDER[:10])
    for evening_p in PERIOD_ORDER[10:]:
        if evening_p in used_periods:
            periods.append(evening_p)

    return days, periods, grid, unscheduled


def render_timetable_png(
    courses: list[dict],
    *,
    title: str = "我的追蹤課表",
) -> bytes | None:
    """產出 PNG 課表圖片位元組；若環境未安裝 Pillow 則回傳 None。"""
    if not PIL_AVAILABLE:
        return None

    days, periods, grid, unscheduled = build_timetable_grid(courses)

    padding = 24
    title_height = 56
    header_height = 44
    time_col_width = 96
    col_width = 186
    row_height = 68
    footer_height = 44 if unscheduled else 24

    width = padding * 2 + time_col_width + col_width * len(days)
    height = padding * 2 + title_height + header_height + row_height * len(periods) + footer_height

    img = Image.new("RGB", (width, height), BG_COLOR)
    draw = ImageDraw.Draw(img)

    font_title = _load_font(22)
    font_header = _load_font(16)
    font_period = _load_font(15)
    font_small = _load_font(12)
    font_course = _load_font(13)

    # 計算衝堂格數
    conflict_cells = sum(1 for entries in grid.values() if len(entries) > 1)
    subtitle = f"共 {len(courses)} 門課"
    if conflict_cells:
        subtitle += f"  |  有 {conflict_cells} 個衝堂節次（紅底標示）"
    else:
        subtitle += "  |  無衝堂"

    draw.text((padding, padding), title, fill=TEXT_PRIMARY, font=font_title)
    draw.text((padding, padding + 30), subtitle, fill=TEXT_MUTED, font=font_small)

    # 為每門課指定固定顏色
    course_colors: dict[str, tuple[int, int, int]] = {}
    for idx, course in enumerate(courses):
        key = str(course.get("course_no") or course.get("course_name") or idx)
        if key not in course_colors:
            course_colors[key] = COURSE_PALETTE[len(course_colors) % len(COURSE_PALETTE)]

    table_top = padding + title_height
    table_left = padding

    # 畫表頭
    draw.rectangle(
        [table_left, table_top, width - padding, table_top + header_height],
        fill=HEADER_BG,
        outline=GRID_COLOR,
    )
    draw.text((table_left + 22, table_top + 12), "節次", fill=TEXT_PRIMARY, font=font_header)
    for col_idx, day in enumerate(days):
        x0 = table_left + time_col_width + col_idx * col_width
        draw.line([(x0, table_top), (x0, table_top + header_height)], fill=GRID_COLOR, width=1)
        label = DAY_LABELS[day]
        text_w = draw.textlength(label, font=font_header)
        draw.text((x0 + (col_width - text_w) / 2, table_top + 12), label, fill=TEXT_PRIMARY, font=font_header)

    # 畫節次與課程格子
    for row_idx, period in enumerate(periods):
        y0 = table_top + header_height + row_idx * row_height
        y1 = y0 + row_height

        # 左側節次欄
        draw.rectangle([table_left, y0, table_left + time_col_width, y1], fill=HEADER_BG, outline=GRID_COLOR)
        draw.text((table_left + 16, y0 + 12), f"第 {period} 節", fill=TEXT_PRIMARY, font=font_period)
        draw.text((table_left + 18, y0 + 36), PERIOD_TIMES.get(period, ""), fill=TEXT_MUTED, font=font_small)

        for col_idx, day in enumerate(days):
            x0 = table_left + time_col_width + col_idx * col_width
            x1 = x0 + col_width
            entries = grid.get((day, period), [])

            draw.rectangle([x0, y0, x1, y1], fill=CELL_BG, outline=GRID_COLOR)
            if not entries:
                continue

            box = [x0 + 4, y0 + 4, x1 - 4, y1 - 4]
            inner_width = col_width - 18

            if len(entries) > 1:
                draw.rounded_rectangle(box, radius=8, fill=CONFLICT_BG, outline=CONFLICT_BORDER, width=2)
                draw.text((x0 + 10, y0 + 8), f"！衝堂 ({len(entries)}門)", fill=(255, 240, 240), font=font_small)
                names = " / ".join(str(e.get("course_name", "未知")) for e in entries)
                for line_idx, line in enumerate(_wrap_text(draw, names, font_small, inner_width, max_lines=2)):
                    draw.text((x0 + 10, y0 + 26 + line_idx * 16), line, fill=TEXT_PRIMARY, font=font_small)
            else:
                course = entries[0]
                key = str(course.get("course_no") or course.get("course_name") or "")
                fill_color = course_colors.get(key, COURSE_PALETTE[0])
                draw.rounded_rectangle(box, radius=8, fill=fill_color)
                name = str(course.get("course_name", "未知課程"))
                lines = _wrap_text(draw, name, font_course, inner_width, max_lines=2)
                for line_idx, line in enumerate(lines):
                    draw.text((x0 + 10, y0 + 9 + line_idx * 17), line, fill=TEXT_PRIMARY, font=font_course)
                meta = str(course.get("course_no", ""))
                if course.get("is_wishlist"):
                    meta += " ★"
                meta_text = _truncate_text(draw, meta, font_small, inner_width)
                draw.text((x0 + 10, y1 - 21), meta_text, fill=(226, 236, 248), font=font_small)

    # 底部顯示未定時間課程
    if unscheduled:
        footer_y = table_top + header_height + row_height * len(periods) + 12
        names = "、".join(f"{c.get('course_name', '未知')}({c.get('course_no', '')})" for c in unscheduled)
        footer_text = _truncate_text(draw, f"未定時間：{names}", font_small, width - padding * 2)
        draw.text((padding, footer_y), footer_text, fill=TEXT_MUTED, font=font_small)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def render_timetable_text(courses: list[dict]) -> str:
    """純文字課表備援輸出（當環境未安裝 Pillow 時使用）。"""
    days, periods, grid, unscheduled = build_timetable_grid(courses)
    lines = ["📅 **追蹤課表（文字版）**"]
    for day in days:
        day_items = []
        for period in periods:
            entries = grid.get((day, period), [])
            if not entries:
                continue
            names = " / ".join(str(e.get("course_name", "未知")) for e in entries)
            prefix = "⚠️" if len(entries) > 1 else ""
            day_items.append(f"第{period}節 {prefix}{names}")
        if day_items:
            lines.append(f"**{DAY_LABELS[day]}**：" + "；".join(day_items))
    if unscheduled:
        names = "、".join(str(c.get("course_name", "未知")) for c in unscheduled)
        lines.append(f"**未定時間**：{names}")
    return "\n".join(lines)
