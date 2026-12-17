import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import course_api
from config import COURSE_SEMESTER
from formatters import create_syllabus_embed
from syllabus_service import analyze_syllabus
from timetable_renderer import normalize_course as render_normalize, render_weekly_timetable
from timetable_service import (
    TimetableStore,
    fetch_class_timetable,
    filter_class_courses,
    filter_edu_required_courses,
    import_edu_required,
)


class TestNtustApiEndpointsAndEduTree(unittest.TestCase):
    def test_build_edu_code_and_tree_cache_and_autocomplete(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                cache_file = Path(tmp) / "edu_tree_1151.json"

                async def fake_colleges():
                    return [{"CollegeNo": "2", "CollegeName": "電資學院"}]

                async def fake_depts(college_no):
                    self.assertEqual(college_no, "2")
                    return [{"DeptNo": "CS", "DeptName": "資工系"}]

                async def fake_periods(dept_no):
                    self.assertEqual(dept_no, "CS")
                    return [
                        {"PeriodCode": "BB", "PeriodName": "大學部"},
                        {"PeriodCode": "MM", "PeriodName": "碩士班"},
                    ]

                async def fake_grades(prefix):
                    if prefix == "2BBCS":
                        return [{"Grade": "1", "GradeName": "一年級"}]
                    return []

                with (
                    patch.object(course_api, "fetch_colleges", side_effect=fake_colleges),
                    patch.object(course_api, "fetch_departments", side_effect=fake_depts),
                    patch.object(course_api, "fetch_periods", side_effect=fake_periods),
                    patch.object(course_api, "fetch_grades", side_effect=fake_grades),
                ):
                    entries = await course_api.build_edu_tree("1151", cache_path=cache_file)

                codes = [e["edu_code"] for e in entries]
                self.assertIn("2BBCS1", codes)
                self.assertIn("2MMCS*", codes)

                # 從磁碟重新載入並測試 Autocomplete
                loaded = course_api.load_edu_tree("1151", cache_path=cache_file)
                self.assertEqual(len(loaded), 2)
                choices = course_api.suggest_edu_code_choices("碩士", semester="1151", cache_path=cache_file)
                self.assertEqual(choices[0][1], "2MMCS*")

        asyncio.run(scenario())

    def test_extended_endpoints_exact_paths_and_param_casing(self):
        async def scenario():
            with (
                patch.object(course_api, "_api_get_json", new=AsyncMock(return_value={})) as mock_get,
                patch.object(course_api, "_api_post_json", new=AsyncMock(return_value=[])) as mock_post,
            ):
                await course_api.fetch_class_schedule("1151", "2BBCS1", "zh")
                mock_post.assert_awaited_once_with(
                    "CourseSchedule",
                    {"Semester": "1151", "Language": "zh", "EduCode": "2BBCS1"},
                )

                await course_api.fetch_course_classes("1151", "cs1001301")
                await course_api.fetch_course_details("1151", "cs1001301", "zh")
                await course_api.fetch_seat_limit("1151", "cs1001301", "zh")
                await course_api.fetch_merge_courses("1151", "cs1001301", "zh")

                calls = [c.args + (c.kwargs.get("params"),) for c in mock_get.await_args_list]
                self.assertEqual(
                    calls,
                    [
                        ("courseclasses", {"semester": "1151", "course_no": "CS1001301"}),
                        ("coursedetials", {"semester": "1151", "course_no": "CS1001301", "language": "zh"}),
                        ("LimitOnTheNumber", {"semester": "1151", "courseNo": "CS1001301", "mylanguage": "zh"}),
                        ("MergeCourse", {"semester": "1151", "courseNo": "CS1001301", "mylanguage": "zh"}),
                    ],
                )

        asyncio.run(scenario())


class TestEduRequiredImportAndFiltering(unittest.TestCase):
    def setUp(self) -> None:
        self.sample_schedule = [
            # 防呆 1：CourseNo 為空字串的系統提醒列
            {
                "CourseNo": "",
                "CourseName": "",
                "RequireOption": "",
                "OpenClass": "",
                "Contents": "大一體育與英文請另至共同科查詢。",
            },
            # 必修、不分班
            {
                "CourseNo": "CS1001301",
                "CourseName": "計算機概論",
                "RequireOption": "R",
                "OpenClass": "",
                "Node": "M3,M4",
                "ClassRoomNo": "TR-211",
                "CourseTeacher": "王教授",
                "CreditPoint": "3",
            },
            # 必修、甲班
            {
                "CourseNo": "CS1002301",
                "CourseName": "程式設計(甲)",
                "RequireOption": "R",
                "OpenClass": "甲",
                "Node": "T2,T3",
                "ClassRoomNo": "IB-301",
                "CourseTeacher": "陳教授",
                "CreditPoint": "3",
            },
            # 必修、乙班（選甲班時應排除）
            {
                "CourseNo": "CS1002302",
                "CourseName": "程式設計(乙)",
                "RequireOption": "R",
                "OpenClass": "乙",
                "Node": "T2,T3",
                "ClassRoomNo": "IB-302",
                "CourseTeacher": "林教授",
                "CreditPoint": "3",
            },
            # 必修、甲乙合班（選甲班時應保留）
            {
                "CourseNo": "CS1003301",
                "CourseName": "離散數學",
                "RequireOption": "R",
                "OpenClass": "甲乙",
                "Node": "W6,W7",
                "ClassRoomNo": "TR-312",
                "CourseTeacher": "李教授",
                "CreditPoint": "3",
            },
            # 選修（RequireOption != "R"，應排除）
            {
                "CourseNo": "CS1999301",
                "CourseName": "進階選修專題",
                "RequireOption": "E",
                "OpenClass": "甲",
                "Node": "F3,F4",
                "ClassRoomNo": "TR-401",
                "CourseTeacher": "張教授",
                "CreditPoint": "3",
            },
        ]

    def test_filter_required_notices_and_open_class(self):
        required, notices = filter_edu_required_courses(self.sample_schedule, open_class="甲")
        self.assertEqual(notices, ["大一體育與英文請另至共同科查詢。"])
        self.assertEqual(
            [c["CourseNo"] for c in required],
            ["CS1001301", "CS1002301", "CS1003301"],
        )
        self.assertTrue(all(c["source"] == "required" for c in required))

    def test_filter_class_courses_keeps_electives_and_tags_source(self):
        courses, notices = filter_class_courses(self.sample_schedule, open_class="甲")
        self.assertEqual(notices, ["大一體育與英文請另至共同科查詢。"])
        # 甲班必修 3 門＋甲班選修 1 門，乙班必修排除；必修排前面
        self.assertEqual(
            [c["CourseNo"] for c in courses],
            ["CS1001301", "CS1002301", "CS1003301", "CS1999301"],
        )
        self.assertEqual(
            [c["source"] for c in courses],
            ["required", "required", "required", "elective"],
        )
        self.assertEqual([c["is_required"] for c in courses], [True, True, True, False])

    def test_fetch_class_timetable_counts_without_persisting(self):
        async def scenario():
            mock_fetch = AsyncMock(return_value=self.sample_schedule)
            res = await fetch_class_timetable(
                "user_42",
                "1152",
                "2BBCS1",
                open_class="甲",
                fetch_fn=mock_fetch,
            )
            mock_fetch.assert_awaited_once_with("1152", "2BBCS1")
            self.assertFalse(res["missing_edu_code"])
            self.assertEqual(res["total_required"], 3)
            self.assertEqual(res["total_elective"], 1)
            self.assertEqual(len(res["courses"]), 4)

            empty = await fetch_class_timetable(
                "user_unknown",
                "1152",
                "",
                fetch_fn=mock_fetch,
                settings_db_path=Path(tempfile.mkdtemp()) / "settings.db",
            )
            self.assertTrue(empty["missing_edu_code"])
            self.assertEqual(empty["courses"], [])

        asyncio.run(scenario())

    def test_import_edu_required_persists_and_renders_with_required_flag(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                store = TimetableStore(Path(tmp) / "timetables.json")
                mock_fetch = AsyncMock(return_value=self.sample_schedule)

                res = await import_edu_required(
                    "user_42",
                    "1151",
                    "2BBCS1",
                    open_class="甲",
                    store=store,
                    fetch_fn=mock_fetch,
                )
                mock_fetch.assert_awaited_once_with("1151", "2BBCS1")
                self.assertEqual(len(res["added"]), 3)
                self.assertEqual(res["notices"], ["大一體育與英文請另至共同科查詢。"])

                saved = store.get_courses("user_42")
                self.assertEqual(len(saved), 3)
                self.assertTrue(all(c.get("source") == "required" for c in saved))

                # 確認 timetable_renderer 能辨識 source=='required' 並順利繪圖
                self.assertTrue(render_normalize(saved[0])["is_required"])
                buf = render_weekly_timetable(saved, title="測試必修課表")
                self.assertTrue(buf.getvalue().startswith(b"\x89PNG\r\n\x1a\n"))

        asyncio.run(scenario())


class TestCourseDetailsSyllabusAndMergeEmbed(unittest.TestCase):
    def test_analyze_syllabus_uses_coursedetials_and_caches(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                base_course = {
                    "CourseNo": "CS3001301",
                    "CourseName": "作業系統",
                    "CourseTeacher": "王教授",
                    "Node": "M3,M4",
                    "Contents": "",
                }
                details_mock = AsyncMock(
                    return_value={
                        "CourseNo": "CS3001301",
                        "CourseGrading": "期中考 30%、期末考 40%、分組報告 30%",
                        "CourseOutline": "介紹行程排程、記憶體管理與檔案系統。",
                    }
                )
                llm_mock = AsyncMock(return_value="")

                res = await analyze_syllabus(
                    base_course,
                    cache_dir=Path(tmp),
                    details_fn=details_mock,
                    llm_fn=llm_mock,
                )
                details_mock.assert_awaited_once_with(COURSE_SEMESTER, "CS3001301")
                self.assertTrue(res["used_details_api"])
                self.assertTrue(res["has_midterm"])
                self.assertTrue(res["has_final"])
                self.assertTrue(res["has_group_project"])
                self.assertEqual(len(res["grading"]), 3)

                embed = create_syllabus_embed(
                    base_course,
                    res,
                    merge_courses=[{"CourseNo": "CS3001302", "CourseName": "作業系統(合開)", "DeptName": "資工系"}],
                    course_classes=[{"ClassName": "四資工三甲"}, {"ClassName": "四資工三乙"}],
                )
                field_map = {f.name: f.value for f in embed.fields}
                self.assertIn("🏫 開課班級", field_map)
                self.assertIn("四資工三甲", field_map["🏫 開課班級"])
                self.assertIn("🔗 合開課程", field_map)
                self.assertIn("CS3001302", field_map["🔗 合開課程"])
                self.assertIn("coursedetials", embed.footer.text)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
