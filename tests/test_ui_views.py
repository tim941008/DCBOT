import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import monitor
from ui_views import CourseSearchView, CourseSyllabusButton, CourseTrackToggleButton


def _make_course(course_no: str, name: str, enrolled: int, capacity: int) -> dict:
    return {
        "CourseNo": course_no,
        "CourseName": name,
        "CourseTeacher": "測試老師",
        "Node": "M3,M4",
        "ChooseStudent": enrolled,
        "Restrict2": capacity,
    }


def _make_interaction(user_id: int) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = MagicMock()
    interaction.user.id = user_id
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


class TestCourseSearchView(unittest.TestCase):
    def setUp(self) -> None:
        self.courses = [
            _make_course("CS1001", "程式設計", 50, 50),      # full
            _make_course("CS1002", "資料結構", 30, 50),      # available
            _make_course("CS1003", "演算法", 60, 60),        # full
            _make_course("CS1004", "作業系統", 10, 9999),    # unlimited -> available
            _make_course("CS1005", "計算機組織", 40, 40),    # full
            _make_course("CS1006", "資料庫系統", 25, 60),    # available (page 2)
        ]

    def _run(self, coro):
        return asyncio.run(coro)

    def test_pagination_and_controls(self):
        async def scenario():
            view = CourseSearchView(
                supabase=MagicMock(),
                courses=self.courses,
                author_id=1001,
                keyword="資工",
                page=0,
                page_size=5,
            )
            self.assertEqual(view.total_pages, 2)
            self.assertEqual(len(view.current_page_courses), 5)

            labels = [item.label for item in view.children if isinstance(item, discord.ui.Button)]
            self.assertIn("上一頁", labels)
            self.assertIn("第 1 / 2 頁", labels)
            self.assertIn("下一頁", labels)
            self.assertIn("⚪ 只看有空位：關", labels)

            prev_btn = next(b for b in view.children if getattr(b, "label", "") == "上一頁")
            page_btn = next(b for b in view.children if getattr(b, "label", "").startswith("第 "))
            next_btn = next(b for b in view.children if getattr(b, "label", "") == "下一頁")
            self.assertTrue(prev_btn.disabled)
            self.assertTrue(page_btn.disabled)
            self.assertFalse(next_btn.disabled)

            # Go to next page
            inter = _make_interaction(1001)
            await next_btn.callback(inter)
            self.assertEqual(view.page, 1)
            self.assertEqual(len(view.current_page_courses), 1)
            inter.response.edit_message.assert_awaited_once()
            new_labels = [item.label for item in view.children if isinstance(item, discord.ui.Button)]
            self.assertIn("第 2 / 2 頁", new_labels)

        self._run(scenario())

    def test_only_available_toggle_and_empty_state(self):
        async def scenario():
            view = CourseSearchView(
                supabase=MagicMock(),
                courses=self.courses,
                author_id=1001,
                keyword="資工",
                page=1,
                page_size=5,
            )
            self.assertEqual(view.page, 1)

            avail_btn = next(b for b in view.children if getattr(b, "label", "").startswith("⚪"))
            inter = _make_interaction(1001)
            await avail_btn.callback(inter)

            self.assertTrue(view.only_available)
            self.assertEqual(view.page, 0)
            self.assertEqual(
                [c["CourseNo"] for c in view.filtered_courses],
                ["CS1002", "CS1004", "CS1006"],
            )
            new_avail_btn = next(b for b in view.children if "只看有空位" in getattr(b, "label", ""))
            self.assertEqual(new_avail_btn.label, "🟢 只看有空位：開")
            self.assertEqual(new_avail_btn.style, discord.ButtonStyle.success)
            self.assertIn("只看有空位", view.build_content())

            # All-full courses should not crash when toggling only_available
            full_only_view = CourseSearchView(
                supabase=MagicMock(),
                courses=[_make_course("CS9999", "爆滿課", 50, 50)],
                author_id=1001,
                keyword="爆滿",
            )
            full_btn = next(b for b in full_only_view.children if "只看有空位" in getattr(b, "label", ""))
            await full_btn.callback(_make_interaction(1001))
            self.assertEqual(full_only_view.filtered_courses, [])
            self.assertEqual(full_only_view.total_pages, 1)
            self.assertIn("尚無有空位的課程", full_only_view.build_content())

        self._run(scenario())

    def test_track_toggle_and_monitor_cache_cleanup(self):
        async def scenario():
            supabase = MagicMock()
            user_id_int = 42
            user_id_str = str(user_id_int)
            course_no = "CS1001"
            key = (user_id_str, course_no)

            view = CourseSearchView(
                supabase=supabase,
                courses=self.courses[:2],
                author_id=user_id_int,
                keyword="資工",
            )

            # Non-author is rejected
            other_inter = _make_interaction(9999)
            track_btn = next(
                b for b in view.children
                if isinstance(b, CourseTrackToggleButton) and b.course_no == course_no
            )
            await track_btn.callback(other_inter)
            other_inter.response.send_message.assert_awaited_once()
            self.assertNotIn(course_no, view.tracked_course_nos)

            # Track course
            monitor.notified_records.add(key)
            monitor.last_remaining[key] = 0
            with (
                patch("ui_views.get_tracking_record", return_value=None) as mock_get,
                patch("ui_views.insert_tracking_record", return_value=True) as mock_insert,
            ):
                inter = _make_interaction(user_id_int)
                await track_btn.callback(inter)
                mock_get.assert_called_once_with(supabase, user_id_str, course_no)
                mock_insert.assert_called_once_with(supabase, user_id_str, course_no, "程式設計")
                self.assertIn(course_no, view.tracked_course_nos)
                self.assertNotIn(key, monitor.notified_records)
                self.assertNotIn(key, monitor.last_remaining)
                inter.response.edit_message.assert_awaited_once()
                inter.followup.send.assert_awaited_once()

            # Button label updated to untrack
            untrack_btn = next(
                b for b in view.children
                if isinstance(b, CourseTrackToggleButton) and b.course_no == course_no
            )
            self.assertEqual(untrack_btn.label, f"🔕 取消追蹤 {course_no}")

            # Untrack course
            monitor.notified_records.add(key)
            monitor.last_remaining[key] = 2
            with (
                patch("ui_views.get_tracking_record", return_value={"course_no": course_no}),
                patch("ui_views.delete_tracking_record", return_value=True) as mock_delete,
            ):
                inter2 = _make_interaction(user_id_int)
                await untrack_btn.callback(inter2)
                mock_delete.assert_called_once_with(supabase, user_id_str, course_no)
                self.assertNotIn(course_no, view.tracked_course_nos)
                self.assertNotIn(key, monitor.notified_records)
                self.assertNotIn(key, monitor.last_remaining)

        self._run(scenario())

    def test_pending_tracks_prevents_double_click(self):
        async def scenario():
            view = CourseSearchView(
                supabase=MagicMock(),
                courses=self.courses[:1],
                author_id=1001,
                keyword="資工",
            )
            view._pending_tracks.add("CS1001")
            track_btn = next(b for b in view.children if isinstance(b, CourseTrackToggleButton))
            inter = _make_interaction(1001)
            with patch("ui_views.insert_tracking_record") as mock_insert:
                await track_btn.callback(inter)
                mock_insert.assert_not_called()
                inter.response.send_message.assert_awaited_once()

        self._run(scenario())

    def test_syllabus_callback_buttons(self):
        async def scenario():
            cb = AsyncMock()
            view = CourseSearchView(
                supabase=MagicMock(),
                courses=self.courses[:2],
                author_id=1001,
                keyword="資工",
                on_syllabus_click=cb,
            )
            syllabus_btns = [b for b in view.children if isinstance(b, CourseSyllabusButton)]
            self.assertEqual(len(syllabus_btns), 2)
            inter = _make_interaction(1001)
            await syllabus_btns[0].callback(inter)
            cb.assert_awaited_once_with(inter, self.courses[0])

        self._run(scenario())


if __name__ == "__main__":
    unittest.main()
