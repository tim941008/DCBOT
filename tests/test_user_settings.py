import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from course_search import parse_query_rules, query_from_parsed, search_courses
from timetable_service import TimetableStore, import_edu_required
from user_settings import (
    delete_user_settings,
    get_user_settings,
    upsert_user_settings,
    validate_student_id_suffix,
)


class TestUserSettingsCRUDAndValidation(unittest.TestCase):
    def test_crud_and_partial_upsert(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "nested_data" / "bot.db"
            self.assertIsNone(get_user_settings("u1", db_path=db_path))

            saved = upsert_user_settings(
                "u1",
                edu_code="2BBCS1",
                dept_label="資工系 / 大學部 / 一年級 (2BBCS1)",
                open_class="甲",
                student_id_suffix="08",
                grade="1",
                db_path=db_path,
            )
            self.assertTrue(db_path.exists())
            self.assertEqual(saved["edu_code"], "2BBCS1")
            self.assertEqual(saved["open_class"], "甲")
            self.assertEqual(saved["student_id_suffix"], "08")
            self.assertEqual(saved["grade"], "1")
            self.assertFalse(saved["exclude_external"])

            # 部分更新 exclude_external 不應覆蓋原本學籍欄位
            updated = upsert_user_settings("u1", exclude_external=True, db_path=db_path)
            self.assertTrue(updated["exclude_external"])
            self.assertEqual(updated["edu_code"], "2BBCS1")
            self.assertEqual(updated["student_id_suffix"], "08")

            fetched = get_user_settings("u1", db_path=db_path)
            self.assertEqual(fetched["edu_code"], "2BBCS1")
            self.assertTrue(fetched["exclude_external"])

            # 設為「不分班」會存成空字串
            no_cls = upsert_user_settings("u1", open_class="不分班", db_path=db_path)
            self.assertEqual(no_cls["open_class"], "")

            # 刪除
            self.assertTrue(delete_user_settings("u1", db_path=db_path))
            self.assertFalse(delete_user_settings("u1", db_path=db_path))
            self.assertIsNone(get_user_settings("u1", db_path=db_path))

    def test_student_id_suffix_validation(self):
        self.assertEqual(validate_student_id_suffix(""), "")
        self.assertEqual(validate_student_id_suffix(None), "")
        self.assertEqual(validate_student_id_suffix("08"), "08")
        self.assertEqual(validate_student_id_suffix("０８"), "08")

        for bad in ("8", "123", "ab", "0a", "B11215008"):
            with self.assertRaises(ValueError):
                validate_student_id_suffix(bad)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "bot.db"
            with self.assertRaises(ValueError):
                upsert_user_settings("u_bad", student_id_suffix="7", db_path=db_path)


class TestUserSettingsIntegration(unittest.TestCase):
    def test_import_edu_required_uses_saved_settings_without_args(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "data" / "bot.db"
                tt_path = Path(tmp) / "timetables.json"
                store = TimetableStore(tt_path)

                # 未設定且無參數 -> missing_edu_code=True
                empty_res = await import_edu_required(
                    "u_empty",
                    "1151",
                    store=store,
                    settings_db_path=db_path,
                )
                self.assertTrue(empty_res["missing_edu_code"])

                # 先設定個人學籍（甲班、後兩碼 07 -> 7 % 3 == 1）
                upsert_user_settings(
                    "u_saved",
                    edu_code="1BBCH1",
                    dept_label="化工系 / 大學部 / 一年級 (1BBCH1)",
                    open_class="甲",
                    student_id_suffix="07",
                    grade="1",
                    db_path=db_path,
                )

                mock_rows = [
                    {"CourseNo": "CH1001301", "CourseName": "普通化學(甲)", "RequireOption": "R", "OpenClass": "甲", "Node": "M3,M4", "Contents": ""},
                    {"CourseNo": "CH1001302", "CourseName": "普通化學(乙)", "RequireOption": "R", "OpenClass": "乙", "Node": "M3,M4", "Contents": ""},
                    {"CourseNo": "CH175A001", "CourseName": "化學實習(上)", "RequireOption": "R", "OpenClass": "", "Node": "T6,T7", "Contents": "學號除3整除"},
                    {"CourseNo": "CH175A002", "CourseName": "化學實習(上)", "RequireOption": "R", "OpenClass": "", "Node": "W6,W7", "Contents": "學號除3餘1"},
                ]
                mock_fetch = AsyncMock(return_value=mock_rows)

                # 不帶任何選填參數直接匯入
                res = await import_edu_required(
                    "u_saved",
                    "1151",
                    store=store,
                    fetch_fn=mock_fetch,
                    settings_db_path=db_path,
                )
                mock_fetch.assert_awaited_once_with("1151", "1BBCH1")
                self.assertFalse(res["missing_edu_code"])
                self.assertEqual(res["edu_code"], "1BBCH1")
                self.assertEqual(res["open_class"], "甲")
                self.assertEqual(res["student_id_suffix"], "07")
                self.assertEqual([c["course_no"] for c in res["added"]], ["CH1001301", "CH175A002"])
                self.assertEqual(len(res["filtered_out"]), 1)

        asyncio.run(scenario())

    def test_personalized_search_exclude_external_and_grade_pe_ranking(self):
        courses = [
            {"CourseNo": "PE112A001", "CourseName": "體育(羽球)", "Node": "M3,M4", "ChooseStudent": 10, "Restrict2": "30"},
            {"CourseNo": "PE111A001", "CourseName": "體育(大一)", "Node": "M3,M4", "ChooseStudent": 10, "Restrict2": "30"},
            {"CourseNo": "3T1110001", "CourseName": "體育(台大羽球)", "Node": "M3,M4", "ChooseStudent": 10, "Restrict2": "30"},
        ]
        parsed = parse_query_rules("體育")

        # 大一（grade="1"）+ 排除外校 -> PE111 排第一，且排除 3T
        q_freshman = query_from_parsed(parsed, exclude_external=True, user_grade="1")
        res_f = search_courses(courses, q_freshman)
        self.assertEqual([c["CourseNo"] for c in res_f], ["PE111A001", "PE112A001"])

        # 大二（grade="2"）+ 排除外校 -> PE112 排第一
        q_sophomore = query_from_parsed(parsed, exclude_external=True, user_grade="2")
        res_s = search_courses(courses, q_sophomore)
        self.assertEqual([c["CourseNo"] for c in res_s], ["PE112A001", "PE111A001"])


if __name__ == "__main__":
    unittest.main()
