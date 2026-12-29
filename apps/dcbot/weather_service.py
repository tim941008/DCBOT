"""天氣查詢：Open-Meteo（免金鑰）geocoding + forecast。

Open-Meteo 的中文 geocoding 不可靠（實測「台北」查無、「高雄」查到四川、
「新竹」座標錯誤，「台北市」才正確），所以台灣主要城市內建座標表優先，
查不到才走 geocoding，並優先挑台灣（country_code=TW）的結果。
"""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
HTTP_TIMEOUT_SECONDS = 15

DEFAULT_LOCATION = "台北（台科大一帶）"
_DEFAULT_COORDS = (25.0136, 121.5417)  # 台科大

# 台灣主要城市座標（市中心約略值，天氣預報精度足夠）
_TAIWAN_CITIES: dict[str, tuple[float, float]] = {
    "基隆": (25.1276, 121.7392),
    "台北": (25.0330, 121.5654),
    "新北": (25.0169, 121.4628),
    "板橋": (25.0119, 121.4657),
    "淡水": (25.1677, 121.4448),
    "桃園": (24.9936, 121.3010),
    "中壢": (24.9544, 121.2255),
    "新竹": (24.8138, 120.9675),
    "苗栗": (24.5602, 120.8214),
    "台中": (24.1372, 120.6869),
    "彰化": (24.0518, 120.5161),
    "南投": (23.9609, 120.9719),
    "雲林": (23.7092, 120.4313),
    "斗六": (23.7092, 120.5417),
    "嘉義": (23.4801, 120.4491),
    "台南": (22.9999, 120.2269),
    "高雄": (22.6203, 120.3120),
    "屏東": (22.5519, 120.5487),
    "宜蘭": (24.7021, 121.7378),
    "花蓮": (23.9872, 121.6016),
    "台東": (22.7583, 121.1444),
    "澎湖": (23.5711, 119.5793),
    "金門": (24.4321, 118.3171),
    "馬祖": (26.1608, 119.9499),
    "台科大": _DEFAULT_COORDS,
    "台灣科技大學": _DEFAULT_COORDS,
    "公館": (25.0143, 121.5342),
}

# WMO weather_code 對照（Open-Meteo 使用）
_WEATHER_CODE_LABELS = {
    0: "晴天",
    1: "大致晴朗",
    2: "多雲",
    3: "陰天",
    45: "霧",
    48: "霧（結霜）",
    51: "毛毛雨（小）",
    53: "毛毛雨",
    55: "毛毛雨（大）",
    56: "凍毛毛雨（小）",
    57: "凍毛毛雨（大）",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "凍雨（小）",
    67: "凍雨（大）",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "雪粒",
    80: "陣雨（小）",
    81: "陣雨",
    82: "陣雨（大）",
    85: "陣雪（小）",
    86: "陣雪（大）",
    95: "雷雨",
    96: "雷雨夾冰雹（小）",
    99: "雷雨夾冰雹（大）",
}

HttpGet = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any] | None]]


def weather_code_label(code: Any) -> str:
    try:
        return _WEATHER_CODE_LABELS.get(int(code), "未知天氣狀況")
    except (TypeError, ValueError):
        return "未知天氣狀況"


def _normalize_location(text: str) -> str:
    # 不在這裡切「台灣」前綴：「台灣科技大學」本身是內建地名，切掉就查不到。
    # 「台灣台北」這類前綴在 lookup_taiwan_place 查不到時再切。
    return str(text or "").strip().replace("臺", "台").replace(" ", "").replace("　", "")


def lookup_taiwan_place(location: str) -> tuple[str, float, float] | None:
    """內建座標表查詢：精確（含市/縣後綴）優先，其次找包含的城市名。"""
    name = _normalize_location(location)
    if not name:
        return None
    candidates = [name]
    for suffix in ("市", "縣"):
        if name.endswith(suffix) and len(name) > len(suffix):
            candidates.append(name[: -len(suffix)])
    for candidate in candidates:
        if candidate in _TAIWAN_CITIES:
            lat, lon = _TAIWAN_CITIES[candidate]
            return candidate, lat, lon
    # 「台北市大安區」這類：找最長的包含城市名
    contained = [city for city in _TAIWAN_CITIES if city in name]
    if contained:
        city = max(contained, key=len)
        lat, lon = _TAIWAN_CITIES[city]
        return city, lat, lon
    # 「台灣台北」這類：切掉台灣前綴再查一次
    if name.startswith("台灣") and len(name) > 2:
        return lookup_taiwan_place(name[2:])
    return None


