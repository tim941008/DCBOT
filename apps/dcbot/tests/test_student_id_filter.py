import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from course_search import (
    extract_student_id_rule,
    matches_student_id,
    normalize_student_id_suffix,
)
from formatters import format_course_card
from timetable_service import TimetableStore, import_edu_required


class TestStudentIdRuleParser(unittest.TestCase):
    def test_mod_rules_halfwidth_and_fullwidth(self):
        rule_r1 = extract_student_id_rule("限化工系／學號除3餘1")
        self.assertIsNotNone(rule_r1)
        self.assertEqual((rule_r1["divisor"], rule_r1["remainder"]), (3, 1))
        self.assertTrue(matches_student_id("學號除3餘1", "07"))
        self.assertFalse(matches_student_id("學號除3餘1", "08"))
        self.assertFalse(matches_student_id("學號除3餘1", "09"))

        # 除3餘0 與 除3整除
        self.assertTrue(matches_student_id("學號除以3餘0", "09"))
        self.assertFalse(matches_student_id("學號除以3餘0", "10"))
        self.assertTrue(matches_student_id("限45人／學號除3整除", "06"))
        self.assertFalse(matches_student_id("限45人／學號除3整除", "07"))

        # 全形數字支援
        self.assertTrue(matches_student_id("學號除３餘１", "０７"))
        self.assertFalse(matches_student_id("學號除３餘１", "０８"))
        self.assertEqual(normalize_student_id_suffix("B11215008"), "08")
        self.assertEqual(normalize_student_id_suffix("７"), "07")

    def test_odd_and_even_rules(self):
        self.assertTrue(matches_student_id("不分系學號單號／英語授課", "13"))
        self.assertFalse(matches_student_id("不分系學號單號／英語授課", "14"))
        self.assertTrue(matches_student_id("學號單數／W10演算課", "01"))
        self.assertTrue(matches_student_id("學號雙號", "20"))
        self.assertTrue(matches_student_id("學號雙數／遴選不開放選修", "08"))
        self.assertFalse(matches_student_id("學號雙數／遴選不開放選修", "09"))

    def test_multiple_rules_and_no_restriction(self):
        # 真實 1151 物理實習格式：電資學士班學號雙數／電子系學號除4餘3
        multi = "電資學士班學號雙數／電子系學號除4餘3"
        self.assertTrue(matches_student_id(multi, "08"))   # 雙數
        self.assertTrue(matches_student_id(multi, "11"))   # 11 % 4 == 3
        self.assertFalse(matches_student_id(multi, "09"))  # 單數且 9 % 4 == 1

        # 無限制預設符合
        self.assertIsNone(extract_student_id_rule("英語授課／EMI課程"))
        self.assertTrue(matches_student_id("英語授課／EMI課程", "08"))


class TestStudentIdTimetableIntegrationAndCard(unittest.TestCase):
    def setUp(self) -> None:
        self.schedule_rows = [
            {
                "CourseNo": "CH1001301",
                "CourseName": "普通化學",
                "RequireOption": "R",
                "OpenClass": "",
                "Node": "M3,M4",
                "Contents": "共同必修",
            },
            {
                "CourseNo": "CH175A001",
                "CourseName": "化學實習(上)",
                "RequireOption": "R",
                "OpenClass": "",
                "Node": "T6,T7",
                "Contents": "限45人／學號除3整除",
            },
            {
                "CourseNo": "CH175A002",
                "CourseName": "化學實習(上)",
                "RequireOption": "R",
                "OpenClass": "",
                "Node": "W6,W7",
                "Contents": "限45人／學號除3餘1",
            },
            {
                "CourseNo": "CH175A003",
                "CourseName": "化學實習(上)",
                "RequireOption": "R",
                "OpenClass": "",
                "Node": "R6,R7",
                "Contents": "限45人／學號除3餘2",
            },
        ]

    def test_import_edu_required_filters_by_student_id_and_persists_suffix(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                store_path = Path(tmp) / "timetables.json"
                store = TimetableStore(store_path)
                mock_fetch = AsyncMock(return_value=self.schedule_rows)

                # 後兩碼 07 (7 % 3 == 1) -> 只匯入普通化學 + CH175A002
                res = await import_edu_required(
                    "u_chem",
                    "1151",
                    "1BBCH1",
                    student_id_suffix="07",
                    store=store,
                    fetch_fn=mock_fetch,
                )
                self.assertEqual(res["student_id_suffix"], "07")
                self.assertEqual([c["course_no"] for c in res["added"]], ["CH1001301", "CH175A002"])
                self.assertEqual(len(res["filtered_out"]), 2)
                self.assertEqual(res["needs_student_id"], [])

                # 重啟後仍記住 student_id_suffix == "07"
                reloaded = TimetableStore(store_path)
                self.assertEqual(reloaded.get_student_id_suffix("u_chem"), "07")

                # 未設學號後兩碼的新使用者 -> 僅匯入無分流課，並明確回傳 needs_student_id
                res_no_id = await import_edu_required(
                    "u_new",
                    "1151",
                    "1BBCH1",
                    store=reloaded,
                    fetch_fn=mock_fetch,
                )
                self.assertEqual([c["course_no"] for c in res_no_id["added"]], ["CH1001301"])
                self.assertEqual(len(res_no_id["needs_student_id"]), 3)

        asyncio.run(scenario())

    def test_format_course_card_shows_student_id_badge(self):
        course = {
            "CourseNo": "CH175A002",
            "CourseName": "化學實習(上)",
            "CourseTeacher": "陳教授",
            "Node": "W6,W7",
            "ChooseStudent": 10,
            "Restrict2": 45,
            "Contents": "限45人／學號除3餘1",
        }
        card_plain = format_course_card(course)
        self.assertIn("🎫 學號除3餘1", card_plain)

        card_match = format_course_card(course, student_id_suffix="07")
        self.assertIn("🎫 學號除3餘1（✅ 符合你的學號）", card_match)

        card_mismatch = format_course_card(course, student_id_suffix="08")
        self.assertIn("🎫 學號除3餘1（⚠️ 學號不符）", card_mismatch)


if __name__ == "__main__":
    unittest.main()
