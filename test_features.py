import io
import unittest

from chat_context import build_chat_prompt
from course_api import build_course_payload
from filter_utils import (
    extract_slot_codes,
    find_time_conflicts,
    get_target_periods,
    has_slot_conflict,
    is_course_match,
    parse_time_slots,
)
from formatters import format_course_card, format_search_results
from gemini_client import DEFAULT_FREE_MODELS, _build_model_list
from timetable import PIL_AVAILABLE, build_timetable_grid, render_timetable_png, render_timetable_text


class FilterUtilsTests(unittest.TestCase):
    def test_parse_time_slots_and_partial_conflicts(self):
        self.assertEqual(parse_time_slots("W3,W4"), [("W", "3"), ("W", "4")])
        self.assertEqual(extract_slot_codes("W10, W9"), {"W9", "W10"})

        conflicts = find_time_conflicts(
            [
                ("作業系統 (CS101)", "W3,W4"),
                ("演算法 (CS102)", "W4,W5"),
                ("微積分 (MA101)", "M1,M2"),
            ]
        )
        self.assertEqual(list(conflicts.keys()), ["W4"])
        self.assertEqual(len(conflicts["W4"]), 2)

    def test_has_slot_conflict(self):
        occupied = {"W3", "W4", "R6"}
        self.assertTrue(has_slot_conflict("W4,W5", occupied))
        self.assertFalse(has_slot_conflict("F1,F2", occupied))

    def test_is_course_match_period_only_and_day_and_period(self):
        afternoon = get_target_periods("afternoon", [])
        self.assertTrue(is_course_match("R6,R7", "", afternoon))
        self.assertFalse(is_course_match("R2,R3", "", afternoon))
        self.assertTrue(is_course_match("W9,W10", "W", {"9"}))
        self.assertFalse(is_course_match("M9,M10", "W", {"9"}))


class CoursePayloadAndFormatterTests(unittest.TestCase):
    def test_build_course_payload_advanced_filters(self):
        payload = build_course_payload(
            course_name="AI",
            only_general=True,
            foreign_language=True,
            dimension="A",
            only_undergraduate=True,
        )
        self.assertEqual(payload["OnlyGeneral"], 1)
        self.assertEqual(payload["ForeignLanguage"], 1)
        self.assertEqual(payload["Dimension"], "A")
        self.assertEqual(payload["OnlyUnderGraduate"], 1)
        self.assertEqual(payload["OnlyMaster"], 0)

    def test_formatter_shows_tracker_heat(self):
        course = {
            "CourseName": "作業系統",
            "CourseNo": "CS3001",
            "CourseTeacher": "王小明",
            "Node": "W3,W4",
            "AllStudent": 50,
            "Restrict2": 60,
        }
        card = format_course_card(course, tracker_count=4)
        self.assertIn("🔥 4 人追蹤", card)
        text = format_search_results([course], "作業系統", tracker_counts={"CS3001": 4})
        self.assertIn("🔥 4 人追蹤", text)


class TimetableTests(unittest.TestCase):
    def test_timetable_grid_and_png_render(self):
        courses = [
            {"course_no": "CS101", "course_name": "作業系統", "time_str": "W3,W4", "is_wishlist": False},
            {"course_no": "CS102", "course_name": "演算法", "time_str": "W4,W5", "is_wishlist": True},
            {"course_no": "GE201", "course_name": "通識講座", "time_str": "F11", "is_wishlist": False},
            {"course_no": "GE202", "course_name": "夜間選修", "time_str": "RA,RB", "is_wishlist": False},
        ]
        days, periods, grid, unscheduled = build_timetable_grid(courses)
        self.assertEqual(days, ["M", "T", "W", "R", "F"])
        self.assertIn("A", periods)
        self.assertEqual(len(grid[("W", "4")]), 2)
        self.assertEqual(len(unscheduled), 0)

        text_out = render_timetable_text(courses)
        self.assertIn("⚠️", text_out)

        if PIL_AVAILABLE:
            png = render_timetable_png(courses, title="測試課表")
            self.assertIsNotNone(png)
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))


class GeminiAndChatPromptTests(unittest.TestCase):
    def test_free_model_list_excludes_tts_and_duplicates(self):
        models = _build_model_list()
        self.assertEqual(len(models), len(set(models)))
        for m in models:
            self.assertNotIn("tts", m.lower())
        self.assertIn("gemini-3.1-flash-lite", DEFAULT_FREE_MODELS)
        self.assertIn("gemini-4-hydrogen", DEFAULT_FREE_MODELS)

    def test_chat_prompt_with_image_flag(self):
        prompt = build_chat_prompt("幫我看這張課表", [], [], has_image=True)
        self.assertIn('"has_attached_image": true', prompt)
        self.assertIn("圖片", prompt)


if __name__ == "__main__":
    unittest.main()