async def _default_http_get(url: str, params: dict[str, Any]) -> dict[str, Any] | None:
    import aiohttp

    from config import get_proxy_url

    timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
    headers = {"User-Agent": "DCBOT-weather/1.0"}
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(url, params=params, proxy=get_proxy_url()) as response:
                if response.status != 200:
                    logger.warning("Open-Meteo %s 回傳 %s", url, response.status)
                    return None
                data = await response.json(content_type=None)
                return data if isinstance(data, dict) else None
    except Exception:
        logger.warning("Open-Meteo 請求失敗（%s）", url, exc_info=True)
        return None


async def _geocode(location: str, http_get: HttpGet) -> tuple[str, float, float] | None:
    data = await http_get(
        GEOCODING_URL,
        {"name": location, "count": 5, "language": "zh", "format": "json"},
    )
    results = (data or {}).get("results") or []
    if not results:
        return None
    # 中文地名常撞到中國同名地，優先台灣結果
    picked = next(
        (r for r in results if str(r.get("country_code") or "").upper() == "TW"),
        results[0],
    )
    try:
        lat = float(picked["latitude"])
        lon = float(picked["longitude"])
    except (KeyError, TypeError, ValueError):
        return None
    display = str(picked.get("name") or location).strip()
    extras = [
        str(picked.get(key) or "").strip()
        for key in ("admin1", "country")
    ]
    extras = [p for p in extras if p and p != display]
    if extras:
        display = "，".join([display, *extras])
    return display, lat, lon


def parse_forecast(
    payload: dict[str, Any], *, location: str, days: int
) -> dict[str, Any]:
    current = payload.get("current") or {}
    daily = payload.get("daily") or {}
    dates = daily.get("time") or []
    forecast = []
    for idx, date in enumerate(dates[:days]):
        def _at(key: str) -> Any:
            values = daily.get(key) or []
            return values[idx] if idx < len(values) else None

        forecast.append(
            {
                "date": date,
                "condition": weather_code_label(_at("weather_code")),
                "temp_max_c": _at("temperature_2m_max"),
                "temp_min_c": _at("temperature_2m_min"),
                "precipitation_probability_max_percent": _at(
                    "precipitation_probability_max"
                ),
            }
        )
    return {
        "location": location,
        "timezone": payload.get("timezone") or "Asia/Taipei",
        "current": {
            "time": current.get("time"),
            "condition": weather_code_label(current.get("weather_code")),
            "temperature_c": current.get("temperature_2m"),
            "apparent_temperature_c": current.get("apparent_temperature"),
            "relative_humidity_percent": current.get("relative_humidity_2m"),
            "precipitation_mm": current.get("precipitation"),
            "wind_speed_kmh": current.get("wind_speed_10m"),
        },
        "daily_forecast": forecast,
        "source": "Open-Meteo",
    }


async def fetch_weather(
    location: str = "",
    *,
    days: int = 4,
    http_get: HttpGet | None = None,
) -> dict[str, Any]:
    """查天氣：回目前天氣＋未來幾天預報；查不到地點回 not_found 不崩潰。"""
    get = http_get or _default_http_get
    days = max(1, min(7, int(days or 4)))
    query = str(location or "").strip()

    if not query:
        display, (lat, lon) = DEFAULT_LOCATION, _DEFAULT_COORDS
    else:
        hit = lookup_taiwan_place(query)
        if hit is not None:
            display, lat, lon = hit
        else:
            geocoded = await _geocode(query, get)
            if geocoded is None:
                return {
                    "status": "not_found",
                    "message": (
                        f"找不到「{query}」這個地點。請換個說法，"
                        "例如城市名（台北、高雄、東京）再試一次。"
                    ),
                }
            display, lat, lon = geocoded

    payload = await get(
        FORECAST_URL,
        {
            "latitude": lat,
            "longitude": lon,
            "current": (
                "temperature_2m,relative_humidity_2m,apparent_temperature,"
                "weather_code,wind_speed_10m,precipitation"
            ),
            "daily": (
                "weather_code,temperature_2m_max,temperature_2m_min,"
                "precipitation_probability_max"
            ),
            "timezone": "auto",
            "forecast_days": days,
        },
    )
    if not payload or not payload.get("current"):
        return {
            "status": "error",
            "message": "天氣資料暫時查不到（Open-Meteo 無回應），請稍後再試。",
        }
    return parse_forecast(payload, location=display, days=days)
