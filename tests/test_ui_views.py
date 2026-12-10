import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import monitor
from ui_views import (
    AcademicOnboardingModal,
    CourseSearchView,
    CourseSyllabusButton,
    CourseTrackToggleButton,
    HELP_EMBED_BUILDERS,
    HelpView,
    OnboardingView,
    QuickTrySearchView,
    build_help_embed,
    build_onboarding_embed,
)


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
    interaction.response.defer = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.original_response = AsyncMock(return_value=MagicMock())
    interaction.edit_original_response = AsyncMock()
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
                patch("ui_views.monitor.register_tracking_subscription", return_value=True) as mock_local_reg,
            ):
                inter = _make_interaction(user_id_int)
                await track_btn.callback(inter)
                mock_get.assert_called_once_with(supabase, user_id_str, course_no)
                mock_insert.assert_called_once_with(supabase, user_id_str, course_no, "程式設計")
                mock_local_reg.assert_called_once_with(user_id_str, course_no, "程式設計")
                self.assertIn(course_no, view.tracked_course_nos)
                self.assertNotIn(key, monitor.notified_records)
                self.assertNotIn(key, monitor.last_remaining)
                inter.response.defer.assert_awaited_once()
                inter.edit_original_response.assert_awaited_once()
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
                patch("ui_views.monitor.unregister_tracking_subscription", return_value=True) as mock_local_unreg,
            ):
                inter2 = _make_interaction(user_id_int)
                await untrack_btn.callback(inter2)
                mock_delete.assert_called_once_with(supabase, user_id_str, course_no)
                mock_local_unreg.assert_called_once_with(user_id_str, course_no)
                self.assertNotIn(course_no, view.tracked_course_nos)
                self.assertNotIn(key, monitor.notified_records)
                self.assertNotIn(key, monitor.last_remaining)
                inter2.response.defer.assert_awaited_once()
                inter2.edit_original_response.assert_awaited_once()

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
            inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            cb.assert_awaited_once_with(inter, self.courses[0])

        self._run(scenario())

    def test_on_timeout_disables_buttons_and_edits_message(self):
        async def scenario():
            view = CourseSearchView(
                supabase=MagicMock(),
                courses=self.courses[:2],
                author_id=1001,
                keyword="資工",
            )
            msg = MagicMock()
            msg.edit = AsyncMock()
            view.message = msg

            await view.on_timeout()
            self.assertTrue(all(item.disabled for item in view.children if isinstance(item, discord.ui.Button)))
            msg.edit.assert_awaited_once()
            _, kwargs = msg.edit.call_args
            self.assertIn("已逾時", kwargs["content"])
            self.assertIs(kwargs["view"], view)

        self._run(scenario())

    def test_monitor_local_tracking_persistence_and_restore(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "tracking_subscriptions.json"
            self.assertTrue(
                monitor.register_tracking_subscription("u1", "cs1001", "程式設計", store_path=store_path)
            )
            loaded = monitor.load_local_tracking_subscriptions(store_path=store_path)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["user_id"], "u1")
            self.assertEqual(loaded[0]["course_no"], "CS1001")

            merged = monitor.get_all_tracking_records(None, store_path=store_path)
            self.assertEqual(len(merged), 1)

            self.assertTrue(
                monitor.unregister_tracking_subscription("u1", "CS1001", store_path=store_path)
            )
            self.assertEqual(monitor.load_local_tracking_subscriptions(store_path=store_path), [])


class TestHelpView(unittest.TestCase):
    def test_all_five_help_embeds_exist_and_render(self):
        expected_pages = ["home", "search", "monitor", "timetable", "chat_file"]
        self.assertEqual(list(HELP_EMBED_BUILDERS.keys()), expected_pages)
        for page in expected_pages:
            embed = build_help_embed(page)
            self.assertIsInstance(embed, discord.Embed)
            self.assertTrue(embed.title)
            self.assertTrue(embed.description)
            self.assertGreaterEqual(len(embed.fields), 2)

        # 未知分頁鍵值應安全 fallback 回 home
        self.assertEqual(build_help_embed("unknown").title, build_help_embed("home").title)

    def test_help_view_allows_any_user_to_switch_pages_and_disables_on_timeout(self):
        async def scenario():
            view = HelpView(initial_page="home")
            select = next(item for item in view.children if isinstance(item, discord.ui.Select))
            self.assertEqual(len(select.options), 5)

            # 成員 A 切換到 search
            inter_a = _make_interaction(1001)
            select._values = ["search"]
            await select.callback(inter_a)
            self.assertEqual(view.current_page, "search")
            inter_a.response.edit_message.assert_awaited_once()
            _, kwargs_a = inter_a.response.edit_message.call_args
            self.assertIn("智慧查課", kwargs_a["embed"].title)

            # 不同成員 B 也能直接切換到 chat_file（不限制互動者身分）
            inter_b = _make_interaction(9999)
            select._values = ["chat_file"]
            await select.callback(inter_b)
            self.assertEqual(view.current_page, "chat_file")
            inter_b.response.edit_message.assert_awaited_once()
            _, kwargs_b = inter_b.response.edit_message.call_args
            self.assertIn("讀檔", kwargs_b["embed"].title)

            # 逾時後自動停用選單並更新訊息
            msg = MagicMock()
            msg.edit = AsyncMock()
            view.message = msg
            await view.on_timeout()
            self.assertTrue(select.disabled)
            msg.edit.assert_awaited_once_with(view=view)

        asyncio.run(scenario())


