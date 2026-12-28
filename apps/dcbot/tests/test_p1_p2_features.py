import asyncio
from datetime import datetime
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from candidate_planner import (
    MAX_CANDIDATES,
    CandidateStore,
    SchedulePrefs,
    generate_top_combinations,
)
import monitor
import morning_push
from timetable_service import TimetableStore
from ui_views import ScheduleCombinatorView, SettingsDashboardView
from user_settings import (
    get_user_settings,
    upsert_user_settings,
    validate_daily_push_time,
)


def _make_interaction(user_id: int = 42) -> MagicMock:
    inter = MagicMock()
    inter.user = MagicMock()
    inter.user.id = user_id
    inter.response = MagicMock()
    inter.response.edit_message = AsyncMock()
    inter.response.send_message = AsyncMock()
    inter.response.send_modal = AsyncMock()
    return inter


class TestP1CandidatePlannerAndCombinator(unittest.TestCase):
    def test_candidate_store_limit_and_crud(self):
        store = CandidateStore(storage_path=None)
        for i in range(MAX_CANDIDATES):
            ok, _ = store.add_candidate(
                "u1",
                {"CourseNo": f"CS{i:03d}", "CourseName": f"課{i}", "Node": f"M{(i % 8) + 1}"},
                semester="1151",
            )
            self.assertTrue(ok)
        ok_over, msg = store.add_candidate("u1", {"CourseNo": "CS999", "CourseName": "超額", "Node": "T1"}, semester="1151")
        self.assertFalse(ok_over)
        self.assertIn("15", msg)
        self.assertTrue(store.remove_candidate("u1", "CS000", semester="1151"))
        self.assertEqual(len(store.list_candidates("u1", semester="1151")), MAX_CANDIDATES - 1)
        self.assertEqual(store.clear_candidates("u1", semester="1151"), MAX_CANDIDATES - 1)

    def test_generate_top_combinations_preferences_and_diversity(self):
        candidates = [
            {"course_no": "C_EARLY", "course_name": "早八微積分", "node": "M1,M2", "credit": 2},
            {"course_no": "C_LUNCH", "course_name": "午休通識", "node": "T5", "credit": 2},
            {"course_no": "C_FRI", "course_name": "週五體育", "node": "F3,F4", "credit": 1},
            {"course_no": "C_GOOD1", "course_name": "週二下午課", "node": "T6,T7", "credit": 3},
            {"course_no": "C_GOOD2", "course_name": "週二早課衝突版", "node": "T6,T7", "credit": 3},
            {"course_no": "C_REQ", "course_name": "必排演算法", "node": "W3,W4", "credit": 3, "priority": "required"},
        ]
        prefs = SchedulePrefs(avoid_early=True, keep_lunch=True, free_friday=True, compact=True)
        combos = generate_top_combinations(candidates, prefs=prefs, top_k=3)
        self.assertGreaterEqual(len(combos), 2)
        # 必排課必須出現在第一名組合中
        self.assertIn("C_REQ", combos[0]["course_nos"])
        # C_GOOD1 與 C_GOOD2 衝堂，不應同時出現
        for c in combos:
            self.assertFalse({"C_GOOD1", "C_GOOD2"}.issubset(set(c["course_nos"])))

    def test_schedule_combinator_view_layout_and_apply(self):
        async def scenario():
            tt_store = TimetableStore(storage_path=None, supabase=None, auto_supabase=False)
            cand_store = CandidateStore(storage_path=None)
            cand_store.add_candidate(42, {"CourseNo": "CS101", "CourseName": "資結", "Node": "M3,M4"}, semester="1151")
            cand_store.add_candidate(42, {"CourseNo": "GE101", "CourseName": "通識", "Node": "T6,T7"}, semester="1151")

            view = ScheduleCombinatorView(42, semester="1151", timetable_store=tt_store, candidate_store=cand_store)
            # 驗證每排最多 3 顆按鈕
            row_counts: dict[int, int] = {}
            for item in view.children:
                r = item.row if item.row is not None else 0
                row_counts[r] = row_counts.get(r, 0) + 1
            for r, cnt in row_counts.items():
                self.assertLessEqual(cnt, 3, f"Row {r} has {cnt} items")

            btns = {b.label: b for b in view.children if isinstance(b, discord.ui.Button)}
            inter_pref = _make_interaction(42)
            await btns["🌅 避開早八"].callback(inter_pref)
            self.assertTrue(view.prefs.avoid_early)
            inter_pref.response.edit_message.assert_awaited_once()

            inter_apply = _make_interaction(42)
            await btns["✅ 套用這組"].callback(inter_apply)
            inter_apply.response.send_message.assert_awaited_once()
            saved = tt_store.get_courses("42", semester="1151")
            self.assertGreaterEqual(len(saved), 1)

        asyncio.run(scenario())


