"""視覺化週課表 PNG 圖片生成器（2x HiDPI 柔和深色卡片風格，支援跨節次合併、漸層背景、圓角徽章與衝堂標示）。"""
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
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
    PIL_AVAILABLE = True
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFilter = None  # type: ignore[assignment]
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
DAY_SHORT_ZH = {
    "M": "週一",
    "T": "週二",
    "W": "週三",
    "R": "週四",
    "F": "週五",
    "S": "週六",
    "U": "週日",
}
DAY_SHORT_EN = {
    "M": "MON",
    "T": "TUE",
    "W": "WED",
    "R": "THU",
    "F": "FRI",
    "S": "SAT",
    "U": "SUN",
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

# 現代深色主題配色（Midnight Slate + Tinted Glass 卡片）
BG_TOP = (13, 18, 30)
BG_BOTTOM = (19, 25, 41)
SURFACE_BG = (22, 29, 46, 255)
SURFACE_BORDER = (44, 56, 82, 255)
HEADER_BG = (28, 37, 58, 255)
TIME_COL_BG = (24, 32, 50, 255)
CELL_BG = (20, 26, 42, 255)
CELL_ALT_BG = (22, 29, 46, 255)
NOON_ROW_BG = (27, 34, 52, 255)
GRID_H_COLOR = (39, 49, 72, 255)
GRID_V_COLOR = (34, 43, 64, 255)

TEXT_PRIMARY = (244, 247, 252, 255)
TEXT_SECONDARY = (203, 213, 232, 255)
TEXT_MUTED = (139, 152, 178, 255)

# 保留舊常數名稱以相容外部匯入
BG_COLOR = BG_TOP
GRID_COLOR = (39, 49, 72)
CONFLICT_BG = (84, 22, 34, 245)
CONFLICT_ACCENT = (255, 92, 114, 255)
CONFLICT_BORDER = (255, 107, 129, 220)
REQUIRED_BORDER = (245, 198, 92, 220)
REQUIRED_ACCENT = (248, 200, 86, 255)
REQUIRED_BADGE_BG = (66, 54, 24, 255)
REQUIRED_BADGE_TEXT = (254, 232, 162, 255)
WISHLIST_BADGE_BG = (58, 38, 86, 255)
WISHLIST_BADGE_TEXT = (233, 213, 255, 255)

# 每組色票：(卡片底色, 卡片漸層下緣色, 左側亮條與邊框主色)
REQUIRED_THEMES: list[tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = [
    ((34, 59, 98), (27, 46, 78), (248, 200, 86)),
    ((34, 70, 92), (25, 54, 74), (248, 200, 86)),
    ((49, 54, 102), (37, 41, 82), (248, 200, 86)),
    ((31, 74, 78), (23, 57, 62), (248, 200, 86)),
]

COURSE_THEMES: list[tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = [
    ((30, 74, 118), (23, 56, 94), (56, 189, 248)),   # Sky
    ((24, 84, 76), (18, 64, 60), (45, 212, 191)),    # Teal
    ((66, 48, 116), (50, 36, 92), (167, 139, 250)),  # Violet
    ((102, 62, 28), (78, 46, 20), (251, 146, 60)),   # Amber
    ((26, 78, 102), (19, 59, 80), (34, 211, 238)),   # Cyan
    ((94, 42, 82), (72, 31, 64), (244, 114, 182)),   # Pink
    ((46, 84, 44), (34, 65, 34), (74, 222, 128)),    # Emerald
    ((96, 46, 56), (74, 34, 44), (251, 113, 133)),   # Rose
]

COURSE_PALETTE = [t[0] for t in COURSE_THEMES]
REQUIRED_PALETTE = [t[0] for t in REQUIRED_THEMES]

# 奶油白（淺色）主題色票
LIGHT_REQUIRED_THEMES: list[tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = [
    ((254, 249, 235), (252, 241, 214), (217, 154, 38)),
    ((253, 246, 232), (249, 236, 208), (217, 154, 38)),
    ((255, 250, 238), (252, 242, 218), (217, 154, 38)),
    ((251, 247, 236), (246, 237, 214), (217, 154, 38)),
]

LIGHT_COURSE_THEMES: list[tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = [
    ((237, 247, 255), (222, 239, 254), (14, 165, 233)),   # Sky
    ((234, 251, 247), (214, 245, 237), (20, 184, 166)),   # Teal
    ((245, 240, 255), (233, 223, 254), (139, 92, 246)),   # Violet
    ((255, 246, 235), (254, 234, 210), (249, 115, 22)),   # Amber
    ((234, 250, 254), (213, 242, 250), (6, 182, 212)),    # Cyan
    ((253, 241, 248), (250, 224, 239), (236, 72, 153)),   # Pink
    ((238, 252, 242), (218, 247, 226), (34, 197, 94)),    # Emerald
    ((255, 241, 243), (254, 225, 230), (244, 63, 94)),    # Rose
]

THEME_PALETTES: dict[str, dict[str, Any]] = {
    "dark": {
        "bg_top": BG_TOP,
        "bg_bottom": BG_BOTTOM,
        "glow_left": (56, 130, 246, 28),
        "glow_right": (45, 212, 191, 20),
        "accent_bar_top": (56, 189, 248),
        "accent_bar_bottom": (129, 140, 248),
        "surface_bg": SURFACE_BG,
        "surface_border": SURFACE_BORDER,
        "header_bg": HEADER_BG,
        "time_col_bg": TIME_COL_BG,
        "cell_bg": CELL_BG,
        "cell_alt_bg": CELL_ALT_BG,
        "noon_row_bg": NOON_ROW_BG,
        "noon_text": (250, 214, 130, 255),
        "grid_h": GRID_H_COLOR,
        "grid_v": GRID_V_COLOR,
        "text_primary": TEXT_PRIMARY,
        "text_secondary": TEXT_SECONDARY,
        "text_muted": TEXT_MUTED,
        "day_en_weekday": (100, 152, 224, 255),
        "day_en_weekend": (244, 154, 174, 255),
        "legend_bg": (30, 41, 64, 220),
        "legend_border": (56, 70, 102, 180),
        "legend_elective_dot": (56, 189, 248, 255),
        "required_accent": REQUIRED_ACCENT,
        "required_border": REQUIRED_BORDER,
        "required_badge_bg": REQUIRED_BADGE_BG,
        "required_badge_text": REQUIRED_BADGE_TEXT,
        "required_badge_border": (245, 198, 92, 160),
        "wishlist_badge_bg": WISHLIST_BADGE_BG,
        "wishlist_badge_text": WISHLIST_BADGE_TEXT,
        "wishlist_badge_border": (192, 132, 252, 150),
        "room_pill_bg": (14, 20, 36, 255),
        "room_pill_text": TEXT_PRIMARY,
        "room_pill_border": (255, 255, 255, 55),
        "conflict_top": (102, 24, 38),
        "conflict_bottom": (72, 16, 28),
        "conflict_border": CONFLICT_BORDER,
        "conflict_accent": CONFLICT_ACCENT,
        "conflict_badge_bg": (124, 28, 46, 255),
        "conflict_badge_text": (255, 232, 236, 255),
        "conflict_badge_border": (255, 115, 134, 220),
        "footer_bg": (26, 34, 54, 220),
        "footer_badge_bg": (24, 54, 78, 255),
        "footer_badge_text": (186, 230, 253, 255),
        "footer_badge_border": (56, 189, 248, 170),
        "table_shadow": (2, 5, 14, 130),
        "card_shadow_rgb": (4, 7, 15),
        "card_shadow_alpha": 85,
        "card_highlight": (255, 255, 255, 28),
        "required_themes": REQUIRED_THEMES,
        "course_themes": COURSE_THEMES,
    },
    "light": {
        "bg_top": (250, 247, 241),
        "bg_bottom": (243, 237, 227),
        "glow_left": (251, 191, 36, 32),
        "glow_right": (56, 189, 248, 26),
        "accent_bar_top": (245, 158, 11),
        "accent_bar_bottom": (14, 165, 233),
        "surface_bg": (255, 255, 255, 255),
        "surface_border": (224, 215, 200, 255),
        "header_bg": (247, 242, 234, 255),
        "time_col_bg": (251, 248, 243, 255),
        "cell_bg": (255, 255, 255, 255),
        "cell_alt_bg": (252, 250, 246, 255),
        "noon_row_bg": (254, 248, 234, 255),
        "noon_text": (180, 112, 20, 255),
        "grid_h": (235, 228, 216, 255),
        "grid_v": (238, 232, 222, 255),
        "text_primary": (30, 41, 59, 255),
        "text_secondary": (71, 85, 105, 255),
        "text_muted": (124, 134, 150, 255),
        "day_en_weekday": (59, 130, 214, 255),
        "day_en_weekend": (219, 86, 116, 255),
        "legend_bg": (255, 253, 249, 245),
        "legend_border": (224, 215, 200, 255),
        "legend_elective_dot": (14, 165, 233, 255),
        "required_accent": (217, 154, 38, 255),
        "required_border": (228, 174, 68, 230),
        "required_badge_bg": (253, 236, 192, 255),
        "required_badge_text": (133, 77, 14, 255),
        "required_badge_border": (228, 174, 68, 210),
        "wishlist_badge_bg": (237, 225, 254, 255),
        "wishlist_badge_text": (107, 33, 168, 255),
        "wishlist_badge_border": (192, 132, 252, 200),
        "room_pill_bg": (255, 255, 255, 255),
        "room_pill_text": (30, 41, 59, 255),
        "room_pill_border": (203, 213, 225, 230),
        "conflict_top": (254, 235, 238),
        "conflict_bottom": (252, 218, 224),
        "conflict_border": (244, 63, 94, 220),
        "conflict_accent": (225, 29, 72, 255),
        "conflict_badge_bg": (254, 205, 211, 255),
        "conflict_badge_text": (159, 18, 57, 255),
        "conflict_badge_border": (244, 63, 94, 200),
        "footer_bg": (255, 253, 249, 245),
        "footer_badge_bg": (224, 242, 254, 255),
        "footer_badge_text": (7, 89, 133, 255),
        "footer_badge_border": (125, 211, 252, 210),
        "table_shadow": (148, 134, 112, 42),
        "card_shadow_rgb": (148, 134, 112),
        "card_shadow_alpha": 32,
        "card_highlight": (255, 255, 255, 160),
        "required_themes": LIGHT_REQUIRED_THEMES,
        "course_themes": LIGHT_COURSE_THEMES,
    },
}


def _light_variant(overrides: dict[str, Any]) -> dict[str, Any]:
    """以奶油白為基底衍生淺色主題（未覆寫的鍵沿用奶油白）。"""
    palette = dict(THEME_PALETTES["light"])
    palette.update(overrides)
    return palette


# 極簡黑白：白底灰格、黑字，必修以黑框區分
THEME_PALETTES["mono"] = _light_variant({
    "bg_top": (250, 250, 250), "bg_bottom": (242, 242, 242),
    "glow_left": (0, 0, 0, 0), "glow_right": (0, 0, 0, 0),
    "accent_bar_top": (30, 30, 30), "accent_bar_bottom": (30, 30, 30),
    "surface_bg": (255, 255, 255, 255), "surface_border": (220, 220, 220, 255),
    "header_bg": (245, 245, 245, 255), "time_col_bg": (248, 248, 248, 255),
    "cell_bg": (255, 255, 255, 255), "cell_alt_bg": (250, 250, 250, 255),
    "noon_row_bg": (240, 240, 240, 255), "noon_text": (90, 90, 90, 255),
    "grid_h": (232, 232, 232, 255), "grid_v": (232, 232, 232, 255),
    "text_primary": (25, 25, 25, 255), "text_secondary": (90, 90, 90, 255),
    "text_muted": (150, 150, 150, 255),
    "day_en_weekday": (120, 120, 120, 255), "day_en_weekend": (180, 120, 120, 255),
    "legend_bg": (255, 255, 255, 230), "legend_border": (220, 220, 220, 255),
    "legend_elective_dot": (30, 30, 30, 255),
    "required_accent": (30, 30, 30, 255), "required_border": (30, 30, 30, 255),
    "required_badge_bg": (240, 240, 240, 255), "required_badge_text": (30, 30, 30, 255),
    "required_badge_border": (160, 160, 160, 255),
    "required_themes": [((245, 245, 245), (238, 238, 238), (30, 30, 30))] * 4,
    "course_themes": [((255, 255, 255), (250, 250, 250), (160, 160, 160))] * 8,
})

# 莫蘭迪：低飽和灰綠、奶茶、霧紫
THEME_PALETTES["morandi"] = _light_variant({
    "bg_top": (238, 234, 228), "bg_bottom": (230, 224, 216),
    "glow_left": (168, 181, 162, 40), "glow_right": (196, 164, 152, 40),
    "accent_bar_top": (143, 160, 141), "accent_bar_bottom": (178, 154, 140),
    "surface_bg": (246, 242, 236, 255), "surface_border": (216, 208, 196, 255),
    "header_bg": (240, 235, 227, 255), "time_col_bg": (242, 238, 231, 255),
    "cell_bg": (248, 245, 240, 255), "cell_alt_bg": (244, 240, 233, 255),
    "noon_row_bg": (236, 228, 216, 255), "noon_text": (150, 124, 96, 255),
    "grid_h": (224, 216, 204, 255), "grid_v": (224, 216, 204, 255),
    "text_primary": (74, 68, 60, 255), "text_secondary": (120, 112, 100, 255),
    "text_muted": (164, 154, 140, 255),
    "day_en_weekday": (130, 146, 128, 255), "day_en_weekend": (188, 140, 130, 255),
    "legend_bg": (246, 242, 236, 230), "legend_border": (216, 208, 196, 255),
    "legend_elective_dot": (143, 160, 141, 255),
    "required_accent": (178, 154, 140, 255), "required_border": (178, 154, 140, 255),
    "required_themes": [((240, 232, 222), (234, 224, 210), (178, 154, 140))] * 4,
    "course_themes": [
        ((226, 232, 222), (216, 224, 212), (143, 160, 141)),
        ((232, 224, 218), (224, 212, 202), (178, 154, 140)),
        ((222, 228, 234), (210, 218, 228), (130, 150, 168)),
        ((236, 228, 220), (228, 216, 204), (190, 158, 120)),
        ((228, 222, 232), (218, 210, 224), (156, 142, 176)),
        ((234, 222, 224), (226, 210, 214), (188, 140, 150)),
        ((224, 232, 228), (212, 224, 218), (128, 164, 150)),
        ((232, 230, 220), (224, 220, 206), (168, 160, 128)),
    ],
})

# 櫻花粉：粉色系底、糖果色卡片
THEME_PALETTES["sakura"] = _light_variant({
    "bg_top": (255, 240, 245), "bg_bottom": (255, 228, 238),
    "glow_left": (255, 182, 213, 60), "glow_right": (255, 205, 225, 60),
    "accent_bar_top": (244, 114, 182), "accent_bar_bottom": (251, 113, 133),
    "surface_bg": (255, 248, 251, 255), "surface_border": (252, 214, 228, 255),
    "header_bg": (255, 238, 246, 255), "time_col_bg": (255, 242, 248, 255),
    "cell_bg": (255, 251, 253, 255), "cell_alt_bg": (255, 244, 249, 255),
    "noon_row_bg": (255, 232, 242, 255), "noon_text": (219, 112, 147, 255),
    "grid_h": (252, 222, 234, 255), "grid_v": (252, 222, 234, 255),
    "text_primary": (90, 50, 66, 255), "text_secondary": (150, 100, 120, 255),
    "text_muted": (196, 150, 168, 255),
    "day_en_weekday": (236, 120, 170, 255), "day_en_weekend": (244, 90, 130, 255),
    "legend_bg": (255, 248, 251, 230), "legend_border": (252, 214, 228, 255),
    "legend_elective_dot": (244, 114, 182, 255),
    "required_accent": (225, 29, 120, 255), "required_border": (225, 29, 120, 255),
    "required_themes": [((255, 228, 240), (255, 214, 232), (225, 29, 120))] * 4,
    "course_themes": [
        ((255, 236, 244), (255, 224, 238), (244, 114, 182)),
        ((255, 240, 230), (255, 230, 214), (251, 146, 60)),
        ((240, 248, 255), (226, 240, 255), (96, 165, 250)),
        ((242, 255, 244), (228, 252, 234), (74, 222, 128)),
        ((248, 240, 255), (238, 226, 255), (167, 139, 250)),
        ((255, 252, 230), (255, 246, 206), (250, 204, 21)),
        ((230, 255, 252), (214, 252, 246), (45, 212, 191)),
        ((255, 236, 236), (255, 222, 222), (248, 113, 113)),
    ],
})

# 主題切換順序（/設定 按鈕依序循環）與別名
TIMETABLE_THEMES: tuple[str, ...] = ("dark", "light", "mono", "morandi", "sakura")
_THEME_ALIASES = {
    "dark": "dark", "midnight": "dark", "深色": "dark", "暗色": "dark",
    "light": "light", "cream": "light", "淺色": "light", "亮色": "light",
    "奶油白": "light", "米白": "light",
    "mono": "mono", "minimal": "mono", "極簡": "mono", "黑白": "mono",
    "morandi": "morandi", "莫蘭迪": "morandi",
    "sakura": "sakura", "櫻花": "sakura", "櫻花粉": "sakura", "粉色": "sakura",
}


def normalize_timetable_theme(value: str | None) -> str | None:
    """將主題名稱／別名正規化為主題鍵；無法辨識時回傳 None。"""
    norm = str(value or "").strip().lower()
    return _THEME_ALIASES.get(norm)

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
    # Android / Termux 系統內建 CJK 字型
    "/system/fonts/NotoSansCJK-Regular.ttc",
    "/system/fonts/NotoSerifCJK-Regular.ttc",
    "/system/fonts/DroidSansFallbackBBK.ttf",
    "/system/fonts/DroidSansFallback.ttf",
]

BOLD_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msjhbd.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    "/mnt/c/Windows/Fonts/msjhbd.ttc",
    "/mnt/c/Windows/Fonts/msyhbd.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKtc-Bold.otf",
    "/usr/share/fonts/truetype/noto/NotoSansTC-Bold.ttf",
    "/system/fonts/DroidSansBoldBBK.ttf",
    "/system/fonts/NotoSansCJK-Bold.ttc",
    "/system/fonts/NotoSansCJK-Regular.ttc",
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


def _find_bold_cjk_font_path(regular_path: str | None) -> str | None:
    if not regular_path:
        return None
    for font_path in BOLD_FONT_CANDIDATES:
        if Path(font_path).exists():
            return font_path
    return regular_path


def get_font_status() -> dict[str, Any]:
    """回傳目前中文字型偵測狀態與缺字警告，供啟動健康檢查或測試使用。"""
    font_path = _find_cjk_font_path()
    return {
        "found": bool(font_path),
        "path": font_path,
        "warning": "" if font_path else MISSING_CJK_FONT_WARNING,
    }


def _load_font(size: int, *, bold: bool = False):
    global _MISSING_FONT_WARNED
    regular_path = _find_cjk_font_path()
    font_path = _find_bold_cjk_font_path(regular_path) if bold else regular_path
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


def _mix_rgb(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return (
        int(c1[0] + (c2[0] - c1[0]) * t),
        int(c1[1] + (c2[1] - c1[1]) * t),
        int(c1[2] + (c2[2] - c1[2]) * t),
    )


def _make_background(width: int, height: int, palette: dict[str, Any]) -> Image.Image:
    """建立帶有柔和漸層與角落微光的畫布背景（純 Pillow 高速生成）。"""
    grad = Image.new("RGBA", (1, 64))
    for y in range(64):
        t = y / 63.0
        r, g, b = _mix_rgb(palette["bg_top"], palette["bg_bottom"], t)
        grad.putpixel((0, y), (r, g, b, 255))
    bg = grad.resize((width, height), Image.Resampling.BICUBIC)

    # 角落微弱氛圍光暈
    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.ellipse(
        [-int(width * 0.12), -int(height * 0.18), int(width * 0.42), int(height * 0.34)],
        fill=palette["glow_left"],
    )
    gdraw.ellipse(
        [int(width * 0.68), -int(height * 0.14), int(width * 1.12), int(height * 0.32)],
        fill=palette["glow_right"],
    )
    glow = glow.filter(ImageFilter.GaussianBlur(radius=max(40, width // 14)))
    return Image.alpha_composite(bg, glow)


def _draw_rounded_card_gradient(
    base_img: Image.Image,
    box: tuple[int, int, int, int],
    *,
    radius: int,
    top_color: tuple[int, int, int],
    bottom_color: tuple[int, int, int],
    border_color: tuple[int, int, int, int],
    border_width: int,
    accent_color: tuple[int, int, int] | None = None,
    accent_width: int = 0,
    shadow_rgb: tuple[int, int, int] = (4, 7, 15),
    shadow_alpha: int = 80,
    shadow_blur: int = 12,
    shadow_offset_y: int = 5,
    highlight_color: tuple[int, int, int, int] = (255, 255, 255, 28),
    card_alpha: int = 248,
) -> None:
    """在 RGBA 畫布上繪製帶柔和陰影、垂直漸層、微邊框與左側色條的現代卡片。"""
    x0, y0, x1, y1 = box
    w = max(1, x1 - x0)
    h = max(1, y1 - y0)

    # 1. 柔和陰影
    if shadow_alpha > 0 and shadow_blur > 0:
        pad = shadow_blur * 2 + abs(shadow_offset_y) + 4
        sh = Image.new("RGBA", (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
        sdraw = ImageDraw.Draw(sh)
        sdraw.rounded_rectangle(
            [pad, pad + shadow_offset_y, pad + w, pad + h + shadow_offset_y],
            radius=radius,
            fill=(*shadow_rgb, shadow_alpha),
        )
        sh = sh.filter(ImageFilter.GaussianBlur(radius=shadow_blur))
        base_img.alpha_composite(sh, (x0 - pad, y0 - pad))

    # 2. 垂直漸層填充（裁切至圓角遮罩）
    grad = Image.new("RGBA", (1, 32))
    for i in range(32):
        r, g, b = _mix_rgb(top_color, bottom_color, i / 31.0)
        grad.putpixel((0, i), (r, g, b, card_alpha))
    card = grad.resize((w, h), Image.Resampling.BICUBIC)

    # 頂部細微高光
    cdraw = ImageDraw.Draw(card)
    cdraw.line([(radius, 1), (w - radius, 1)], fill=highlight_color, width=max(1, border_width))

    mask = Image.new("L", (w, h), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle([0, 0, w - 1, h - 1], radius=radius, fill=card_alpha)
    card.putalpha(mask)

    # 3. 左側垂直亮條（裁切在圓角內側）
    if accent_color is not None and accent_width > 0:
        bar_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        bdraw = ImageDraw.Draw(bar_layer)
        bdraw.rounded_rectangle(
            [0, 0, accent_width, h - 1],
            radius=max(2, accent_width // 2),
            fill=(*accent_color, 255),
        )
        bar_layer.putalpha(
            Image.composite(bar_layer.getchannel("A"), Image.new("L", (w, h), 0), mask)
        )
        card = Image.alpha_composite(card, bar_layer)

    # 4. 卡片外框線
    cdraw = ImageDraw.Draw(card)
    cdraw.rounded_rectangle(
        [0, 0, w - 1, h - 1],
        radius=radius,
        outline=border_color,
        width=border_width,
    )
    base_img.alpha_composite(card, (x0, y0))


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font,
    *,
    bg_color: tuple[int, int, int, int],
    text_color: tuple[int, int, int, int],
    border_color: tuple[int, int, int, int] | None = None,
    pad_x: int = 12,
    pad_y: int = 4,
    dot_color: tuple[int, int, int, int] | None = None,
    dot_radius: int = 5,
) -> tuple[int, int]:
    """繪製圓角膠囊標籤，回傳 (width, height)。"""
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    dot_extra = (dot_radius * 2 + pad_x // 2) if dot_color else 0
    w = int(tw + pad_x * 2 + dot_extra)
    h = int(th + pad_y * 2 + 2)
    radius = h // 2
    draw.rounded_rectangle(
        [x, y, x + w, y + h],
        radius=radius,
        fill=bg_color,
        outline=border_color,
        width=1 if border_color else 0,
    )
    tx = x + pad_x
    if dot_color:
        cx = x + pad_x + dot_radius
        cy = y + h // 2
        draw.ellipse(
            [cx - dot_radius, cy - dot_radius, cx + dot_radius, cy + dot_radius],
            fill=dot_color,
        )
        tx = cx + dot_radius + pad_x // 2
    ty = y + (h - th) // 2 - bbox[1]
    draw.text((tx, ty), text, fill=text_color, font=font)
    return w, h


def _draw_warning_badge(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font,
    *,
    scale: int,
    bg_color: tuple[int, int, int, int] = (124, 28, 46, 255),
    text_color: tuple[int, int, int, int] = (255, 232, 236, 255),
    border_color: tuple[int, int, int, int] = (255, 115, 134, 220),
    icon_color: tuple[int, int, int, int] = (255, 92, 114, 255),
) -> tuple[int, int]:
    """繪製衝堂向量警示圓點（避免缺字方塊）＋圓角標籤。"""
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    pad_x = 8 * scale
    pad_y = 3 * scale
    icon_r = max(5 * scale, th // 2)
    gap = 5 * scale
    w = int(pad_x * 2 + icon_r * 2 + gap + tw)
    h = int(max(th, icon_r * 2) + pad_y * 2)
    draw.rounded_rectangle(
        [x, y, x + w, y + h],
        radius=h // 2,
        fill=bg_color,
        outline=border_color,
        width=max(1, scale),
    )
    cx = x + pad_x + icon_r
    cy = y + h // 2
    draw.ellipse([cx - icon_r, cy - icon_r, cx + icon_r, cy + icon_r], fill=icon_color)
    # 向量驚嘆號「!」
    bar_w = max(2, int(1.6 * scale))
    draw.rectangle(
        [cx - bar_w // 2, cy - int(icon_r * 0.55), cx + bar_w // 2, cy + int(icon_r * 0.12)],
        fill=(255, 255, 255, 255),
    )
    dot_r = max(1, int(1.1 * scale))
    draw.ellipse(
        [cx - dot_r, cy + int(icon_r * 0.34) - dot_r, cx + dot_r, cy + int(icon_r * 0.34) + dot_r],
        fill=(255, 255, 255, 255),
    )
    tx = cx + icon_r + gap
    ty = y + (h - th) // 2 - bbox[1]
    draw.text((tx, ty), text, fill=text_color, font=font)
    return w, h


def build_timetable_layout(
    courses: list[dict[str, Any]],
    *,
    include_saturday: bool | None = None,
) -> tuple[list[str], list[str], list[TimetableBlock], list[dict[str, Any]]]:
    """
    將課程清單整理為課表欄位、節次與合併後的繪製區塊。

    回傳：(days, periods, blocks, unscheduled)
    - days: 顯示星期清單（預設 M–F，有週六課或 include_saturday=True 時包含 S，有週日課包含 U）
    - periods: 顯示節次清單（預設 1–10＋A–C 夜間節次，有 0 節或 D 節自動延伸）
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

    # A–C 夜間節次固定顯示（使用者反映看不到 ABC 節），D 有課才延伸
    max_evening_idx = 2
    for idx, evening_p in enumerate(EVENING_PERIODS):
        if evening_p in used_periods:
            max_evening_idx = max(max_evening_idx, idx)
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


# ---------------------------------------------------------------------------
# 使用者自訂背景圖：依 user_id 存放在本機 data/timetable_backgrounds/
# ---------------------------------------------------------------------------

BACKGROUND_MAX_BYTES = 8 * 1024 * 1024
BACKGROUND_MAX_DIMENSION = 1920
_BACKGROUND_FORMATS = {"PNG", "JPEG", "WEBP"}


def _background_dir() -> Path:
    override = os.getenv("TIMETABLE_BG_DIR", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parent / "data" / "timetable_backgrounds"


def background_image_path(user_id: int | str) -> Path:
    safe = "".join(ch for ch in str(user_id) if ch.isdigit())
    return _background_dir() / f"{safe or 'unknown'}.jpg"


def has_background_image(user_id: int | str) -> bool:
    return background_image_path(user_id).is_file()


def validate_background_image(data: bytes) -> bool:
    """只驗證背景圖格式與大小（PNG/JPG/WebP、8MB 內），不寫入檔案。"""
    if not PIL_AVAILABLE or not data or len(data) > BACKGROUND_MAX_BYTES:
        return False
    try:
        with Image.open(io.BytesIO(data)) as img:
            if (img.format or "").upper() not in _BACKGROUND_FORMATS:
                return False
            img.verify()
        return True
    except Exception:
        return False


def save_background_image(user_id: int | str, data: bytes) -> bool:
    """驗證並儲存使用者背景圖（PNG/JPG/WebP、8MB 內，自動縮至 1920px 存 JPEG）。"""
    if not validate_background_image(data):
        return False
    try:
        with Image.open(io.BytesIO(data)) as img:
            img = img.convert("RGB")
            img.thumbnail(
                (BACKGROUND_MAX_DIMENSION, BACKGROUND_MAX_DIMENSION),
                Image.Resampling.LANCZOS,
            )
            path = background_image_path(user_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp.jpg")
            img.save(tmp, format="JPEG", quality=88)
            tmp.replace(path)
        return True
    except Exception:
        logger.exception("儲存課表背景圖失敗（user_id=%s）", user_id)
        return False


def load_background_image(user_id: int | str) -> bytes | None:
    path = background_image_path(user_id)
    try:
        return path.read_bytes() if path.is_file() else None
    except Exception:
        logger.exception("讀取課表背景圖失敗（user_id=%s）", user_id)
        return None


def remove_background_image(user_id: int | str) -> bool:
    path = background_image_path(user_id)
    try:
        if path.is_file():
            path.unlink()
            return True
        return False
    except Exception:
        logger.exception("移除課表背景圖失敗（user_id=%s）", user_id)
        return False


def _make_photo_background(
    width: int, height: int, palette: dict[str, Any], data: bytes
) -> Image.Image | None:
    """將使用者圖片 cover 裁切填滿畫布，輕微模糊並疊主題色遮罩保可讀性。"""
    try:
        with Image.open(io.BytesIO(data)) as src:
            img = src.convert("RGB")
        scale = max(width / img.width, height / img.height)
        resized = img.resize(
            (max(width, int(img.width * scale)), max(height, int(img.height * scale))),
            Image.Resampling.LANCZOS,
        )
        left = (resized.width - width) // 2
        # 直式圖裁切偏上，保留人物臉部等上方主體
        top = int((resized.height - height) * 0.22)
        cropped = resized.crop((left, top, left + width, top + height))
        cropped = cropped.filter(ImageFilter.GaussianBlur(radius=2))
        overlay_color = palette["bg_top"][:3]
        # 依圖片與主題的明暗差距自動調整遮罩：差距越大遮罩越濃，保文字可讀
        small = cropped.resize((32, 32)).convert("L")
        img_lum = sum(small.getdata()) / (32 * 32)
        bg_lum = 0.299 * overlay_color[0] + 0.587 * overlay_color[1] + 0.114 * overlay_color[2]
        overlay_alpha = int(min(125, 45 + abs(img_lum - bg_lum) * 0.45))
        overlay = Image.new("RGBA", (width, height), (*overlay_color, overlay_alpha))
        return Image.alpha_composite(cropped.convert("RGBA"), overlay)
    except Exception:
        logger.exception("課表背景圖處理失敗，回退主題背景")
        return None


def _render_plain_class_timetable(
    courses: list[dict[str, Any]],
    *,
    title: str,
    subtitle: str,
    include_saturday: bool | None = None,
) -> io.BytesIO:
    """班級課表專用表格：毛玻璃底（柔和漸層色暈＋半透明白）、細格線、純文字，不套主題卡片風。

    必修以粗體＋[必] 標示，選修以一般字體＋[選] 標示；同節次多門課分行列出。
    """
    days, periods, _blocks, unscheduled = build_timetable_layout(
        courses,
        include_saturday=include_saturday,
    )
    grid: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for raw_course in courses:
        course = normalize_course(raw_course)
        for day, period in parse_time_slots(course["node"]):
            if day in DAY_LABELS and period in PERIOD_ORDER:
                grid.setdefault((day, period), []).append(course)
    for entries in grid.values():
        entries.sort(key=lambda c: (not c.get("is_required", False), c.get("course_name", "")))

    S = 2
    padding = 24 * S
    header_h = 56 * S
    table_header_h = 34 * S
    time_col_w = 72 * S
    col_w = 196 * S
    row_h = 64 * S
    footer_h = (30 * S) if unscheduled else (12 * S)

    table_w = time_col_w + col_w * len(days)
    table_h = table_header_h + row_h * len(periods)
    width = padding * 2 + table_w
    height = padding * 2 + header_h + table_h + footer_h

    # 毛玻璃底：柔和漸層＋模糊色暈，表格區再疊半透明白
    img = Image.new("RGBA", (width, height), (255, 255, 255, 255))
    grad = Image.new("RGBA", (1, 64))
    for y in range(64):
        r, g, b = _mix_rgb((219, 234, 254), (243, 232, 255), y / 63.0)
        grad.putpixel((0, y), (r, g, b, 255))
    img = grad.resize((width, height), Image.Resampling.BICUBIC).convert("RGBA")
    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.ellipse([-width * 0.15, -height * 0.12, width * 0.45, height * 0.35], fill=(96, 165, 250, 110))
    gdraw.ellipse([width * 0.55, -height * 0.08, width * 1.15, height * 0.42], fill=(244, 114, 182, 80))
    gdraw.ellipse([width * 0.25, height * 0.62, width * 0.85, height * 1.12], fill=(52, 211, 153, 70))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=70 * S))
    img.alpha_composite(glow)
    draw = ImageDraw.Draw(img, "RGBA")

    font_title = _load_font(20 * S, bold=True)
    font_subtitle = _load_font(12 * S, bold=False)
    font_header = _load_font(14 * S, bold=True)
    font_period = _load_font(14 * S, bold=True)
    font_time = _load_font(10 * S, bold=False)
    font_course = _load_font(13 * S, bold=False)
    font_course_bold = _load_font(13 * S, bold=True)
    font_teacher = _load_font(11 * S, bold=False)

    black = (30, 41, 59, 255)
    gray = (100, 116, 139, 255)
    grid_color = (100, 116, 139, 150)
    header_bg = (255, 255, 255, 110)

    draw.text((padding, padding), _truncate_text(draw, title, font_title, table_w), fill=black, font=font_title)
    subtitle_text = subtitle.strip()
    legend_text = "[必] 必修（粗體）　[選] 選修"
    if subtitle_text:
        draw.text((padding, padding + 30 * S), subtitle_text, fill=gray, font=font_subtitle)
    legend_w = draw.textlength(legend_text, font=font_subtitle)
    draw.text(
        (padding + table_w - legend_w, padding + 30 * S),
        legend_text,
        fill=gray,
        font=font_subtitle,
    )

    table_left = padding
    table_top = padding + header_h
    table_right = table_left + table_w
    table_bottom = table_top + table_h

    # 表格區毛玻璃：模糊底圖＋半透明白覆蓋
    frost = img.crop((table_left, table_top, table_right, table_bottom)).filter(
        ImageFilter.GaussianBlur(radius=14 * S)
    )
    frost.alpha_composite(Image.new("RGBA", frost.size, (255, 255, 255, 155)))
    img.paste(frost, (table_left, table_top))
    draw = ImageDraw.Draw(img, "RGBA")

    # 表頭
    draw.rectangle([table_left, table_top, table_right, table_top + table_header_h], fill=header_bg)
    draw.text(
        (table_left + 10 * S, table_top + 8 * S),
        "節次",
        fill=black,
        font=font_header,
    )
    for col_idx, day in enumerate(days):
        x0 = table_left + time_col_w + col_idx * col_w
        label = DAY_SHORT_ZH[day]
        label_w = draw.textlength(label, font=font_header)
        draw.text(
            (x0 + (col_w - label_w) / 2, table_top + 8 * S),
            label,
            fill=black,
            font=font_header,
        )

    # 內容格
    for row_idx, period in enumerate(periods):
        y0 = table_top + table_header_h + row_idx * row_h
        period_label = f"第{period}節"
        label_w = draw.textlength(period_label, font=font_period)
        draw.text(
            (table_left + (time_col_w - label_w) / 2, y0 + 12 * S),
            period_label,
            fill=black,
            font=font_period,
        )
        time_label = PERIOD_TIMES.get(period, "")
        if time_label:
            time_w = draw.textlength(time_label, font=font_time)
            draw.text(
                (table_left + (time_col_w - time_w) / 2, y0 + 34 * S),
                time_label,
                fill=gray,
                font=font_time,
            )
        for col_idx, day in enumerate(days):
            x0 = table_left + time_col_w + col_idx * col_w
            entries = grid.get((day, period), [])
            max_rows = 3
            shown = entries[:max_rows] if len(entries) <= max_rows else entries[: max_rows - 1]
            two_line = len(entries) <= 2
            for line_idx, course in enumerate(shown):
                is_required = bool(course.get("is_required", False))
                prefix = "[必] " if is_required else "[選] "
                font = font_course_bold if is_required else font_course
                teacher = (course.get("teacher") or "").strip()
                if two_line:
                    line_y = y0 + 4 * S + line_idx * 29 * S
                    draw.text(
                        (x0 + 8 * S, line_y),
                        _truncate_text(draw, prefix + course["course_name"], font, col_w - 16 * S),
                        fill=black if is_required else (71, 85, 105, 255),
                        font=font,
                    )
                    if teacher:
                        draw.text(
                            (x0 + 8 * S, line_y + 15 * S),
                            _truncate_text(draw, teacher, font_teacher, col_w - 16 * S),
                            fill=gray,
                            font=font_teacher,
                        )
                else:
                    label = prefix + course["course_name"] + (f"・{teacher}" if teacher else "")
                    draw.text(
                        (x0 + 8 * S, y0 + 6 * S + line_idx * 18 * S),
                        _truncate_text(draw, label, font, col_w - 16 * S),
                        fill=black if is_required else (71, 85, 105, 255),
                        font=font,
                    )
            if len(entries) > max_rows:
                draw.text(
                    (x0 + 8 * S, y0 + 6 * S + (max_rows - 1) * 18 * S),
                    f"＋{len(entries) - (max_rows - 1)} 門…",
                    fill=gray,
                    font=font_course,
                )

    # 格線
    vertical_xs = [table_left, table_left + time_col_w]
    vertical_xs += [table_left + time_col_w + i * col_w for i in range(1, len(days))]
    vertical_xs.append(table_right)
    for x in vertical_xs:
        draw.line([(x, table_top), (x, table_bottom)], fill=grid_color, width=S)
    for row_idx in range(len(periods) + 2):
        y = table_top + (0 if row_idx == 0 else table_header_h + (row_idx - 1) * row_h)
        if row_idx == len(periods) + 1:
            y = table_bottom
        draw.line([(table_left, y), (table_right, y)], fill=grid_color, width=S)
    draw.rectangle([table_left, table_top, table_right, table_bottom], outline=(100, 116, 139, 200), width=S)

    if unscheduled:
        names = "、".join(
            f"{c['course_name']} ({c['course_no']})" if c["course_no"] else c["course_name"]
            for c in unscheduled
        )
        draw.text(
            (padding, table_bottom + 8 * S),
            _truncate_text(draw, f"未定時間：{names}", font_subtitle, table_w),
            fill=gray,
            font=font_subtitle,
        )

    out_w = int(width * 0.75)
    out_h = int(height * 0.75)
    final_img = img.convert("RGB").resize((out_w, out_h), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    final_img.save(buf, format="PNG", optimize=True)
    buf.seek(0)
    return buf


def render_weekly_timetable(
    courses: list[dict[str, Any]],
    *,
    title: str = "個人週課表",
    subtitle: str = "",
    include_saturday: bool | None = None,
    theme: str = "dark",
    background_image: bytes | None = None,
    class_schedule: bool = False,
) -> io.BytesIO:
    """
    產生高解析度現代卡片風格週課表 PNG，回傳已 seek(0) 的 io.BytesIO，
    可直接傳入 discord.File(buf, filename="timetable.png")。
    theme 支援 "dark"（深色 Midnight）、"light"（奶油白）、"mono"（極簡黑白）、
    "morandi"（莫蘭迪）與 "sakura"（櫻花粉）；無法辨識時回退深色。
    background_image 為使用者上傳的背景圖 bytes，會裁切填滿並疊遮罩保可讀性。
    class_schedule=True 為班級課表模式：改用毛玻璃表格（不套主題與背景圖），
    同節次多門課（必修＋互斥選修）分行列出，不標紅色衝堂。
    """
    if not PIL_AVAILABLE:
        raise RuntimeError("Pillow 未安裝，無法產生週課表 PNG 圖片。")

    if class_schedule:
        return _render_plain_class_timetable(
            courses,
            title=title,
            subtitle=subtitle,
            include_saturday=include_saturday,
        )

    theme_key = normalize_timetable_theme(theme) or "dark"
    pal = THEME_PALETTES[theme_key]
    if background_image:
        # 有背景圖時改用半透明毛玻璃：表格底板與課程卡片透出背景，文字融入畫面
        pal = dict(pal)
        for key, alpha in (
            ("surface_bg", 38),
            ("header_bg", 48),
            ("time_col_bg", 48),
            ("cell_bg", 22),
            ("cell_alt_bg", 14),
            ("noon_row_bg", 34),
            ("legend_bg", 110),
            ("footer_bg", 40),
        ):
            color = pal.get(key)
            if isinstance(color, tuple) and len(color) == 4:
                pal[key] = (*color[:3], alpha)
        # 線條保持清楚：格線與外框提高不透明度
        for key in ("grid_h", "grid_v", "surface_border"):
            color = pal.get(key)
            if isinstance(color, tuple) and len(color) == 4:
                pal[key] = (*color[:3], max(color[3], 170))
        pal["card_alpha"] = 72
        pal["card_shadow_alpha"] = 0
        shadow = pal.get("table_shadow")
        if isinstance(shadow, tuple) and len(shadow) == 4:
            pal["table_shadow"] = (*shadow[:3], 0)

    days, periods, blocks, unscheduled = build_timetable_layout(
        courses,
        include_saturday=include_saturday,
    )

    # 2x 超取樣繪製，最後以 LANCZOS 縮放至 1.5x 呈現銳利抗鋸齒 Retina 畫質
    S = 2
    padding = 32 * S
    header_bar_h = 74 * S
    table_header_h = 52 * S
    time_col_w = 104 * S
    col_w = 204 * S
    row_h = 76 * S
    footer_h = (68 * S) if unscheduled else (30 * S)
    table_radius = 18 * S

    table_w = time_col_w + col_w * len(days)
    table_h = table_header_h + row_h * len(periods)
    width = padding * 2 + table_w
    height = padding * 2 + header_bar_h + table_h + footer_h

    img = None
    if background_image:
        img = _make_photo_background(width, height, pal, background_image)
    if img is None:
        img = _make_background(width, height, pal)
    draw = ImageDraw.Draw(img, "RGBA")

    font_title = _load_font(25 * S, bold=True)
    font_subtitle = _load_font(13 * S, bold=False)
    font_day_zh = _load_font(16 * S, bold=True)
    font_day_en = _load_font(11 * S, bold=True)
    font_period = _load_font(15 * S, bold=True)
    font_time = _load_font(11 * S, bold=False)
    font_course_bold = _load_font(15 * S, bold=True)
    font_meta = _load_font(12 * S, bold=False)
    font_badge = _load_font(11 * S, bold=True)

    # --- 1. 頂部標題列 + 左側漸層飾條 + 右上角圖例膠囊 ---
    accent_bar_x = padding
    accent_bar_y = padding + 4 * S
    accent_bar_h = 46 * S
    bar_grad = Image.new("RGBA", (5 * S, accent_bar_h))
    for y in range(accent_bar_h):
        r, g, b = _mix_rgb(pal["accent_bar_top"], pal["accent_bar_bottom"], y / max(1, accent_bar_h - 1))
        for x in range(5 * S):
            bar_grad.putpixel((x, y), (r, g, b, 255))
    bar_mask = Image.new("L", (5 * S, accent_bar_h), 0)
    ImageDraw.Draw(bar_mask).rounded_rectangle([0, 0, 5 * S - 1, accent_bar_h - 1], radius=3 * S, fill=255)
    bar_grad.putalpha(bar_mask)
    img.alpha_composite(bar_grad, (accent_bar_x, accent_bar_y))

    conflict_cells = sum(1 for blk in blocks if blk.is_conflict)
    if subtitle.strip():
        resolved_subtitle = subtitle.strip()
    else:
        resolved_subtitle = f"共 {len(courses)} 門課"
        resolved_subtitle += f"  ·  {conflict_cells} 個衝堂節次" if conflict_cells else "  ·  無衝堂"

    # 右上角圖例膠囊（先估算位置，避免與標題重疊）
    legend_items: list[tuple[str, tuple[int, int, int, int]]] = [
        ("必修", pal["required_accent"]),
        ("選修", pal["legend_elective_dot"]),
    ]
    if conflict_cells:
        legend_items.append(("衝堂", pal["conflict_accent"]))

    legend_gap = 10 * S
    pill_metrics: list[tuple[str, tuple[int, int, int, int], int]] = []
    total_legend_w = 0
    for label, dot in legend_items:
        bb = draw.textbbox((0, 0), label, font=font_badge)
        pw = int((bb[2] - bb[0]) + 24 * S + 10 * S)
        pill_metrics.append((label, dot, pw))
        total_legend_w += pw
    total_legend_w += legend_gap * max(0, len(pill_metrics) - 1)

    title_x = padding + 16 * S
    max_title_w = max(200 * S, width - padding - total_legend_w - title_x - 20 * S)
    draw.text(
        (title_x, padding + 1 * S),
        _truncate_text(draw, title, font_title, max_title_w),
        fill=pal["text_primary"],
        font=font_title,
    )
    draw.text(
        (title_x, padding + 35 * S),
        _truncate_text(draw, resolved_subtitle, font_subtitle, max_title_w),
        fill=pal["text_muted"],
        font=font_subtitle,
    )

    cur_lx = width - padding - total_legend_w
    legend_y = padding + 14 * S
    for label, dot, _ in pill_metrics:
        pw, _ = _draw_pill(
            draw,
            cur_lx,
            legend_y,
            label,
            font_badge,
            bg_color=pal["legend_bg"],
            text_color=pal["text_secondary"],
            border_color=pal["legend_border"],
            pad_x=11 * S,
            pad_y=5 * S,
            dot_color=dot,
            dot_radius=4 * S,
        )
        cur_lx += pw + legend_gap

    # --- 2. 主課表圓角容器與柔和外陰影 ---
    table_left = padding
    table_top = padding + header_bar_h
    table_bottom = table_top + table_h

    # 容器陰影
    sh_pad = 36 * S
    table_shadow = Image.new("RGBA", (table_w + sh_pad * 2, table_h + sh_pad * 2), (0, 0, 0, 0))
    ImageDraw.Draw(table_shadow).rounded_rectangle(
        [sh_pad, sh_pad + 8 * S, sh_pad + table_w, sh_pad + table_h + 8 * S],
        radius=table_radius,
        fill=pal["table_shadow"],
    )
    table_shadow = table_shadow.filter(ImageFilter.GaussianBlur(radius=18 * S))
    img.alpha_composite(table_shadow, (table_left - sh_pad, table_top - sh_pad))

    # 在獨立圓角圖層上繪製底格，確保四角完整圓滑裁切
    table_layer = Image.new("RGBA", (table_w, table_h), pal["surface_bg"])
    tdraw = ImageDraw.Draw(table_layer)

    # 表頭底色
    tdraw.rectangle([0, 0, table_w, table_header_h], fill=pal["header_bg"])

    # 表頭文字：左側「節次」
    ph_text = "節次"
    ph_bb = tdraw.textbbox((0, 0), ph_text, font=font_day_zh)
    tdraw.text(
        ((time_col_w - (ph_bb[2] - ph_bb[0])) / 2, (table_header_h - (ph_bb[3] - ph_bb[1])) / 2 - ph_bb[1]),
        ph_text,
        fill=pal["text_muted"],
        font=font_day_zh,
    )

    # 表頭文字：各星期（週一 MON）
    day_to_col = {day: idx for idx, day in enumerate(days)}
    for col_idx, day in enumerate(days):
        x0 = time_col_w + col_idx * col_w
        tdraw.line([(x0, 0), (x0, table_header_h)], fill=pal["grid_v"], width=S)
        zh = DAY_SHORT_ZH[day]
        en = DAY_SHORT_EN[day]
        zh_w = tdraw.textlength(zh, font=font_day_zh)
        en_w = tdraw.textlength(en, font=font_day_en)
        gap = 7 * S
        start_x = x0 + (col_w - (zh_w + gap + en_w)) / 2
        zh_bb = tdraw.textbbox((0, 0), zh, font=font_day_zh)
        en_bb = tdraw.textbbox((0, 0), en, font=font_day_en)
        cy = table_header_h // 2
        tdraw.text((start_x, cy - (zh_bb[3] - zh_bb[1]) // 2 - zh_bb[1]), zh, fill=pal["text_primary"], font=font_day_zh)
        tdraw.text(
            (start_x + zh_w + gap, cy - (en_bb[3] - en_bb[1]) // 2 - en_bb[1] + 1 * S),
            en,
            fill=pal["day_en_weekday"] if day not in {"S", "U"} else pal["day_en_weekend"],
            font=font_day_en,
        )

    # 格線與左側時間欄
    for row_idx, period in enumerate(periods):
        y0 = table_header_h + row_idx * row_h
        y1 = y0 + row_h
        is_noon = period == "5"
        row_bg = pal["noon_row_bg"] if is_noon else (pal["cell_bg"] if row_idx % 2 == 0 else pal["cell_alt_bg"])

        # 左側節次欄
        tdraw.rectangle([0, y0, time_col_w, y1], fill=pal["noon_row_bg"] if is_noon else pal["time_col_bg"])
        p_label = f"第 {period} 節"
        p_w = tdraw.textlength(p_label, font=font_period)
        tdraw.text(
            ((time_col_w - p_w) / 2, y0 + 15 * S),
            p_label,
            fill=pal["noon_text"] if is_noon else pal["text_primary"],
            font=font_period,
        )
        t_str = PERIOD_TIMES.get(period, "")
        if is_noon and t_str:
            t_str = f"{t_str} 午"
        t_w = tdraw.textlength(t_str, font=font_time)
        tdraw.text(
            ((time_col_w - t_w) / 2, y0 + 42 * S),
            t_str,
            fill=pal["text_muted"],
            font=font_time,
        )

        # 各日空白格
        for col_idx in range(len(days)):
            x0 = time_col_w + col_idx * col_w
            x1 = x0 + col_w
            tdraw.rectangle([x0, y0, x1, y1], fill=row_bg)
            tdraw.line([(x0, y0), (x0, y1)], fill=pal["grid_v"], width=S)

        # 水平分隔線
        tdraw.line([(0, y0), (table_w, y0)], fill=pal["grid_h"], width=S)

    # 圓角遮罩裁切 + 外框線（與既有 alpha 相乘，保留背景圖模式的半透明）
    tmask = Image.new("L", (table_w, table_h), 0)
    ImageDraw.Draw(tmask).rounded_rectangle([0, 0, table_w - 1, table_h - 1], radius=table_radius, fill=255)
    from PIL import ImageChops

    table_layer.putalpha(ImageChops.multiply(table_layer.getchannel("A"), tmask))
    ImageDraw.Draw(table_layer).rounded_rectangle(
        [0, 0, table_w - 1, table_h - 1],
        radius=table_radius,
        outline=pal["surface_border"],
        width=max(1, S),
    )
    img.alpha_composite(table_layer, (table_left, table_top))

    # --- 3. 為每門課分配固定現代色票 ---
    active_course_themes = pal["course_themes"]
    active_required_themes = pal["required_themes"]
    course_theme_map: dict[str, tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = {}
    for raw_course in courses:
        course = normalize_course(raw_course)
        key = _course_identity(course)
        if key not in course_theme_map:
            course_theme_map[key] = active_course_themes[len(course_theme_map) % len(active_course_themes)]

    # --- 4. 繪製合併後的現代課程卡片與衝堂區塊 ---
    draw = ImageDraw.Draw(img, "RGBA")
    inset_x = 7 * S
    inset_y = 6 * S
    accent_w = 5 * S
    card_radius = 12 * S

    for block in blocks:
        col_idx = day_to_col[block.day]
        x0 = table_left + time_col_w + col_idx * col_w
        x1 = x0 + col_w
        y0 = table_top + table_header_h + block.start_index * row_h
        y1 = y0 + block.length * row_h

        cx0, cy0, cx1, cy1 = x0 + inset_x, y0 + inset_y, x1 - inset_x, y1 - inset_y
        text_left = cx0 + accent_w + 10 * S
        text_right = cx1 - 10 * S
        inner_width = max(20 * S, text_right - text_left)

        if block.is_conflict:
            _draw_rounded_card_gradient(
                img,
                (cx0, cy0, cx1, cy1),
                radius=card_radius,
                top_color=pal["conflict_top"],
                bottom_color=pal["conflict_bottom"],
                border_color=pal["conflict_border"],
                border_width=max(2, int(1.5 * S)),
                accent_color=pal["conflict_accent"][:3],
                accent_width=accent_w,
                shadow_rgb=pal["card_shadow_rgb"],
                shadow_alpha=pal["card_shadow_alpha"],
                shadow_blur=8 * S,
                shadow_offset_y=3 * S,
                highlight_color=pal["card_highlight"],
                card_alpha=int(pal.get("card_alpha", 248)),
            )
            draw = ImageDraw.Draw(img, "RGBA")
            _, bh = _draw_warning_badge(
                draw,
                text_left,
                cy0 + 7 * S,
                f"衝堂 · {len(block.courses)} 門",
                font_badge,
                scale=S,
                bg_color=pal["conflict_badge_bg"],
                text_color=pal["conflict_badge_text"],
                border_color=pal["conflict_badge_border"],
                icon_color=pal["conflict_accent"],
            )
            conflict_names = " / ".join(c["course_name"] for c in block.courses)
            for line_idx, line in enumerate(
                _wrap_text(draw, conflict_names, font_meta, inner_width, max_lines=2)
            ):
                draw.text(
                    (text_left, cy0 + 10 * S + bh + line_idx * 16 * S),
                    line,
                    fill=pal["text_primary"],
                    font=font_meta,
                )
            continue

        course = block.courses[0]
        key = _course_identity(course)
        is_required = bool(course.get("is_required", False))
        is_wishlist = bool(course.get("is_wishlist", False))

        if is_required:
            top_c, bot_c, acc_c = active_required_themes[abs(hash(key)) % len(active_required_themes)]
            border_c = pal["required_border"]
            border_w = max(2, int(1.4 * S))
        else:
            top_c, bot_c, acc_c = course_theme_map.get(key, active_course_themes[0])
            border_c = (*acc_c, 145 if theme_key == "light" else 130)
            border_w = max(1, S)

        _draw_rounded_card_gradient(
            img,
            (cx0, cy0, cx1, cy1),
            radius=card_radius,
            top_color=top_c,
            bottom_color=bot_c,
            border_color=border_c,
            border_width=border_w,
            accent_color=acc_c,
            accent_width=accent_w,
            shadow_rgb=pal["card_shadow_rgb"],
            shadow_alpha=pal["card_shadow_alpha"],
            shadow_blur=8 * S,
            shadow_offset_y=3 * S,
            highlight_color=pal["card_highlight"],
            card_alpha=int(pal.get("card_alpha", 248)),
        )
        draw = ImageDraw.Draw(img, "RGBA")

        course_name = course["course_name"]
        course_no = course["course_no"]
        room = course["room"]
        teacher = course["teacher"]

        if block.length == 1:
            # 單節卡片：右上角若有必修／願望小標籤，課名騰出空間，底部一行顯示課號與教室
            badge_w_used = 0
            if is_required or is_wishlist:
                b_label = "必修" if is_required else "願望"
                b_bg = pal["required_badge_bg"] if is_required else pal["wishlist_badge_bg"]
                b_fg = pal["required_badge_text"] if is_required else pal["wishlist_badge_text"]
                b_bd = pal["required_badge_border"] if is_required else pal["wishlist_badge_border"]
                bb = draw.textbbox((0, 0), b_label, font=font_badge)
                est_w = int((bb[2] - bb[0]) + 14 * S)
                bw, _ = _draw_pill(
                    draw,
                    text_right - est_w,
                    cy0 + 7 * S,
                    b_label,
                    font_badge,
                    bg_color=b_bg,
                    text_color=b_fg,
                    border_color=b_bd,
                    pad_x=7 * S,
                    pad_y=2 * S,
                )
                badge_w_used = bw + 6 * S

            name_max_w = max(40 * S, inner_width - badge_w_used)
            name_lines = _wrap_text(draw, course_name, font_course_bold, name_max_w, max_lines=2)
            for line_idx, line in enumerate(name_lines):
                draw.text(
                    (text_left, cy0 + 8 * S + line_idx * 18 * S),
                    line,
                    fill=pal["text_primary"],
                    font=font_course_bold,
                )

            meta_parts: list[str] = []
            if room:
                meta_parts.append(room)
            if course_no:
                meta_parts.append(course_no)
            meta_text = _truncate_text(draw, " · ".join(meta_parts), font_meta, inner_width)
            if meta_text:
                draw.text((text_left, cy1 - 21 * S), meta_text, fill=pal["text_secondary"], font=font_meta)
        else:
            # 跨節次合併卡片：頂部標籤列（若有）→ 粗體課名 → 教室膠囊 + 課號 → 教師
            cur_y = cy0 + 11 * S
            if is_required or is_wishlist:
                bx = text_left
                bh_max = 0
                if is_required:
                    bw, bh = _draw_pill(
                        draw,
                        bx,
                        cur_y,
                        "必修",
                        font_badge,
                        bg_color=pal["required_badge_bg"],
                        text_color=pal["required_badge_text"],
                        border_color=pal["required_badge_border"],
                        pad_x=8 * S,
                        pad_y=2 * S,
                    )
                    bx += bw + 6 * S
                    bh_max = max(bh_max, bh)
                if is_wishlist:
                    bw, bh = _draw_pill(
                        draw,
                        bx,
                        cur_y,
                        "願望清單",
                        font_badge,
                        bg_color=pal["wishlist_badge_bg"],
                        text_color=pal["wishlist_badge_text"],
                        border_color=pal["wishlist_badge_border"],
                        pad_x=8 * S,
                        pad_y=2 * S,
                    )
                    bh_max = max(bh_max, bh)
                cur_y += bh_max + 7 * S

            max_name_lines = 3 if block.length >= 3 else 2
            name_lines = _wrap_text(draw, course_name, font_course_bold, inner_width, max_lines=max_name_lines)
            for line in name_lines:
                draw.text((text_left, cur_y), line, fill=pal["text_primary"], font=font_course_bold)
                cur_y += 20 * S

            cur_y += 6 * S
            max_bottom_y = cy1 - 22 * S

            # 教室膠囊 + 課號
            if room and cur_y <= max_bottom_y:
                room_pill_text = _truncate_text(draw, room, font_badge, inner_width - 16 * S)
                rw, rh = _draw_pill(
                    draw,
                    text_left,
                    cur_y,
                    room_pill_text,
                    font_badge,
                    bg_color=pal["room_pill_bg"],
                    text_color=pal["room_pill_text"],
                    border_color=pal["room_pill_border"],
                    pad_x=8 * S,
                    pad_y=3 * S,
                )
                cur_y += rh + 6 * S

            if course_no and cur_y <= max_bottom_y:
                draw.text(
                    (text_left, cur_y),
                    _truncate_text(draw, course_no, font_meta, inner_width),
                    fill=pal["text_secondary"],
                    font=font_meta,
                )
                cur_y += 18 * S

            if teacher and cur_y <= max_bottom_y:
                draw.text(
                    (text_left, cur_y),
                    _truncate_text(draw, teacher, font_meta, inner_width),
                    fill=pal["text_secondary"],
                    font=font_meta,
                )

    # --- 5. 底部未定時間課程膠囊列 ---
    if unscheduled:
        footer_y = table_bottom + 14 * S
        footer_h_box = 34 * S
        draw.rounded_rectangle(
            [padding, footer_y, width - padding, footer_y + footer_h_box],
            radius=10 * S,
            fill=pal["footer_bg"],
            outline=pal["surface_border"],
            width=S,
        )
        bw, bh = _draw_pill(
            draw,
            padding + 10 * S,
            footer_y + (footer_h_box - 22 * S) // 2,
            "未定時間",
            font_badge,
            bg_color=pal["footer_badge_bg"],
            text_color=pal["footer_badge_text"],
            border_color=pal["footer_badge_border"],
            pad_x=9 * S,
            pad_y=2 * S,
        )
        names = "、".join(
            f"{c['course_name']} ({c['course_no']})" if c["course_no"] else c["course_name"]
            for c in unscheduled
        )
        text_x = padding + 18 * S + bw
        footer_text = _truncate_text(draw, names, font_subtitle, width - padding - text_x - 14 * S)
        fb = draw.textbbox((0, 0), footer_text, font=font_subtitle)
        draw.text(
            (text_x, footer_y + (footer_h_box - (fb[3] - fb[1])) // 2 - fb[1]),
            footer_text,
            fill=pal["text_secondary"],
            font=font_subtitle,
        )

    # 低調右下角浮水印（利於同學間分享課表圖）
    watermark_text = "臺科大選課小幫手 · NTUST Course Bot"
    wm_w = draw.textlength(watermark_text, font=font_time)
    wm_y = (table_bottom + 54 * S) if unscheduled else (table_bottom + 10 * S)
    draw.text(
        (width - padding - wm_w, wm_y),
        watermark_text,
        fill=pal["text_muted"],
        font=font_time,
    )

    # 降採樣至 1.5x 呈現銳利抗鋸齒成品並轉為 RGB PNG
    out_w = int(width * 0.75)
    out_h = int(height * 0.75)
    final_img = img.convert("RGB").resize((out_w, out_h), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    final_img.save(buf, format="PNG", optimize=True)
    buf.seek(0)
    return buf
