"""視覺化週課表 PNG 圖片生成器（基於 Pillow，支援跨節次合併色塊與衝堂標示）。"""
from __future__ import annotations

from dataclasses import dataclass
import io
import logging
import os
from pathlib import Path
from typing import Any

from filter_utils import parse_time_slots

logger = logging.getLogger(__name__)
_MISSING_FONT_WARNED = False

try:
    from PIL import Image, ImageDraw, ImageFont
    PIL_AVAILABLE = True
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]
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

PERIOD_ORDER = ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "A", "B", "C", "D"]
DEFAULT_DAYTIME_PERIODS = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "10"]
EVENING_PERIODS = ["A", "B", "C", "D"]

PERIOD_TIMES = {
    "0": "07:10",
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

# 柔和深色主題配色（與 timetable.py 風格一致）
BG_COLOR = (24, 27, 36)
HEADER_BG = (35, 40, 54)
GRID_COLOR = (56, 63, 82)
CELL_BG = (30, 34, 46)
TEXT_PRIMARY = (240, 244, 250)
TEXT_SECONDARY = (224, 234, 248)
TEXT_MUTED = (165, 174, 192)
CONFLICT_BG = (178, 38, 52)
CONFLICT_BORDER = (255, 107, 121)
REQUIRED_BORDER = (245, 198, 92)
REQUIRED_BADGE_TEXT = (255, 232, 163)
REQUIRED_PALETTE = [
    (42, 92, 148),
    (54, 108, 134),
    (74, 88, 154),
    (52, 118, 112),
]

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
    # Windows 原生
    r"C:\Windows\Fonts\msjh.ttc",
    r"C:\Windows\Fonts\msjhbd.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\mingliu.ttc",
    # WSL2 掛載 Windows 字型
    "/mnt/c/Windows/Fonts/msjh.ttc",
    "/mnt/c/Windows/Fonts/msjhbd.ttc",
    "/mnt/c/Windows/Fonts/msyh.ttc",
    "/mnt/c/Windows/Fonts/mingliu.ttc",
    # Linux Noto CJK (Debian/Ubuntu/Fedora/Arch)
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKtc-Regular.otf",
    "/usr/share/fonts/truetype/noto/NotoSansTC-Regular.ttf",
    # Linux 文泉驛 / 文鼎 CJK
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
    "/usr/share/fonts/truetype/arphic/ukai.ttc",
    # macOS PingFang
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
]

MISSING_CJK_FONT_WARNING = (
    "找不到可用的繁體中文字型，課表圖片可能顯示為方塊亂碼。"
    "請於 Linux/WSL2 安裝 `sudo apt install fonts-noto-cjk`（或 `fonts-wqy-zenhei`），"
    "或將字型放入專案 `fonts/` 目錄，或設定環境變數 `TIMETABLE_FONT_PATH`。"
)


@dataclass(frozen=True)
class TimetableBlock:
    """代表課表上的一個繪製區塊（可能是跨節次合併的單一課程，或是單格衝堂區塊）。"""

    day: str
    start_index: int
    length: int
    periods: tuple[str, ...]
    courses: tuple[dict[str, Any], ...]
    is_conflict: bool = False


