import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord

import course_api
from formatters import format_course_card
from timetable_service import TimetableStore
from ui_views import (
    AcademicOnboardingModal,
    CourseSearchView,
    CourseSyllabusButton,
    CourseTimetableToggleButton,
    CourseTrackToggleButton,
    EduCodeSelectView,
    OnboardingPromptView,
)


def _make_interaction(user_id: int) -> MagicMock:
    inter = MagicMock(spec=discord.Interaction)
    inter.user = MagicMock()
    inter.user.id = user_id
    inter.response = MagicMock()
    inter.response.defer = AsyncMock()
    inter.response.send_message = AsyncMock()
    inter.response.edit_message = AsyncMock()
    inter.response.send_modal = AsyncMock()
    inter.response.is_done = MagicMock(return_value=False)
    inter.edit_original_response = AsyncMock()
    inter.followup = MagicMock()
    inter.followup.send = AsyncMock()
    return inter


class TestUxPolish(unittest.TestCase):
    def test_course_card_realtime_conflict_badge(self):
        personal = [
            {"course_no": "CS3001301", "course_name": "作業系統", "node": "M3,M4", "school": "NTUST"},
        ]
        conflicting = {
            "CourseNo": "EE2001301",
            "CourseName": "電路學",
            "CourseTeacher": "陳教授",
            "Node": "M4,M5",
            "ChooseStudent": 10,
            "Restrict2": 50,
        }
        non_conflicting = {
            "CourseNo": "GE1001301",
            "CourseName": "音樂鑑賞",
            "CourseTeacher": "林教授",
            "Node": "W6,W7",
            "ChooseStudent": 10,
            "Restrict2": 50,
        }

        card_conflict = format_course_card(conflicting, personal_courses=personal)
        self.assertIn("⚠️ 與《作業系統》衝堂", card_conflict)

        card_ok = format_course_card(non_conflicting, personal_courses=personal)
        self.assertIn("✅ 與目前課表無衝堂", card_ok)
        self.assertIn("本校 • ✅ 與目前課表無衝堂", card_ok)

    def test_course_card_general_dimension_badge(self):
        general = {
            "CourseNo": "GE1001301",
            "CourseName": "音樂鑑賞",
            "CourseTeacher": "林教授",
            "Node": "W6,W7",
            "Dimension": "C",
            "ChooseStudent": 10,
            "Restrict2": 50,
        }
        self.assertIn("🧭 向度C・文學與藝術", format_course_card(general))

        regular = dict(general, CourseNo="EE2001301", CourseName="電路學", Dimension="")
        self.assertNotIn("向度", format_course_card(regular))

    def test_timetable_toggle_button_add_and_remove(self):
        async def scenario():
            store = TimetableStore(storage_path=None, supabase=None, auto_supabase=False)
            courses = [
                {
                    "CourseNo": "CS3001301",
                    "CourseName": "作業系統",
                    "CourseTeacher": "王教授",
                    "Node": "M3,M4",
                    "CreditPoint": "3",
                    "ChooseStudent": 10,
                    "Restrict2": 50,
                }
            ]
            view = CourseSearchView(
                supabase=None,
                courses=courses,
                author_id=501,
                keyword="作業系統",
                personal_courses=[],
                timetable_store=store,
            )

            add_btn = next(b for b in view.children if isinstance(b, CourseTimetableToggleButton))
            self.assertIn("➕ 加入課表", add_btn.label)

            inter1 = _make_interaction(501)
            await add_btn.callback(inter1)
            inter1.response.defer.assert_awaited_once()
            inter1.edit_original_response.assert_awaited_once()
            inter1.followup.send.assert_awaited_once()
            self.assertIn("總學分約 **3**", inter1.followup.send.call_args.args[0])
            self.assertEqual([c["course_no"] for c in store.get_courses("501")], ["CS3001301"])
            self.assertEqual(store.get_courses("501")[0]["source"], "manual")

            # 按鈕切換為移出課表
            rem_btn = next(b for b in view.children if isinstance(b, CourseTimetableToggleButton))
            self.assertIn("➖ 移出課表", rem_btn.label)

            inter2 = _make_interaction(501)
            await rem_btn.callback(inter2)
            self.assertEqual(store.get_courses("501"), [])
            add_btn_again = next(b for b in view.children if isinstance(b, CourseTimetableToggleButton))
            self.assertIn("➕ 加入課表", add_btn_again.label)

        asyncio.run(scenario())

    def test_smart_rescue_when_only_available_returns_zero(self):
        async def scenario():
            full_courses = [
                {"CourseNo": "CS1001", "CourseName": "程式設計", "CourseTeacher": "A", "Node": "M3,M4", "ChooseStudent": 50, "Restrict2": 50},
                {"CourseNo": "CS1002", "CourseName": "資料結構", "CourseTeacher": "B", "Node": "T3,T4", "ChooseStudent": 60, "Restrict2": 60},
            ]
            view = CourseSearchView(
                supabase=None,
                courses=full_courses,
                author_id=888,
                keyword="資工",
                only_available=True,
            )
            self.assertEqual(view.filtered_courses, [])
            content = view.build_content()
            self.assertIn("共有 **2** 門", content)
            self.assertIn("全數額滿", content)

            rescue_btn = next(b for b in view.children if isinstance(b, discord.ui.Button))
            self.assertEqual(rescue_btn.label, "👀 顯示已額滿課程（可直接追蹤）")

            inter = _make_interaction(888)
            await rescue_btn.callback(inter)
            self.assertFalse(view.only_available)
            self.assertEqual(len(view.filtered_courses), 2)
            track_btns = [b for b in view.children if isinstance(b, CourseTrackToggleButton)]
            self.assertEqual(len(track_btns), 2)
            inter.response.edit_message.assert_awaited_once()

        asyncio.run(scenario())

    def test_colloquial_edu_code_resolution_and_onboarding_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "edu_tree_1151.json"
            cache_file.write_text(
                json.dumps(
                    {
                        "semester": "1151",
                        "entries": [
                            {"edu_code": "2BBCS3", "label": "資工系 / 大學部 / 三年級 (2BBCS3)", "dept_name": "資訊工程系(資工系)", "period_name": "大學部", "grade": "3"},
                            {"edu_code": "2BBEE1", "label": "電機系 / 大學部 / 一年級 (2BBEE1)", "dept_name": "電機工程系(電機系)", "period_name": "大學部", "grade": "1"},
                            {"edu_code": "2MMCS*", "label": "資工系 / 碩士班 / 不分年級 (2MMCS*)", "dept_name": "資訊工程系(資工系)", "period_name": "碩士班", "grade": "*"},
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            self.assertEqual(course_api.resolve_edu_code_from_text("資工三", cache_path=cache_file)["edu_code"], "2BBCS3")
            self.assertEqual(course_api.resolve_edu_code_from_text("電機一", cache_path=cache_file)["edu_code"], "2BBEE1")
            self.assertEqual(course_api.resolve_edu_code_from_text("資工碩", cache_path=cache_file)["edu_code"], "2MMCS*")

        async def scenario():
            view = OnboardingPromptView(author_id=123, semester="1151")
            btn = next(b for b in view.children if isinstance(b, discord.ui.Button))
            self.assertEqual(btn.label, "⚙️ 立即設定學籍並帶入必修")

            other = _make_interaction(999)
            await btn.callback(other)
            other.response.send_message.assert_awaited_once()
            other.response.send_modal.assert_not_awaited()

            owner = _make_interaction(123)
            await btn.callback(owner)
            owner.response.send_modal.assert_awaited_once()
            modal = owner.response.send_modal.call_args.args[0]
            self.assertIsInstance(modal, AcademicOnboardingModal)

        asyncio.run(scenario())

    def test_multi_candidate_edu_code_select_and_two_row_single_course_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "edu_tree_1151.json"
            cache_file.write_text(
                json.dumps(
                    {
                        "semester": "1151",
                        "entries": [
                            {"edu_code": "2BBCS1", "label": "資工系 / 大學部 / 一年級 (2BBCS1)", "dept_name": "資工系", "period_name": "大學部", "grade": "1"},
                            {"edu_code": "2BBCS3", "label": "資工系 / 大學部 / 三年級 (2BBCS3)", "dept_name": "資工系", "period_name": "大學部", "grade": "3"},
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            candidates = course_api.resolve_edu_code_candidates("資工", cache_path=cache_file)
            self.assertEqual([c["edu_code"] for c in candidates], ["2BBCS1", "2BBCS3"])

        async def scenario():
            # 驗證單筆課程時嚴格雙排佈局（row=0 導覽篩選，row=1 單課互動）
            single = [
                {
                    "CourseNo": "CS3001301",
                    "CourseName": "作業系統",
                    "CourseTeacher": "王教授",
                    "Node": "M3,M4",
                    "ChooseStudent": 10,
                    "Restrict2": 50,
                }
            ]
            view = CourseSearchView(
                supabase=None,
                courses=single,
                author_id=101,
                keyword="作業系統",
                on_syllabus_click=AsyncMock(),
            )
            rows = {item.row for item in view.children}
            self.assertEqual(rows, {0, 1})
            row1_types = {type(item) for item in view.children if item.row == 1}
            self.assertEqual(
                row1_types,
                {CourseTimetableToggleButton, CourseTrackToggleButton, CourseSyllabusButton},
            )

            # 驗證多重候選確認選單 View 結構
            select_view = EduCodeSelectView(
                author_id=101,
                candidates=[
                    {"edu_code": "2BBCS1", "label": "資工系 / 大學部 / 一年級 (2BBCS1)", "grade": "1"},
                    {"edu_code": "2BBCS3", "label": "資工系 / 大學部 / 三年級 (2BBCS3)", "grade": "3"},
                ],
                semester="1151",
            )
            select = next(item for item in select_view.children if isinstance(item, discord.ui.Select))
            self.assertEqual(len(select.options), 2)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