class TestOnboardingAndGuildWelcome(unittest.TestCase):
    def test_build_onboarding_embed_and_view_buttons(self):
        embed = build_onboarding_embed()
        self.assertIsInstance(embed, discord.Embed)
        self.assertIn("選課就是要一起", embed.title)
        self.assertEqual(len(embed.fields), 3)

        async def scenario():
            view = OnboardingView(supabase=None, semester="1151")
            self.assertEqual(view.timeout, 86400.0)
            btns = [b for b in view.children if isinstance(b, discord.ui.Button)]
            self.assertEqual(len(btns), 3)

            # 按鈕 1：30 秒設定學籍 -> 開啟 Modal（不限互動者身分）
            inter1 = _make_interaction(111)
            await btns[0].callback(inter1)
            inter1.response.send_modal.assert_awaited_once()
            self.assertIsInstance(inter1.response.send_modal.call_args.args[0], AcademicOnboardingModal)

            # 按鈕 2：一鍵試玩智慧查課 -> 回覆 QuickTrySearchView（ephemeral）
            inter2 = _make_interaction(222)
            await btns[1].callback(inter2)
            inter2.response.send_message.assert_awaited_once()
            _, kw2 = inter2.response.send_message.call_args
            self.assertTrue(kw2["ephemeral"])
            self.assertIsInstance(kw2["view"], QuickTrySearchView)

            # 按鈕 3：完整指令指南 -> 回覆 HelpView（ephemeral）
            inter3 = _make_interaction(333)
            await btns[2].callback(inter3)
            inter3.response.send_message.assert_awaited_once()
            _, kw3 = inter3.response.send_message.call_args
            self.assertTrue(kw3["ephemeral"])
            self.assertIsInstance(kw3["view"], HelpView)

            # on_timeout 停用全部按鈕並編輯訊息
            msg = MagicMock()
            msg.edit = AsyncMock()
            view.message = msg
            await view.on_timeout()
            self.assertTrue(all(b.disabled for b in btns))
            msg.edit.assert_awaited_once_with(view=view)

        asyncio.run(scenario())

    def test_quick_try_search_view_runs_search_and_returns_cards(self):
        from course_search import SearchOutcome
        from timetable_service import TimetableStore

        async def scenario():
            fake_courses = [_make_course("CS1001301", "計算機概論", 10, 50)]
            store = TimetableStore(storage_path=None, supabase=None, auto_supabase=False)
            view = QuickTrySearchView(author_id=42, semester="1151", timetable_store=store)
            btns = [b for b in view.children if isinstance(b, discord.ui.Button)]
            self.assertEqual(len(btns), 3)

            inter = _make_interaction(42)
            with (
                patch("course_search.run_search", new=AsyncMock(return_value=SearchOutcome(fake_courses, True, 0.0))) as mock_search,
                patch("user_settings.get_user_settings", return_value=None),
            ):
                await btns[2].callback(inter)
                mock_search.assert_awaited_once()
                inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
                inter.followup.send.assert_awaited_once()
                _, kwargs = inter.followup.send.call_args
                self.assertIsInstance(kwargs["view"], CourseSearchView)
                self.assertIn("設定學籍", kwargs["content"])

        asyncio.run(scenario())

    def test_guild_welcome_channel_selection_and_forbidden_handling(self):
        from bot import pick_welcome_channel, send_guild_welcome

        def _make_channel(name: str, send_ok: bool, embed_ok: bool):
            ch = MagicMock()
            ch.name = name
            perms = MagicMock()
            perms.send_messages = send_ok
            perms.embed_links = embed_ok
            ch.permissions_for = MagicMock(return_value=perms)
            ch.send = AsyncMock(return_value=MagicMock())
            return ch

        async def scenario():
            # 1. system_channel 有權限時優先使用
            sys_ch = _make_channel("welcome", True, True)
            other_ch = _make_channel("general", True, True)
            guild1 = MagicMock()
            guild1.name = "測試群1"
            guild1.me = MagicMock()
            guild1.system_channel = sys_ch
            guild1.text_channels = [other_ch]
            self.assertIs(pick_welcome_channel(guild1), sys_ch)
            self.assertTrue(await send_guild_welcome(guild1))
            sys_ch.send.assert_awaited_once()

            # 2. system_channel 無 embed 權限時退回第一個可用文字頻道
            no_embed_sys = _make_channel("sys", True, False)
            fallback_ch = _make_channel("lobby", True, True)
            guild2 = MagicMock()
            guild2.name = "測試群2"
            guild2.me = MagicMock()
            guild2.system_channel = no_embed_sys
            guild2.text_channels = [_make_channel("readonly", False, False), fallback_ch]
            self.assertIs(pick_welcome_channel(guild2), fallback_ch)

            # 3. 發送時遇到 discord.Forbidden 應安全捕捉回傳 False 不崩潰
            forbidden_resp = MagicMock()
            forbidden_resp.status = 403
            forbidden_resp.reason = "Forbidden"
            fallback_ch.send = AsyncMock(side_effect=discord.Forbidden(forbidden_resp, "Missing Access"))
            self.assertFalse(await send_guild_welcome(guild2))

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
