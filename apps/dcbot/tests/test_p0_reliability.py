import asyncio
import os
import re
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import bot as bot_mod
import telemetry
from timetable_service import TimetableStore
from ui_views import (
    CourseSearchView,
    HelpView,
    IssueReportModal,
    PersistentCourseActionButton,
    TimetableDashboardView,
    _ACTIVE_COURSE_VIEW_MESSAGE_IDS,
    build_help_embed,
    configure_persistent_runtime,
)


def _make_interaction(user_id: int = 42, message_id: int = 777) -> MagicMock:
    inter = MagicMock()
    inter.user = MagicMock()
    inter.user.id = user_id
    inter.user.display_name = "測試同學"
    inter.message = MagicMock()
    inter.message.id = message_id
    inter.client = None
    inter.response = MagicMock()
    inter.response.is_done = MagicMock(return_value=False)
    inter.response.defer = AsyncMock()
    inter.response.send_message = AsyncMock()
    inter.response.send_modal = AsyncMock()
    inter.followup = MagicMock()
    inter.followup.send = AsyncMock()
    return inter


class TestP0ReliabilityAndUX(unittest.TestCase):
    def test_voice_gating_hides_commands_and_ui_when_disabled(self):
        with patch.dict(os.environ, {"ENABLE_VOICE": "false"}):
            embed = build_help_embed("home")
            self.assertEqual(embed.fields[0].name, "指令（8）")
            cmds_field = embed.fields[0].value
            self.assertNotIn("/音樂", cmds_field)
            self.assertNotIn("/語音", cmds_field)

            async def check_view():
                view = TimetableDashboardView(author_id=42, semester="1151")
                labels = {b.label for b in view.children if isinstance(b, discord.ui.Button)}
                self.assertNotIn("🔊 念今日課表", labels)

            asyncio.run(check_view())

            fake_tree = MagicMock()
            fake_tree.remove_command.side_effect = lambda name: MagicMock(name=name)
            removed = bot_mod.sync_voice_command_visibility(fake_tree)
            self.assertEqual(removed, ["音樂", "語音"])

    def test_persistent_course_action_button_after_restart_and_active_guard(self):
        async def scenario():
            store = TimetableStore(storage_path=None, supabase=None, auto_supabase=False)
            configure_persistent_runtime(supabase=None, timetable_store=store, on_syllabus_click=None)

            # 1. 活躍中的 CourseSearchView 會註冊 message.id，DynamicItem 應讓位避免重複執行
            course = {"CourseNo": "CS1010301", "CourseName": "資料結構", "Node": "M3,M4", "ChooseStudent": 10, "Restrict2": "50"}
            live_view = CourseSearchView(None, [course], author_id=42, keyword="資料結構", semester="1151", timetable_store=store)
            msg = MagicMock()
            msg.id = 9001
            msg.edit = AsyncMock()
            live_view.message = msg
            self.assertIn(9001, _ACTIVE_COURSE_VIEW_MESSAGE_IDS)

            cid = "v1:course:timetable:1151:CS1010301"
            match = re.fullmatch(PersistentCourseActionButton.__discord_ui_compiled_template__, cid)
            self.assertIsNotNone(match)
            inter_live = _make_interaction(42, message_id=9001)
            dyn_btn = await PersistentCourseActionButton.from_custom_id(inter_live, discord.ui.Button(custom_id=cid), match)
            self.assertFalse(await dyn_btn.interaction_check(inter_live))

            # 2. 逾時或重啟後，message.id 不再活躍 -> DynamicItem 接手並寫入個人課表
            await live_view.on_timeout()
            self.assertNotIn(9001, _ACTIVE_COURSE_VIEW_MESSAGE_IDS)
            self.assertTrue(await dyn_btn.interaction_check(inter_live))

            with patch("course_api.fetch_course_data", new=AsyncMock(return_value=[course])):
                await dyn_btn.callback(inter_live)

            saved = store.get_courses("42", semester="1151")
            self.assertEqual([c["course_no"] for c in saved], ["CS1010301"])
            inter_live.followup.send.assert_awaited_once()
            self.assertIn("加入", inter_live.followup.send.call_args.args[0])

        asyncio.run(scenario())

    def test_search_query_cache_and_freshness_note(self):
        async def scenario():
            bot_mod._PARSE_QUERY_CACHE.clear()
            with patch.object(bot_mod, "parse_course_query", new=AsyncMock(return_value={"course_name": "微積分"})) as mock_parse:
                r1 = await bot_mod._cached_parse_course_query("微積分")
                r2 = await bot_mod._cached_parse_course_query("  微積分 ")
                self.assertEqual(r1["course_name"], "微積分")
                self.assertEqual(r2["course_name"], "微積分")
                mock_parse.assert_awaited_once()

            course = {"CourseNo": "MA101", "CourseName": "微積分", "Node": "M1,M2", "ChooseStudent": 10, "Restrict2": "50"}
            view = CourseSearchView(
                None,
                [course],
                author_id=42,
                keyword="微積分",
                freshness_note="即時 API 查詢（更新於剛剛 · 0.4s）",
            )
            self.assertIn("即時 API 查詢", view.build_content())

        asyncio.run(scenario())

    def test_help_issue_report_modal_and_telemetry(self):
        async def scenario():
            telemetry.clear_recent_events()
            view = HelpView(initial_page="home")
            btns = {b.label: b for b in view.children if isinstance(b, discord.ui.Button)}
            self.assertIn("🐛 回報問題", btns)

            inter = _make_interaction(55)
            await btns["🐛 回報問題"].callback(inter)
            inter.response.send_modal.assert_awaited_once()
            modal = inter.response.send_modal.call_args.args[0]
            self.assertIsInstance(modal, IssueReportModal)

            modal.category_input._value = "錯誤回報"
            modal.detail_input._value = "測試回報內容"
            inter_submit = _make_interaction(55)
            await modal.on_submit(inter_submit)
            inter_submit.response.send_message.assert_awaited_once()

            events = telemetry.get_recent_events(5)
            self.assertTrue(any(e["event"] == "issue_report" and e["user_id"] == "55" for e in events))

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