class TestP2MonitorAndMorningPush(unittest.TestCase):
    def test_tiered_monitor_interval_and_backoff(self):
        self.assertEqual(monitor.get_monitor_interval_seconds("peak", jitter_ratio=0.0), 45.0)
        self.assertEqual(monitor.get_monitor_interval_seconds("normal", jitter_ratio=0.0), 120.0)
        self.assertEqual(monitor.get_monitor_interval_seconds("offpeak", jitter_ratio=0.0), 600.0)
        # 熔斷指數退避
        backed = monitor.get_monitor_interval_seconds("normal", consecutive_failures=4, jitter_ratio=0.0)
        self.assertGreater(backed, 120.0)
        self.assertLessEqual(backed, monitor.MAX_BACKOFF_SECONDS)
        # 抖動落在合理區間
        jittered = monitor.get_monitor_interval_seconds("normal", jitter_ratio=0.15)
        self.assertGreaterEqual(jittered, 100.0)
        self.assertLessEqual(jittered, 140.0)

    def test_morning_push_formatting_dispatch_and_dm_blocked(self):
        courses = [
            {"course_no": "CS101", "course_name": "資料結構", "node": "M3,M4", "room": "TR-211"},
            {"course_no": "GE101", "course_name": "通識", "node": "W6,W7", "room": "IB-101"},
        ]
        # 週末與無課日靜音
        self.assertIsNone(morning_push.format_morning_timetable_dm(courses, "S"))
        self.assertIsNone(morning_push.format_morning_timetable_dm(courses, "U"))
        self.assertIsNone(morning_push.format_morning_timetable_dm(courses, "T"))
        # 有課日輸出純文字課表
        msg = morning_push.format_morning_timetable_dm(courses, "M")
        self.assertIsNotNone(msg)
        self.assertIn("資料結構", msg)
        self.assertIn("TR-211", msg)

        self.assertEqual(validate_daily_push_time("07:30"), "07:30")
        self.assertEqual(validate_daily_push_time("關閉"), "")
        with self.assertRaises(ValueError):
            validate_daily_push_time("09:00")

        async def scenario():
            morning_push._SENT_TODAY.clear()
            with tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "bot.db"
                tt_store = TimetableStore(storage_path=None, supabase=None, auto_supabase=False)
                tt_store.import_courses("101", courses, semester="1151")
                tt_store.import_courses("102", courses, semester="1151")
                upsert_user_settings("101", daily_push_time="07:30", semester="1151", db_path=db_path)
                upsert_user_settings("102", daily_push_time="07:30", semester="1151", db_path=db_path)

                ok_user = MagicMock()
                ok_user.send = AsyncMock()
                blocked_user = MagicMock()
                fake_resp = MagicMock()
                fake_resp.status = 403
                blocked_user.send = AsyncMock(side_effect=discord.Forbidden(fake_resp, "Cannot send messages"))

                fake_bot = MagicMock()
                fake_bot.get_user.side_effect = lambda uid: ok_user if uid == 101 else blocked_user

                # 週一 07:30 台北時間
                monday_0730 = datetime(2026, 12, 14, 7, 30, tzinfo=morning_push.TAIPEI_TZ)
                sent = await morning_push.dispatch_morning_push_tick(
                    fake_bot,
                    timetable_store=tt_store,
                    now_dt=monday_0730,
                    db_path=db_path,
                )
                self.assertEqual(sent, 1)
                ok_user.send.assert_awaited_once()
                # 102 被標記 dm_blocked=True
                self.assertTrue(get_user_settings("102", db_path=db_path)["dm_blocked"])

                # 同日重複 tick 不應重複發送
                sent_again = await morning_push.dispatch_morning_push_tick(
                    fake_bot,
                    timetable_store=tt_store,
                    now_dt=monday_0730,
                    db_path=db_path,
                )
                self.assertEqual(sent_again, 0)

        asyncio.run(scenario())

    def test_settings_dashboard_daily_push_cycle_button(self):
        async def scenario():
            view = SettingsDashboardView(author_id=42, semester="1151")
            btns = {b.label: b for b in view.children if isinstance(b, discord.ui.Button)}
            self.assertIn("⏰ 早安課表推播", btns)

            inter = _make_interaction(42)
            with (
                patch("user_settings.get_user_settings", return_value={"daily_push_time": ""}),
                patch("user_settings.upsert_user_settings", return_value={"daily_push_time": "07:00", "dm_blocked": False}) as mock_up,
            ):
                await btns["⏰ 早安課表推播"].callback(inter)
            mock_up.assert_called_once_with("42", daily_push_time="07:00", dm_blocked=False)
            inter.response.edit_message.assert_awaited_once()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