def _first_non_empty(raw: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value is not None:
            text = str(value).strip()
            if text:
                return text
    return ""


def normalize_course(raw: dict[str, Any]) -> dict[str, Any]:
    """將 timetable_service 或學校 API 格式的課程 dict 標準化為統一欄位。"""
    source = str(raw.get("source") or "").strip().lower()
    req_opt = str(raw.get("RequireOption") or "").strip().upper()
    return {
        "course_no": _first_non_empty(raw, "course_no", "CourseNo"),
        "course_name": _first_non_empty(raw, "course_name", "CourseName") or "未知課程",
        "node": _first_non_empty(raw, "node", "time_str", "Node"),
        "room": _first_non_empty(raw, "room", "ClassRoomNo", "Room"),
        "teacher": _first_non_empty(raw, "teacher", "CourseTeacher"),
        "is_wishlist": bool(raw.get("is_wishlist", False)),
        "is_required": bool(raw.get("is_required", False)) or source == "required" or req_opt == "R",
    }


def _course_identity(course: dict[str, Any]) -> str:
    if course.get("course_no"):
        return f"no:{course['course_no']}"
    return f"name:{course.get('course_name', '')}|teacher:{course.get('teacher', '')}|room:{course.get('room', '')}"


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

    search_dirs = [Path("/usr/share/fonts"), Path.home() / ".local" / "share" / "fonts"]
    patterns = (
        "*NotoSansCJK*.ttc",
        "*NotoSansTC*.otf",
        "*NotoSansTC*.ttf",
        "*SourceHanSans*.otf",
        "*TaipeiSans*.ttf",
        "*wqy*.ttc",
        "*CJK*.ttc",
    )
    for font_dir in search_dirs:
        if font_dir.is_dir():
            for pattern in patterns:
                for candidate in sorted(font_dir.rglob(pattern)):
                    return str(candidate)
    return None


def get_font_status() -> dict[str, Any]:
    """回傳目前中文字型偵測狀態與缺字警告，供啟動健康檢查或測試使用。"""
    font_path = _find_cjk_font_path()
    return {
        "found": bool(font_path),
        "path": font_path,
        "warning": "" if font_path else MISSING_CJK_FONT_WARNING,
    }


def _load_font(size: int):
    global _MISSING_FONT_WARNED
    font_path = _find_cjk_font_path()
    if font_path:
        try:
            return ImageFont.truetype(font_path, size=size)
        except OSError as exc:
            logger.warning("載入中文字型失敗 (%s): %s，將改用預設字型。", font_path, exc)
    if not _MISSING_FONT_WARNED:
        logger.warning(MISSING_CJK_FONT_WARNING)
        _MISSING_FONT_WARNED = True
    return ImageFont.load_default()


def _truncate_text(draw, text: str, font, max_width: int) -> str:
    if not text or max_width <= 0:
        return ""
    if draw.textlength(text, font=font) <= max_width:
        return text
    ellipsis = "…"
    trimmed = text
    while trimmed and draw.textlength(trimmed + ellipsis, font=font) > max_width:
        trimmed = trimmed[:-1]
    return (trimmed + ellipsis) if trimmed else ellipsis


def _wrap_text(draw, text: str, font, max_width: int, max_lines: int = 2) -> list[str]:
    if not text or max_lines <= 0 or max_width <= 0:
        return []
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


def _lighten_color(rgb: tuple[int, int, int], amount: int = 28) -> tuple[int, int, int]:
    return (
        min(255, rgb[0] + amount),
        min(255, rgb[1] + amount),
        min(255, rgb[2] + amount),
    )


def build_timetable_layout(
    courses: list[dict[str, Any]],
    *,
    include_saturday: bool | None = None,
) -> tuple[list[str], list[str], list[TimetableBlock], list[dict[str, Any]]]:
    """
    將課程清單整理為課表欄位、節次與合併後的繪製區塊。

    回傳：(days, periods, blocks, unscheduled)
    - days: 顯示星期清單（預設 M–F，有週六課或 include_saturday=True 時包含 S，有週日課包含 U）
    - periods: 顯示節次清單（預設 1–10，有 0 節或 A–D 夜間節次自動延伸）
    - blocks: 跨節次合併後的 TimetableBlock 清單（衝堂格不合併，is_conflict=True）
    - unscheduled: 無法解析時間的課程清單
    """
    grid: dict[tuple[str, str], list[dict[str, Any]]] = {}
    unscheduled: list[dict[str, Any]] = []
    used_days: set[str] = set()
    used_periods: set[str] = set()

    for raw_course in courses:
        course = normalize_course(raw_course)
        slots = parse_time_slots(course["node"])
        valid_slots = [
            (day, period)
            for day, period in slots
            if day in DAY_LABELS and period in PERIOD_ORDER
        ]
        if not valid_slots:
            unscheduled.append(course)
            continue
        for day, period in valid_slots:
            used_days.add(day)
            used_periods.add(period)
            grid.setdefault((day, period), []).append(course)

    days = ["M", "T", "W", "R", "F"]
    if include_saturday is True or "S" in used_days:
        days.append("S")
    if "U" in used_days:
        if "S" not in days:
            days.append("S")
        days.append("U")

    periods: list[str] = []
    if "0" in used_periods:
        periods.append("0")
    periods.extend(DEFAULT_DAYTIME_PERIODS)

    max_evening_idx = -1
    for idx, evening_p in enumerate(EVENING_PERIODS):
        if evening_p in used_periods:
            max_evening_idx = idx
    if max_evening_idx >= 0:
        periods.extend(EVENING_PERIODS[: max_evening_idx + 1])

    blocks: list[TimetableBlock] = []
    for day in days:
        row_idx = 0
        while row_idx < len(periods):
            period = periods[row_idx]
            entries = grid.get((day, period), [])
            if not entries:
                row_idx += 1
                continue

            if len(entries) > 1:
                blocks.append(
                    TimetableBlock(
                        day=day,
                        start_index=row_idx,
                        length=1,
                        periods=(period,),
                        courses=tuple(entries),
                        is_conflict=True,
                    )
                )
                row_idx += 1
                continue

            course = entries[0]
            identity = _course_identity(course)
            end_idx = row_idx + 1
            while end_idx < len(periods):
                next_entries = grid.get((day, periods[end_idx]), [])
                if len(next_entries) == 1 and _course_identity(next_entries[0]) == identity:
                    end_idx += 1
                else:
                    break

            blocks.append(
                TimetableBlock(
                    day=day,
                    start_index=row_idx,
                    length=end_idx - row_idx,
                    periods=tuple(periods[row_idx:end_idx]),
                    courses=(course,),
                    is_conflict=False,
                )
            )
            row_idx = end_idx

    return days, periods, blocks, unscheduled


def render_weekly_timetable(
    courses: list[dict[str, Any]],
    *,
    title: str = "個人週課表",
    subtitle: str = "",
    include_saturday: bool | None = None,
) -> io.BytesIO:
    """
    產生視覺化週課表 PNG，回傳已 seek(0) 的 io.BytesIO，
    可直接傳入 discord.File(buf, filename="timetable.png")。
    """
    if not PIL_AVAILABLE:
        raise RuntimeError("Pillow 未安裝，無法產生週課表 PNG 圖片。")

    days, periods, blocks, unscheduled = build_timetable_layout(
        courses,
        include_saturday=include_saturday,
    )

    padding = 24
    title_height = 58
    header_height = 44
    time_col_width = 98
    col_width = 188
    row_height = 68
    footer_height = 44 if unscheduled else 24

    width = padding * 2 + time_col_width + col_width * len(days)
    height = padding * 2 + title_height + header_height + row_height * len(periods) + footer_height

    img = Image.new("RGB", (width, height), BG_COLOR)
    draw = ImageDraw.Draw(img)

    font_title = _load_font(22)
    font_header = _load_font(16)
    font_period = _load_font(15)
    font_course = _load_font(14)
    font_small = _load_font(12)

    conflict_cells = sum(1 for blk in blocks if blk.is_conflict)
    if subtitle.strip():
        resolved_subtitle = subtitle.strip()
    else:
        resolved_subtitle = f"共 {len(courses)} 門課"
        if conflict_cells:
            resolved_subtitle += f"  |  有 {conflict_cells} 個衝堂節次（紅底標示）"
        else:
            resolved_subtitle += "  |  無衝堂"

    draw.text((padding, padding), title, fill=TEXT_PRIMARY, font=font_title)
    draw.text(
        (padding, padding + 32),
        _truncate_text(draw, resolved_subtitle, font_small, width - padding * 2),
        fill=TEXT_MUTED,
        font=font_small,
    )

    # 為每門課分配固定顏色
    course_colors: dict[str, tuple[int, int, int]] = {}
    for raw_course in courses:
        course = normalize_course(raw_course)
        key = _course_identity(course)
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
    period_header = "節次"
    ph_w = draw.textlength(period_header, font=font_header)
    draw.text(
        (table_left + (time_col_width - ph_w) / 2, table_top + 12),
        period_header,
        fill=TEXT_PRIMARY,
        font=font_header,
    )

    day_to_col = {day: idx for idx, day in enumerate(days)}
    for col_idx, day in enumerate(days):
        x0 = table_left + time_col_width + col_idx * col_width
        draw.line([(x0, table_top), (x0, table_top + header_height)], fill=GRID_COLOR, width=1)
        label = DAY_LABELS[day]
        text_w = draw.textlength(label, font=font_header)
        draw.text((x0 + (col_width - text_w) / 2, table_top + 12), label, fill=TEXT_PRIMARY, font=font_header)

    # 先畫左側節次欄與空白格線
    for row_idx, period in enumerate(periods):
        y0 = table_top + header_height + row_idx * row_height
        y1 = y0 + row_height

        draw.rectangle(
            [table_left, y0, table_left + time_col_width, y1],
            fill=HEADER_BG,
            outline=GRID_COLOR,
        )
        draw.text((table_left + 16, y0 + 12), f"第 {period} 節", fill=TEXT_PRIMARY, font=font_period)
        draw.text((table_left + 18, y0 + 36), PERIOD_TIMES.get(period, ""), fill=TEXT_MUTED, font=font_small)

        for col_idx in range(len(days)):
            x0 = table_left + time_col_width + col_idx * col_width
            x1 = x0 + col_width
            draw.rectangle([x0, y0, x1, y1], fill=CELL_BG, outline=GRID_COLOR)

    # 再畫合併後的課程色塊與衝堂格
    inset = 5
    text_pad_x = 11
    for block in blocks:
        col_idx = day_to_col[block.day]
        x0 = table_left + time_col_width + col_idx * col_width
        x1 = x0 + col_width
        y0 = table_top + header_height + block.start_index * row_height
        y1 = y0 + block.length * row_height

        box = [x0 + inset, y0 + inset, x1 - inset, y1 - inset]
        inner_width = col_width - text_pad_x * 2

        if block.is_conflict:
            draw.rounded_rectangle(
                box,
                radius=9,
                fill=CONFLICT_BG,
                outline=CONFLICT_BORDER,
                width=2,
            )
            header_text = _truncate_text(
                draw,
                f"⚠ 衝堂 ({len(block.courses)}門)",
                font_small,
                inner_width,
            )
            draw.text((x0 + text_pad_x, y0 + 9), header_text, fill=(255, 240, 240), font=font_small)
            conflict_names = " / ".join(c["course_name"] for c in block.courses)
            for line_idx, line in enumerate(_wrap_text(draw, conflict_names, font_small, inner_width, max_lines=2)):
                draw.text((x0 + text_pad_x, y0 + 27 + line_idx * 16), line, fill=TEXT_PRIMARY, font=font_small)
            continue

        course = block.courses[0]
        key = _course_identity(course)
        is_required = bool(course.get("is_required", False))
        if is_required:
            fill_color = REQUIRED_PALETTE[abs(hash(key)) % len(REQUIRED_PALETTE)]
            border_color = REQUIRED_BORDER
            border_width = 2
        else:
            fill_color = course_colors.get(key, COURSE_PALETTE[0])
            border_color = _lighten_color(fill_color, 32)
            border_width = 1
        draw.rounded_rectangle(box, radius=10, fill=fill_color, outline=border_color, width=border_width)

        course_name = f"[必] {course['course_name']}" if is_required else course["course_name"]
        course_no = course["course_no"]
        room = course["room"]
        teacher = course["teacher"]
        is_wishlist = course["is_wishlist"]

        if block.length == 1:
            # 單節格：最多 2 行課名 + 底部 1 行（課號 / 教室）
            name_lines = _wrap_text(draw, course_name, font_course, inner_width, max_lines=2)
            for line_idx, line in enumerate(name_lines):
                draw.text((x0 + text_pad_x, y0 + 8 + line_idx * 17), line, fill=TEXT_PRIMARY, font=font_course)

            meta_parts: list[str] = []
            if course_no:
                meta_parts.append(course_no + (" ★" if is_wishlist else ""))
            elif is_wishlist:
                meta_parts.append("★ 願望清單")
            if room:
                meta_parts.append(room)
            meta_text = _truncate_text(draw, " · ".join(meta_parts), font_small, inner_width)
            if meta_text:
                draw.text((x0 + text_pad_x, y1 - 21), meta_text, fill=TEXT_SECONDARY, font=font_small)
        else:
            # 跨節次合併色塊：更寬裕的排版，依序顯示課名、課號、教室代碼（與教師）
            max_name_lines = 3 if block.length >= 2 else 2
            name_lines = _wrap_text(draw, course_name, font_course, inner_width, max_lines=max_name_lines)
            cur_y = y0 + 12
            for line in name_lines:
                draw.text((x0 + text_pad_x, cur_y), line, fill=TEXT_PRIMARY, font=font_course)
                cur_y += 19

            cur_y += 4
            detail_lines: list[str] = []
            if course_no:
                detail_lines.append(course_no + (" ★" if is_wishlist else ""))
            elif is_wishlist:
                detail_lines.append("★ 願望清單")
            if room:
                detail_lines.append(f"教室：{room}")
            if teacher:
                detail_lines.append(teacher)

            max_bottom_y = y1 - 22
            for detail in detail_lines:
                if cur_y > max_bottom_y:
                    break
                draw.text(
                    (x0 + text_pad_x, cur_y),
                    _truncate_text(draw, detail, font_small, inner_width),
                    fill=TEXT_SECONDARY,
                    font=font_small,
                )
                cur_y += 17

    # 底部顯示未定時間課程
    if unscheduled:
        footer_y = table_top + header_height + row_height * len(periods) + 12
        names = "、".join(
            f"{c['course_name']}({c['course_no']})" if c["course_no"] else c["course_name"]
            for c in unscheduled
        )
        footer_text = _truncate_text(draw, f"未定時間：{names}", font_small, width - padding * 2)
        draw.text((padding, footer_y), footer_text, fill=TEXT_MUTED, font=font_small)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf
