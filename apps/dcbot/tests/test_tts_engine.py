from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import tts_engine


class TestCleanTtsText(unittest.TestCase):
    def test_removes_urls_mentions_emojis_and_markdown(self) -> None:
        raw = (
            "# 今日通知\n"
            "> <@123456> <@!987654> <@&555> <#111> <:party:999> <a:spin:888>\n"
            "請看 **重要公告** __底線__ ~~刪除線~~ `CS3001` "
            "詳情 https://example.com/path?a=1 http://foo.bar www.ntust.edu.tw "
            "以及 [選課系統](https://courseselection.ntust.edu.tw/Home/Index)。\n\n"
            "- 請準時上課\n"
        )
        cleaned = tts_engine.clean_tts_text(raw)

        self.assertNotIn("https://", cleaned)
        self.assertNotIn("http://", cleaned)
        self.assertNotIn("www.", cleaned)
        self.assertNotIn("<@", cleaned)
        self.assertNotIn("<#", cleaned)
        self.assertNotIn("<:", cleaned)
        self.assertNotIn("<a:", cleaned)
        for token in ("**", "__", "~~", "`", "#", ">"):
            self.assertNotIn(token, cleaned)
        self.assertNotIn("\n", cleaned)
        self.assertIn("今日通知", cleaned)
        self.assertIn("重要公告", cleaned)
        self.assertIn("CS3001", cleaned)
        self.assertIn("選課系統", cleaned)
        self.assertIn("請準時上課", cleaned)

    def test_truncates_to_default_150_chars_gracefully(self) -> None:
        long_text = "這是一段很長的課程語音播報測試內容，用來確認字數超過上限時能夠正確截斷且不會出現亂碼。" * 6
        cleaned = tts_engine.clean_tts_text(long_text)

        self.assertLessEqual(len(cleaned), tts_engine.MAX_TTS_CHARS)
        self.assertEqual(tts_engine.MAX_TTS_CHARS, 150)
        # 驗證 UTF-8 編碼完整無亂碼
        cleaned.encode("utf-8")
        self.assertTrue(cleaned.endswith("。") or cleaned.endswith("…"))

    def test_truncates_without_punctuation_cleanly(self) -> None:
        long_text = "台科大選課機器人" * 30  # 240 字無標點
        cleaned = tts_engine.clean_tts_text(long_text, max_chars=50)

        self.assertEqual(len(cleaned), 50)
        self.assertTrue(cleaned.endswith("…"))
        cleaned.encode("utf-8")

    def test_only_noise_returns_empty_string(self) -> None:
        raw = "**   ** <@12345> <:ok:999> https://example.com\n> ```\n```"
        self.assertEqual(tts_engine.clean_tts_text(raw), "")


class TestSynthesizeTts(unittest.IsolatedAsyncioTestCase):
    def _make_fake_edge_tts(self, recorded: list[tuple[str, str, str]]) -> types.SimpleNamespace:
        class FakeCommunicate:
            def __init__(self, text: str, voice: str) -> None:
                self.text = text
                self.voice = voice

            async def save(self, path: str) -> None:
                recorded.append((self.text, self.voice, path))
                Path(path).write_bytes(b"ID3-fake-mp3-data")

        return types.SimpleNamespace(Communicate=FakeCommunicate)

    async def test_synthesize_tts_writes_mp3_to_default_cache_dir(self) -> None:
        recorded: list[tuple[str, str, str]] = []
        fake_edge_tts = self._make_fake_edge_tts(recorded)

        with tempfile.TemporaryDirectory() as tmpdir:
            fake_cache = Path(tmpdir) / ".cache" / "tts"
            with (
                patch.object(tts_engine, "DEFAULT_TTS_CACHE_DIR", fake_cache),
                patch.dict(sys.modules, {"edge_tts": fake_edge_tts}),
            ):
                out_path = await tts_engine.synthesize_tts(
                    "**你好** https://example.com <@123> 今天有課！"
                )

            self.assertIsInstance(out_path, Path)
            self.assertEqual(out_path.parent, fake_cache)
            self.assertEqual(out_path.suffix, ".mp3")
            self.assertTrue(out_path.name.startswith("tts_"))
            self.assertTrue(out_path.exists())
            self.assertEqual(out_path.read_bytes(), b"ID3-fake-mp3-data")

            self.assertEqual(len(recorded), 1)
            sent_text, sent_voice, sent_path = recorded[0]
            self.assertEqual(sent_text, "你好 今天有課！")
            self.assertEqual(sent_voice, tts_engine.DEFAULT_VOICE)
            self.assertEqual(Path(sent_path), out_path)

    async def test_synthesize_tts_supports_custom_voice_and_output_dir(self) -> None:
        recorded: list[tuple[str, str, str]] = []
        fake_edge_tts = self._make_fake_edge_tts(recorded)

        with tempfile.TemporaryDirectory() as tmpdir:
            custom_dir = Path(tmpdir) / "custom_audio"
            with patch.dict(sys.modules, {"edge_tts": fake_edge_tts}):
                out_path = await tts_engine.synthesize_tts(
                    "測試自訂語音",
                    voice="zh-TW-YunJheNeural",
                    output_dir=custom_dir,
                )

            self.assertEqual(out_path.parent, custom_dir)
            self.assertTrue(out_path.exists())
            self.assertEqual(recorded[0][1], "zh-TW-YunJheNeural")

    async def test_synthesize_tts_raises_value_error_on_empty_text(self) -> None:
        for empty_input in ("", "   \n\t ", "https://example.com <@123> **__~~**"):
            with self.subTest(empty_input=empty_input):
                with self.assertRaises(ValueError):
                    await tts_engine.synthesize_tts(empty_input)


class TestFormatTimetableSpeech(unittest.TestCase):
    def test_cross_school_courses_sorted_and_merged(self) -> None:
        courses = [
            # 師大 3N 晚間課：WA(18:40-19:30), WB(19:35-20:25) -> 18:40 到 20:25
            {
                "CourseNo": "3N1001",
                "CourseName": "教育心理學",
                "Node": "WA,WB",
                "ClassRoomNo": "誠201",
            },
            # 台大 3T 第0+1節：W0(07:10-08:00), W1(08:10-09:00) -> 07:10 到 09:00
            {
                "course_no": "3T2002",
                "course_name": "演算法設計",
                "node": "W0,W1",
                "room": "德田101",
            },
            # 臺科大本校連續節次：W3(10:20-11:10), W4(11:20-12:10) -> 10:20 到 12:10
            {
                "course_no": "CS3001",
                "course_name": "資料結構",
                "node": "W3,W4",
                "room": "TR-211",
            },
            # 其他星期的課不應出現
            {
                "course_no": "GE1001",
                "course_name": "通識哲學",
                "node": "M3,M4",
                "room": "IB-101",
            },
        ]

        speech = tts_engine.format_timetable_speech(courses, weekday="週三")

        self.assertIn("星期三", speech)
        self.assertIn("3 門課", speech)
        # 驗證各校時間與連續節次合併
        self.assertIn("07:10 到 09:00", speech)
        self.assertIn("台大演算法設計", speech)
        self.assertIn("德田101", speech)

        self.assertIn("10:20 到 12:10", speech)
        self.assertIn("資料結構", speech)
        self.assertIn("TR-211", speech)

        self.assertIn("18:40 到 20:25", speech)
        self.assertIn("師大教育心理學", speech)
        self.assertIn("誠201", speech)

        # 非星期三課程不可出現
        self.assertNotIn("通識哲學", speech)

        # 驗證依開始時間由早到晚排序
        self.assertLess(speech.index("07:10 到 09:00"), speech.index("10:20 到 12:10"))
        self.assertLess(speech.index("10:20 到 12:10"), speech.index("18:40 到 20:25"))

    def test_merges_20_minute_break_and_splits_non_consecutive_blocks(self) -> None:
        courses = [
            {
                "course_no": "EE2001",
                "course_name": "電路學實驗",
                # M2(09:10-10:00) + M3(10:20-11:10) 間隔20分應合併；M6(13:20-14:10) 應分開
                "node": "M2,M3,M6",
                "room": "EE-305",
            }
        ]
        speech = tts_engine.format_timetable_speech(courses, weekday="M")

        self.assertIn("星期一", speech)
        self.assertIn("1 門課", speech)
        self.assertIn("09:10 到 11:10", speech)
        self.assertIn("13:20 到 14:10", speech)
        self.assertIn("EE-305", speech)

    def test_weekday_aliases_and_no_courses_friendly_message(self) -> None:
        for alias, expected_label in (
            ("M", "星期一"),
            ("週二", "星期二"),
            ("星期三", "星期三"),
            ("四", "星期四"),
            ("F", "星期五"),
            ("週六", "星期六"),
            ("日", "星期日"),
            ("U", "星期日"),
        ):
            with self.subTest(alias=alias):
                speech = tts_engine.format_timetable_speech([], weekday=alias)
                self.assertIn(expected_label, speech)
                self.assertIn("沒有排課", speech)
                self.assertIn("好好休息", speech)

    def test_empty_weekday_defaults_to_taipei_today(self) -> None:
        # 2026-12-09 是星期三（UTC+8）
        fake_now = datetime(2026, 12, 9, 10, 0, tzinfo=timezone(timedelta(hours=8)))

        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fake_now if tz is None else fake_now.astimezone(tz)

        with patch.object(tts_engine, "datetime", FakeDateTime):
            speech = tts_engine.format_timetable_speech([])

        self.assertEqual(speech, "你今天星期三沒有排課，好好休息吧！")


if __name__ == "__main__":
    unittest.main()
