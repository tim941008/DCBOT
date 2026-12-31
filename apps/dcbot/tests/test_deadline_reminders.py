"""死線提醒自訂偏好測試：預設行為不變、自訂時間點、安靜時段、逾期彙整、LLM 解析。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from chat_tools import ChatToolRuntime
from moodle_client import MoodleEvent, TAIPEI_TZ
from moodle_security import generate_credential_key
from moodle_service import (
    collect_due_reminders,
    collect_overdue_digest,
    dispatch_moodle_reminders_tick,
    format_batched_reminder_dm,
    format_overdue_digest_dm,
)
from moodle_store import MoodleStore
from timetable_service import TimetableStore
from user_settings import (
    DEFAULT_DEADLINE_REMINDER_PREFS,
    configure_supabase,
    format_deadline_reminder_prefs,
    get_deadline_reminder_prefs,
    get_user_settings,
    normalize_deadline_reminder_prefs,
    parse_deadline_quiet_preset,
    parse_deadline_reminder_thresholds,
    reset_in_memory_store,
    upsert_user_settings,
)


def _event(event_id: str, due: datetime, submitted: bool | None = False) -> MoodleEvent:
    return MoodleEvent(
        event_id=event_id,
        title=f"作業 {event_id}",
        course_name="測試課程",
        due_at=due,
        url="https://moodle.example/mod/assign/view.php?id=1",
        submitted=submitted,
        module_name="assign",
    )


def _store(tmp: str) -> MoodleStore:
    return MoodleStore(
        bindings_path=Path(tmp) / "bindings.json",
        reminders_path=Path(tmp) / "reminders.json",
        encryption_key=generate_credential_key(),
    )


class TestPrefsNormalizeAndParse(unittest.TestCase):
    def test_defaults_equal_legacy_behavior(self):
        for raw in (None, {}, "", "not-json", 123):
            prefs = normalize_deadline_reminder_prefs(raw)
            self.assertEqual(prefs, DEFAULT_DEADLINE_REMINDER_PREFS)
            self.assertEqual(prefs["thresholds"], [24, 3])
            self.assertEqual(prefs["quiet"], "00-07")
            self.assertFalse(prefs["overdue_digest"])
            self.assertTrue(prefs["enabled"])

    def test_partial_and_invalid_fields(self):
        prefs = normalize_deadline_reminder_prefs(
            {"thresholds": [1, 72, 999, "x"], "quiet": "bogus", "overdue_digest": True}
        )
        self.assertEqual(prefs["thresholds"], [72, 1])  # 由遠到近、過濾不支援值
        self.assertEqual(prefs["quiet"], "00-07")  # 無法辨識回預設
        self.assertTrue(prefs["overdue_digest"])
        # 空清單是合法選擇（不提前提醒），不回退預設
        self.assertEqual(normalize_deadline_reminder_prefs({"thresholds": []})["thresholds"], [])

    def test_parse_thresholds_spoken_forms(self):
        self.assertEqual(parse_deadline_reminder_thresholds("1天前"), [24])
        self.assertEqual(parse_deadline_reminder_thresholds("一天前"), [24])
        self.assertEqual(parse_deadline_reminder_thresholds("3天前和1小時前"), [72, 1])
        self.assertEqual(parse_deadline_reminder_thresholds("24,3"), [24, 3])
        self.assertEqual(parse_deadline_reminder_thresholds("none"), [])
        with self.assertRaises(ValueError):
            parse_deadline_reminder_thresholds("2天前")

    def test_parse_quiet_forms(self):
        self.assertEqual(parse_deadline_quiet_preset("off"), "off")
        self.assertEqual(parse_deadline_quiet_preset("關閉"), "off")
        self.assertEqual(parse_deadline_quiet_preset("23:00-08:00"), "23-08")
        self.assertEqual(parse_deadline_quiet_preset("23:00–08:00"), "23-08")
        with self.assertRaises(ValueError):
            parse_deadline_quiet_preset("01:00-05:00")

    def test_format_summary(self):
        text = format_deadline_reminder_prefs(None)
        self.assertIn("1天前", text)
        self.assertIn("3小時前", text)
        self.assertIn("00:00–07:00", text)
        self.assertEqual(format_deadline_reminder_prefs({"enabled": False}), "🔕 關閉")


class TestPrefsStorage(unittest.TestCase):
    def tearDown(self) -> None:
        configure_supabase(None)
        reset_in_memory_store()

    def test_sqlite_roundtrip_and_partial_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "bot.db"
            saved = upsert_user_settings(
                "u1",
                deadline_reminder_prefs={"thresholds": [72, 1], "quiet": "23-08"},
                db_path=db_path,
            )
            self.assertEqual(saved["deadline_reminder_prefs"]["thresholds"], [72, 1])
            self.assertEqual(saved["deadline_reminder_prefs"]["quiet"], "23-08")
            self.assertTrue(saved["deadline_reminder_prefs"]["enabled"])  # 未給的鍵沿用

            # 只改逾期彙整，不應覆蓋其他提醒偏好
            updated = upsert_user_settings(
                "u1", deadline_reminder_prefs={"overdue_digest": True}, db_path=db_path
            )
            self.assertEqual(updated["deadline_reminder_prefs"]["thresholds"], [72, 1])
            fetched = get_user_settings("u1", db_path=db_path)
            self.assertTrue(fetched["deadline_reminder_prefs"]["overdue_digest"])

    def test_legacy_sqlite_without_column_reads_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "old.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE user_settings (
                    user_id TEXT PRIMARY KEY, edu_code TEXT NOT NULL DEFAULT '',
                    dept_label TEXT NOT NULL DEFAULT '', open_class TEXT NOT NULL DEFAULT '',
                    student_id_suffix TEXT NOT NULL DEFAULT '', grade TEXT NOT NULL DEFAULT '',
                    semester TEXT NOT NULL DEFAULT '', timetable_theme TEXT NOT NULL DEFAULT 'dark',
                    daily_push_time TEXT NOT NULL DEFAULT '', dm_blocked INTEGER NOT NULL DEFAULT 0,
                    exclude_external INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                "INSERT INTO user_settings (user_id, edu_code) VALUES ('old_u', 'EE3')"
            )
            conn.commit()
            conn.close()

            fetched = get_user_settings("old_u", db_path=db_path)
            self.assertEqual(fetched["edu_code"], "EE3")
            self.assertEqual(
                get_deadline_reminder_prefs(fetched), DEFAULT_DEADLINE_REMINDER_PREFS
            )
            # 舊 DB 也能寫入新偏好（自動補欄位）
            saved = upsert_user_settings(
                "old_u", deadline_reminder_prefs={"thresholds": [24]}, db_path=db_path
            )
            self.assertEqual(saved["deadline_reminder_prefs"]["thresholds"], [24])
            self.assertEqual(saved["edu_code"], "EE3")


class TestCollectDueReminders(unittest.TestCase):
    def test_default_behavior_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            now = datetime(2026, 12, 30, 10, 0, tzinfo=TAIPEI_TZ)
            ev_20h = _event("a", now + timedelta(hours=20))
            ev_2h = _event("b", now + timedelta(hours=2))
            ev_50h = _event("c", now + timedelta(hours=50))
            ev_done = _event("d", now + timedelta(hours=2), submitted=True)
            ev_past = _event("e", now - timedelta(hours=1))
            pending = collect_due_reminders(
                [ev_20h, ev_2h, ev_50h, ev_done, ev_past],
                user_id="u1", now=now, store=store,
            )
            self.assertEqual(
                [(e.event_id, t) for e, t in pending], [("b", "3h"), ("a", "24h")]
            )
            # 凌晨 05:00 預設安靜，不發
            at_5am = datetime(2026, 12, 30, 5, 0, tzinfo=TAIPEI_TZ)
            self.assertEqual(
                collect_due_reminders([ev_2h], user_id="u1", now=at_5am, store=store), []
            )

    def test_custom_thresholds(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            now = datetime(2026, 12, 30, 10, 0, tzinfo=TAIPEI_TZ)
            prefs = {"enabled": True, "thresholds": [72, 1], "quiet": "off", "overdue_digest": False}
            ev_50h = _event("a", now + timedelta(hours=50))
            ev_30m = _event("b", now + timedelta(minutes=30))
            pending = collect_due_reminders(
                [ev_50h, ev_30m], user_id="u1", now=now, store=store, prefs=prefs
            )
            self.assertEqual(
                [(e.event_id, t) for e, t in pending], [("b", "1h"), ("a", "72h")]
            )
            dm = format_batched_reminder_dm(pending, now=now)
            self.assertIn("3天內", dm)
            self.assertIn("1小時內", dm)

    def test_only_one_day_reminder(self):
        # 「作業提前一天提醒我就好」：只剩 2 小時也只發那一次 24h，不再有 3h
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            now = datetime(2026, 12, 30, 10, 0, tzinfo=TAIPEI_TZ)
            prefs = {"thresholds": [24], "quiet": "off"}
            ev = _event("a", now + timedelta(hours=2))
            pending = collect_due_reminders([ev], user_id="u1", now=now, store=store, prefs=prefs)
            self.assertEqual([(e.event_id, t) for e, t in pending], [("a", "24h")])
            store.mark_reminder_sent("u1", "a", "24h")
            self.assertEqual(
                collect_due_reminders([ev], user_id="u1", now=now, store=store, prefs=prefs), []
            )

    def test_setting_change_does_not_repeat(self):
        # 已發過 3h 後改成只提醒 1天前：不應再補發 24h
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            now = datetime(2026, 12, 30, 10, 0, tzinfo=TAIPEI_TZ)
            ev = _event("a", now + timedelta(hours=2))
            store.mark_reminder_sent("u1", "a", "3h")
            prefs = {"thresholds": [24], "quiet": "off"}
            self.assertEqual(
                collect_due_reminders([ev], user_id="u1", now=now, store=store, prefs=prefs), []
            )

    def test_quiet_hours_custom_and_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            ev = _event("a", datetime(2026, 12, 31, 9, 0, tzinfo=TAIPEI_TZ))
            prefs = {"thresholds": [24, 3], "quiet": "23-08"}
            at_2330 = datetime(2026, 12, 30, 23, 30, tzinfo=TAIPEI_TZ)
            self.assertEqual(
                collect_due_reminders([ev], user_id="u1", now=at_2330, store=store, prefs=prefs),
                [],
            )
            # 安靜結束 08:00 後補發（剩 1 小時，發最接近的 3h）
            at_8am = datetime(2026, 12, 31, 8, 0, tzinfo=TAIPEI_TZ)
            pending = collect_due_reminders(
                [ev], user_id="u1", now=at_8am, store=store, prefs=prefs
            )
            self.assertEqual([(e.event_id, t) for e, t in pending], [("a", "3h")])
            # 安靜關閉：凌晨 03:00 照發
            at_3am = datetime(2026, 12, 31, 3, 0, tzinfo=TAIPEI_TZ)
            pending = collect_due_reminders(
                [ev], user_id="u1", now=at_3am, store=store,
                prefs={"thresholds": [24, 3], "quiet": "off"},
            )
            self.assertEqual([(e.event_id, t) for e, t in pending], [("a", "24h")])

    def test_disabled_and_no_thresholds(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            now = datetime(2026, 12, 30, 10, 0, tzinfo=TAIPEI_TZ)
            ev = _event("a", now + timedelta(hours=2))
            for prefs in ({"enabled": False}, {"thresholds": []}):
                self.assertEqual(
                    collect_due_reminders([ev], user_id="u1", now=now, store=store, prefs=prefs),
                    [],
                )


class TestOverdueDigest(unittest.TestCase):
    def test_weekly_digest_switch_and_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            monday = datetime(2026, 12, 28, 8, 30, tzinfo=TAIPEI_TZ)  # 週一
            self.assertEqual(monday.weekday(), 0)
            overdue = _event("late", monday - timedelta(days=2))
            done_late = _event("done", monday - timedelta(days=1), submitted=True)
            future = _event("soon", monday + timedelta(hours=5))
            events = [overdue, done_late, future]

            # 預設關：不彙整
            self.assertEqual(
                collect_overdue_digest(events, user_id="u1", now=monday, store=store), []
            )
            prefs = {"overdue_digest": True, "quiet": "00-07"}
            # 週一 07:30（彙整時間前）不發
            early = monday.replace(hour=7, minute=30)
            self.assertEqual(
                collect_overdue_digest(events, user_id="u1", now=early, store=store, prefs=prefs),
                [],
            )
            got = collect_overdue_digest(events, user_id="u1", now=monday, store=store, prefs=prefs)
            self.assertEqual([e.event_id for e in got], ["late"])
            dm = format_overdue_digest_dm(got, now=monday)
            self.assertIn("逾期未繳彙整", dm)
            self.assertIn("已逾期 2 天", dm)

            # 本週發過就不再發；下週一再發
            iso_year, iso_week, _ = monday.isocalendar()
            store.mark_reminder_sent("u1", "overdue_digest", f"{iso_year}-W{iso_week:02d}")
            wednesday = monday + timedelta(days=2)
            self.assertEqual(
                collect_overdue_digest(events, user_id="u1", now=wednesday, store=store, prefs=prefs),
                [],
            )
            next_monday = monday + timedelta(days=7)
            got = collect_overdue_digest(
                [overdue], user_id="u1", now=next_monday, store=store, prefs=prefs
            )
            self.assertEqual([e.event_id for e in got], ["late"])

    def test_digest_excludes_unknown_submission_status(self):
        # 狀態不明（None，如非作業類事件）不列入逾期彙整，避免誤報
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            monday = datetime(2026, 12, 28, 8, 30, tzinfo=TAIPEI_TZ)
            unknown = _event("unknown", monday - timedelta(days=13), submitted=None)
            unsubmitted = _event("late13", monday - timedelta(days=13), submitted=False)
            prefs = {"overdue_digest": True, "quiet": "off"}
            got = collect_overdue_digest(
                [unknown, unsubmitted], user_id="u1", now=monday, store=store, prefs=prefs
            )
            self.assertEqual([e.event_id for e in got], ["late13"])

    def test_digest_weekend_and_quiet(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            saturday = datetime(2027, 1, 2, 10, 0, tzinfo=TAIPEI_TZ)
            self.assertEqual(saturday.weekday(), 5)
            overdue = _event("late", saturday - timedelta(days=1))
            prefs = {"overdue_digest": True, "quiet": "off"}
            self.assertEqual(
                collect_overdue_digest(
                    [overdue], user_id="u1", now=saturday, store=store, prefs=prefs
                ),
                [],
            )


class TestDispatchWithPrefs(unittest.TestCase):
    def test_dispatch_respects_per_user_prefs_and_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            store.save_binding("10001", secret="token-a", moodle_userid=1)
            store.save_binding("10002", secret="token-b", moodle_userid=2)
            monday = datetime(2026, 12, 28, 8, 30, tzinfo=TAIPEI_TZ)
            events = [
                _event("late", monday - timedelta(days=1)),
                _event("soon", monday + timedelta(hours=20)),
            ]
            for uid in ("10001", "10002"):
                store._event_cache[uid] = (9999999999.0, list(events))

            settings_by_user = {
                # u1：只提前 1 天 + 逾期彙整開
                "10001": {"deadline_reminder_prefs": {
                    "enabled": True, "thresholds": [24], "quiet": "00-07",
                    "overdue_digest": True,
                }},
                # u2：提醒全關
                "10002": {"deadline_reminder_prefs": {"enabled": False}},
            }
            fake_user = MagicMock()
            fake_user.send = AsyncMock()
            fake_bot = MagicMock()
            fake_bot.get_user = MagicMock(return_value=fake_user)

            sent = asyncio.run(
                dispatch_moodle_reminders_tick(
                    fake_bot, store=store, now_dt=monday,
                    settings_loader=lambda uid: settings_by_user.get(uid),
                )
            )
            self.assertEqual(sent, 1)  # 只有 u1
            self.assertEqual(fake_user.send.await_count, 2)  # 死線提醒 + 逾期彙整各一則
            texts = [c.args[0] for c in fake_user.send.call_args_list]
            self.assertTrue(any("死線提醒" in t for t in texts))
            self.assertTrue(any("逾期未繳彙整" in t for t in texts))

            # 同一輪再跑不重發
            sent2 = asyncio.run(
                dispatch_moodle_reminders_tick(
                    fake_bot, store=store, now_dt=monday,
                    settings_loader=lambda uid: settings_by_user.get(uid),
                )
            )
            self.assertEqual(sent2, 0)


class TestLlmDeadlineSettings(unittest.TestCase):
    def tearDown(self) -> None:
        configure_supabase(None)
        reset_in_memory_store()

    def _runtime(self, tmp: str) -> ChatToolRuntime:
        configure_supabase(None)
        reset_in_memory_store()
        return ChatToolRuntime(
            None,
            "42",
            timetable_store=TimetableStore(storage_path=None, supabase=None, auto_supabase=False),
            moodle_store=_store(tmp),
            semester="1152",
        )

    def test_prepare_and_execute_threshold_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = self._runtime(tmp)
            action, result = asyncio.run(
                runtime.prepare_write(
                    "update_settings", {"deadline_reminder_thresholds": "1天前"}
                )
            )
            self.assertIsNotNone(action)
            self.assertEqual(result["status"], "pending_confirmation")
            self.assertIn("1天前", action.summary)
            # 確認前不寫入
            self.assertIsNone(get_user_settings("42"))
            done = asyncio.run(runtime.execute_write(action))
            self.assertTrue(done["ok"])
            prefs = get_deadline_reminder_prefs(get_user_settings("42"))
            self.assertEqual(prefs["thresholds"], [24])

    def test_prepare_quiet_and_digest_and_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = self._runtime(tmp)
            action, _ = asyncio.run(
                runtime.prepare_write(
                    "update_settings",
                    {
                        "deadline_quiet_hours": "23:00-08:00",
                        "deadline_overdue_digest": True,
                    },
                )
            )
            self.assertIsNotNone(action)
            self.assertIn("23:00–08:00", action.summary)
            self.assertIn("逾期彙整開", action.summary)

            bad_action, bad_result = asyncio.run(
                runtime.prepare_write(
                    "update_settings", {"deadline_reminder_thresholds": "2天前"}
                )
            )
            self.assertIsNone(bad_action)
            self.assertEqual(bad_result["status"], "invalid")

    def test_my_settings_includes_deadline_reminder(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = self._runtime(tmp)
            with patch.object(runtime, "settings", return_value={}):
                mine = asyncio.run(runtime.execute_read("my_settings", {}))
            self.assertIn("1天前", mine["deadline_reminder"])


if __name__ == "__main__":
    unittest.main()
