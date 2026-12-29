import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from chat_tools import ChatToolRuntime
from weather_service import fetch_weather, lookup_taiwan_place, weather_code_label

FORECAST_PAYLOAD = {
    "timezone": "Asia/Taipei",
    "current": {
        "time": "2026-12-29T12:15",
        "temperature_2m": 22.4,
        "relative_humidity_2m": 73,
        "apparent_temperature": 24.2,
        "weather_code": 53,
        "wind_speed_10m": 5.9,
        "precipitation": 0.18,
    },
    "daily": {
        "time": ["2026-12-29", "2026-12-30", "2026-12-31", "2027-01-01"],
        "weather_code": [61, 51, 2, 0],
        "temperature_2m_max": [22.3, 25.5, 20.3, 16.2],
        "temperature_2m_min": [15.8, 17.8, 15.1, 12.0],
        "precipitation_probability_max": [97, 69, 30, 10],
    },
}


def _fake_http(geocode_results=None, forecast=FORECAST_PAYLOAD):
    calls = []

    async def http_get(url, params):
        calls.append((url, params))
        if "geocoding" in url:
            return {"results": geocode_results or []}
        return forecast

    return http_get, calls


class WeatherServiceTests(unittest.TestCase):
    def test_taiwan_place_lookup(self):
        self.assertEqual(lookup_taiwan_place("台北")[0], "台北")
        self.assertEqual(lookup_taiwan_place("臺北市")[0], "台北")
        self.assertEqual(lookup_taiwan_place("高雄市")[0], "高雄")
        self.assertEqual(lookup_taiwan_place("台北市大安區")[0], "台北")
        self.assertEqual(lookup_taiwan_place("台科大")[0], "台科大")
        self.assertEqual(lookup_taiwan_place("台灣科技大學")[0], "台灣科技大學")
        self.assertEqual(lookup_taiwan_place("國立台灣科技大學")[0], "台灣科技大學")
        self.assertEqual(lookup_taiwan_place("台灣台北")[0], "台北")
        self.assertIsNone(lookup_taiwan_place("東京"))
        self.assertIsNone(lookup_taiwan_place(""))

    def test_weather_code_label(self):
        self.assertEqual(weather_code_label(0), "晴天")
        self.assertEqual(weather_code_label(61), "小雨")
        self.assertEqual(weather_code_label(999), "未知天氣狀況")
        self.assertEqual(weather_code_label(None), "未知天氣狀況")

    def test_default_location_is_taipei_ntust(self):
        http_get, calls = _fake_http()
        result = asyncio.run(fetch_weather("", http_get=http_get))
        self.assertEqual(result["location"], "台北（台科大一帶）")
        # 預設地點不走 geocoding，直接查 forecast
        self.assertEqual(len(calls), 1)
        self.assertIn("forecast", calls[0][0])
        self.assertEqual(result["current"]["temperature_c"], 22.4)
        self.assertEqual(result["current"]["condition"], "毛毛雨")
        self.assertEqual(result["current"]["relative_humidity_percent"], 73)
        self.assertEqual(len(result["daily_forecast"]), 4)
        self.assertEqual(
            result["daily_forecast"][0]["precipitation_probability_max_percent"], 97
        )

    def test_taiwan_city_skips_geocoding(self):
        http_get, calls = _fake_http()
        result = asyncio.run(fetch_weather("高雄", days=2, http_get=http_get))
        self.assertEqual(result["location"], "高雄")
        self.assertEqual(len(calls), 1)  # 內建座標，不打 geocoding
        self.assertEqual(len(result["daily_forecast"]), 2)

    def test_unknown_place_not_found(self):
        http_get, _calls = _fake_http(geocode_results=[])
        result = asyncio.run(fetch_weather("不存在的地方xyz", http_get=http_get))
        self.assertEqual(result["status"], "not_found")
        self.assertIn("換個說法", result["message"])

    def test_geocoding_prefers_taiwan_result(self):
        http_get, calls = _fake_http(
            geocode_results=[
                {"name": "新竹", "country_code": "CN", "latitude": 24.3573, "longitude": 111.1041},
                {"name": "新竹市", "country_code": "TW", "admin1": "臺灣省",
                 "country": "台湾", "latitude": 24.8138, "longitude": 120.9675},
            ]
        )
        # 用內建表沒有的寫法觸發 geocoding
        result = asyncio.run(fetch_weather("Hsinchu", http_get=http_get))
        self.assertIn("新竹市", result["location"])
        forecast_params = calls[-1][1]
        self.assertEqual(forecast_params["latitude"], 24.8138)

    def test_forecast_failure_returns_error(self):
        http_get, _calls = _fake_http(forecast=None)
        result = asyncio.run(fetch_weather("台北", http_get=http_get))
        self.assertEqual(result["status"], "error")


class WeatherToolTests(unittest.TestCase):
    def test_runtime_get_weather(self):
        runtime = ChatToolRuntime.__new__(ChatToolRuntime)
        fake = AsyncMock(return_value={"location": "台北", "current": {}})
        with patch("chat_tools.fetch_weather", fake):
            result = asyncio.run(runtime.execute_read("get_weather", {"location": "台北", "days": 3}))
        self.assertEqual(result["location"], "台北")
        fake.assert_awaited_once_with("台北", days=3)


if __name__ == "__main__":
    unittest.main()
