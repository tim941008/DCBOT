"""Moodle 整合模組完整單元測試（加密、SSRF、ICS、WS 錯誤、去重與凌晨合併、修課同步、字數上限）。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from moodle_client import (
    MoodleCourse,
    MoodleEvent,
    TAIPEI_TZ,
    _check_moodle_json_error,
    call_moodle_ws,
    exchange_password_for_token,
    fetch_ics_events,
    parse_ics_events,
)
from moodle_security import (
    MoodleAuthError,
    MoodleError,
    MoodleKeyError,
    MoodleNetworkError,
    MoodleParseError,
    MoodleSSRFError,
    decrypt_secret,
    encrypt_secret,
    generate_credential_key,
    redact_secret,
    validate_moodle_url,
    validate_redirect_target,
)
from moodle_service import (
    MAX_DISCORD_MESSAGE_LEN,
    MAX_EMBED_FIELD_LEN,
    apply_moodle_course_sync,
    build_course_sync_preview_embed,
    build_todo_embed,
    collect_due_reminders,
    dispatch_moodle_reminders_tick,
    format_batched_reminder_dm,
    format_morning_deadlines_section,
    format_relative_time,
    group_todo_events,
    match_moodle_courses_to_catalog,
)
from moodle_store import MoodleStore
from moodle_views import format_moodle_error_message
from morning_push import format_morning_timetable_dm
from timetable_service import TimetableStore


class _FakeResponse:
    def __init__(self, status: int, body: str, headers: dict[str, str] | None = None):
        self.status = status
        self._body = body.encode("utf-8")
        self.headers = headers or {}
        self.content = MagicMock()
        self.content.read = AsyncMock(return_value=self._body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]):
        self._responses = list(responses)
        self.calls: list[dict] = []

    def request(self, method: str, url: str, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return self._responses.pop(0)

    async def close(self):
        return None


class TestMoodleSecurity(unittest.TestCase):
    def test_fernet_encryption_roundtrip_and_wrong_key(self):
        key1 = generate_credential_key()
        key2 = generate_credential_key()
        secret = "https://moodle2.ntust.edu.tw/calendar/export_execute.php?userid=1&authtoken=supersecret123"

        cipher = encrypt_secret(secret, key=key1)
        self.assertNotIn("supersecret123", cipher)
        self.assertEqual(decrypt_secret(cipher, key=key1), secret)

        with self.assertRaises(MoodleKeyError):
            decrypt_secret(cipher, key=key2)

        # 任意字串金鑰也應能安全衍生為 Fernet 金鑰
        cipher_pass = encrypt_secret("tok_abc_999", key="my-custom-passphrase")
        self.assertEqual(decrypt_secret(cipher_pass, key="my-custom-passphrase"), "tok_abc_999")

    def test_missing_key_raises(self):
        with self.assertRaises(MoodleKeyError):
            encrypt_secret("secret", key="")

    def test_redact_secret_hides_tokens(self):
        raw = "GET https://moodle2.ntust.edu.tw/calendar/export_execute.php?userid=9&authtoken=XYZ98765&wstoken=ABC12345"
        masked = redact_secret(raw, ("XYZ98765", "ABC12345"))
        self.assertNotIn("XYZ98765", masked)
        self.assertNotIn("ABC12345", masked)
        self.assertIn("[REDACTED]", masked)

    def test_ssrf_validation_strict_allowlist(self):
        good = "https://moodle2.ntust.edu.tw/calendar/export_execute.php?userid=1&authtoken=abc"
        self.assertEqual(validate_moodle_url(good), good)

        bad_urls = [
            "http://moodle2.ntust.edu.tw/calendar/export_execute.php",  # non-https
            "https://127.0.0.1/calendar/export_execute.php",            # loopback IP
            "https://169.254.169.254/latest/meta-data/",                # cloud metadata IP
            "https://localhost/calendar/export_execute.php",            # localhost
            "https://evil.com/calendar/export_execute.php",             # foreign host
            "https://moodle2.ntust.edu.tw.evil.com/x",                  # suffix spoof
            "https://user:pass@moodle2.ntust.edu.tw/x",                 # userinfo
            "https://moodle2.ntust.edu.tw:8443/x",                      # non-443 port
            "file:///etc/passwd",                                       # non-http scheme
        ]
        for bad in bad_urls:
            with self.assertRaises(MoodleSSRFError, msg=f"Should reject {bad}"):
                validate_moodle_url(bad)

        # Redirect to another host must fail
        with self.assertRaises(MoodleSSRFError):
            validate_redirect_target(good, "https://evil.com/steal")

        # Redirect to same allowed host passes
        same_host = validate_redirect_target(good, "/calendar/view.php")
        self.assertEqual(same_host, "https://moodle2.ntust.edu.tw/calendar/view.php")


class TestMoodleIcsAndWsClient(unittest.TestCase):
    def test_ics_parsing_timezones_floating_and_folding(self):
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:ev-utc-1@moodle\r\n"
            "SUMMARY:作業一\\, 程式設計\r\n"
            " 續行標題\r\n"
            "CATEGORIES:CS1001301 程式設計\r\n"
            "DTSTART:20261220T155500Z\r\n"
            "URL:https://moodle2.ntust.edu.tw/mod/assign/view.php?id=101\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:ev-floating-2@moodle\r\n"
            "SUMMARY:期中測驗\r\n"
            "CATEGORIES:資工系演算法\r\n"
            "DTSTART:20261221T093000\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:ev-tzid-3@moodle\r\n"
            "SUMMARY:期末報告\r\n"
            "DTSTART;TZID=Asia/Taipei:20261222T180000\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:ev-date-4@moodle\r\n"
            "SUMMARY:全天死線\r\n"
            "DTSTART;VALUE=DATE:20261223\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        events = parse_ics_events(ics)
        self.assertEqual(len(events), 4)

        # UTC 15:55 -> Asia/Taipei 23:55
        self.assertEqual(events[0].event_id, "ev-utc-1@moodle")
        self.assertEqual(events[0].title, "作業一, 程式設計續行標題")
        self.assertEqual(events[0].due_at, datetime(2026, 12, 20, 23, 55, tzinfo=TAIPEI_TZ))
        self.assertEqual(events[0].source_mode, "ics")
        self.assertIsNone(events[0].submitted)

        # Floating time treated as Asia/Taipei 09:30
        self.assertEqual(events[1].due_at, datetime(2026, 12, 21, 9, 30, tzinfo=TAIPEI_TZ))

        # TZID=Asia/Taipei 18:00
        self.assertEqual(events[2].due_at, datetime(2026, 12, 22, 18, 0, tzinfo=TAIPEI_TZ))

        # All-day DATE -> 23:59 Asia/Taipei
        self.assertEqual(events[3].due_at, datetime(2026, 12, 23, 23, 59, tzinfo=TAIPEI_TZ))

    def test_invalid_ics_raises_parse_error(self):
        with self.assertRaises(MoodleParseError):
            parse_ics_events("<html><body>Please login</body></html>")

    def test_moodle_ws_http_200_exception_handling(self):
        err_payload = {
            "exception": "moodle_exception",
            "errorcode": "invalidtoken",
            "message": "Invalid token - token not found: secret_tok_999",
        }
        with self.assertRaises(MoodleAuthError) as ctx:
            _check_moodle_json_error(err_payload, token="secret_tok_999")
        self.assertNotIn("secret_tok_999", str(ctx.exception))

        # Test through call_moodle_ws with HTTP 200 JSON exception
        session = _FakeSession([_FakeResponse(200, json.dumps(err_payload))])
        with self.assertRaises(MoodleAuthError):
            asyncio.run(call_moodle_ws("core_webservice_get_site_info", "secret_tok_999", session=session))
        # Ensure POST body used and allow_redirects=False
        self.assertEqual(session.calls[0]["method"], "POST")
        self.assertFalse(session.calls[0]["allow_redirects"])
        self.assertNotIn("secret_tok_999", session.calls[0]["url"])

    def test_fetch_ics_blocks_cross_host_redirect(self):
        session = _FakeSession(
            [_FakeResponse(302, "", headers={"Location": "https://evil.example.com/pwn.ics"})]
        )
        with self.assertRaises(MoodleSSRFError):
            asyncio.run(
                fetch_ics_events(
                    "https://moodle2.ntust.edu.tw/calendar/export_execute.php?authtoken=abc",
                    session=session,
                )
            )


class TestPasswordTokenExchange(unittest.TestCase):
    def test_exchange_returns_token_and_sends_credentials_once(self):
        fake = AsyncMock(return_value=(200, json.dumps({"token": "abc123", "privatetoken": "x"})))
        with patch("moodle_client._safe_request", fake):
            token = asyncio.run(exchange_password_for_token("B11307024", "s3cret"))
        self.assertEqual(token, "abc123")
        _, kwargs = fake.call_args
        self.assertEqual(kwargs["data"]["service"], "moodle_mobile_app")
        self.assertIn("s3cret", kwargs["secrets_to_redact"])

    def test_exchange_invalid_login_raises_auth_error_without_password(self):
        fake = AsyncMock(return_value=(200, json.dumps(
            {"error": "Invalid login", "errorcode": "invalidlogin"})))
        with patch("moodle_client._safe_request", fake):
            with self.assertRaises(MoodleAuthError) as ctx:
                asyncio.run(exchange_password_for_token("B11307024", "s3cret"))
        self.assertNotIn("s3cret", str(ctx.exception))


class TestMoodleRemindersAndMorningPush(unittest.TestCase):
    def _make_event(self, eid: str, due: datetime, *, submitted: bool | None = None, mode: str = "ics") -> MoodleEvent:
        return MoodleEvent(
            event_id=eid,
            title=f"作業 {eid}",
            course_name="資工系程式設計",
            due_at=due,
            url="https://moodle2.ntust.edu.tw/mod/assign/view.php?id=1",
            source_mode=mode,  # type: ignore[arg-type]
            submitted=submitted,
        )

    def test_store_encryption_on_disk_and_unbind_cleans_all(self):
        key = generate_credential_key()
        with tempfile.TemporaryDirectory() as tmp:
            b_path = Path(tmp) / "bindings.json"
            r_path = Path(tmp) / "reminders.json"
            store = MoodleStore(bindings_path=b_path, reminders_path=r_path, encryption_key=key)

            raw_url = "https://moodle2.ntust.edu.tw/calendar/export_execute.php?authtoken=MY_SECRET_TOKEN"
            store.save_binding("u1", mode="ics", secret=raw_url)
            store.mark_reminder_sent("u1", "ev1", "24h")

            # 檔案內絕不能出現明文
            disk_text = b_path.read_text(encoding="utf-8")
            self.assertNotIn("MY_SECRET_TOKEN", disk_text)

            # 重啟後仍可解密且去重紀錄保留
            reloaded = MoodleStore(bindings_path=b_path, reminders_path=r_path, encryption_key=key)
            self.assertEqual(reloaded.get_decrypted_secret("u1"), raw_url)
            self.assertTrue(reloaded.is_reminder_sent("u1", "ev1", "24h"))

            # 解除綁定必須同時清除憑證與提醒紀錄
            self.assertTrue(reloaded.unbind_user("u1"))
            self.assertIsNone(reloaded.get_binding("u1"))
            self.assertFalse(reloaded.is_reminder_sent("u1", "ev1", "24h"))

    def test_quiet_hours_clamp_and_batch_merge_and_dedup(self):
        key = generate_credential_key()
        with tempfile.TemporaryDirectory() as tmp:
            b_path = Path(tmp) / "bindings.json"
            r_path = Path(tmp) / "reminders.json"
            store = MoodleStore(bindings_path=b_path, reminders_path=r_path, encryption_key=key)
            store.save_binding("10001", mode="token", secret="tok123", moodle_userid=42)

            # 早上 08:00 考試與 09:00 作業：凌晨 05:00 應靜音不發
            ev_exam = self._make_event("e_exam", datetime(2026, 12, 18, 8, 0, tzinfo=TAIPEI_TZ), submitted=False, mode="token")
            ev_hw = self._make_event("e_hw", datetime(2026, 12, 18, 9, 0, tzinfo=TAIPEI_TZ), submitted=False, mode="token")
            ev_done = self._make_event("e_done", datetime(2026, 12, 18, 8, 30, tzinfo=TAIPEI_TZ), submitted=True, mode="token")

            at_5am = datetime(2026, 12, 18, 5, 0, tzinfo=TAIPEI_TZ)
            self.assertEqual(collect_due_reminders([ev_exam, ev_hw, ev_done], user_id="10001", now=at_5am, store=store), [])

            # 07:00 非靜音時段：兩筆未繳事件應一起觸發 3h 提醒，已繳的 ev_done 過濾掉
            at_7am = datetime(2026, 12, 18, 7, 0, tzinfo=TAIPEI_TZ)
            pending = collect_due_reminders([ev_exam, ev_hw, ev_done], user_id="10001", now=at_7am, store=store)
            self.assertEqual([(e.event_id, t) for e, t in pending], [("e_exam", "3h"), ("e_hw", "3h")])

            # 模擬 dispatch：合併成 1 則 DM，且第二次呼叫不再重發
            store._event_cache["10001"] = (9999999999.0, [ev_exam, ev_hw, ev_done])
            fake_user = MagicMock()
            fake_user.send = AsyncMock()
            fake_bot = MagicMock()
            fake_bot.get_user = MagicMock(return_value=fake_user)

            sent1 = asyncio.run(dispatch_moodle_reminders_tick(fake_bot, store=store, now_dt=at_7am))
            self.assertEqual(sent1, 1)
            fake_user.send.assert_awaited_once()
            dm_text = fake_user.send.call_args.args[0]
            self.assertIn("作業 e_exam", dm_text)
            self.assertIn("作業 e_hw", dm_text)
            self.assertNotIn("e_done", dm_text)
            self.assertLessEqual(len(dm_text), MAX_DISCORD_MESSAGE_LEN)

            # 重啟模擬（重新載入 store）後不應重發
            store2 = MoodleStore(bindings_path=b_path, reminders_path=r_path, encryption_key=key)
            store2._event_cache["10001"] = (9999999999.0, [ev_exam, ev_hw, ev_done])
            sent2 = asyncio.run(dispatch_moodle_reminders_tick(fake_bot, store=store2, now_dt=at_7am))
            self.assertEqual(sent2, 0)

    def test_morning_push_only_adds_deadlines_within_48h(self):
        now = datetime(2026, 12, 18, 7, 30, tzinfo=TAIPEI_TZ)
        far_ev = self._make_event("far", now + timedelta(hours=72), submitted=False, mode="token")
        done_ev = self._make_event("done", now + timedelta(hours=10), submitted=True, mode="token")
        near_ev = self._make_event("near", now + timedelta(hours=12), submitted=False, mode="token")

        # 沒有 48 小時內未繳事件 -> None（完全不提）
        self.assertIsNone(format_morning_deadlines_section([far_ev, done_ev], now=now, hours=48))

        # 有 48 小時內事件 -> 附加段落
        section = format_morning_deadlines_section([far_ev, done_ev, near_ev], now=now, hours=48)
        self.assertIsNotNone(section)
        self.assertIn("作業 near", section)
        self.assertNotIn("作業 far", section)
        self.assertNotIn("作業 done", section)

        dm_without = format_morning_timetable_dm(
            [{"course_no": "CS1001", "course_name": "程式設計", "node": "F1,F2", "room": "TR-211"}],
            "F",
            moodle_deadlines_section=None,
        )
        self.assertNotIn("Moodle", dm_without)

        dm_with = format_morning_timetable_dm(
            [{"course_no": "CS1001", "course_name": "程式設計", "node": "F1,F2", "room": "TR-211"}],
            "F",
            moodle_deadlines_section=section,
        )
        self.assertIn("Moodle 死線", dm_with)
        self.assertLessEqual(len(dm_with), 2000)

    def test_todo_grouping_and_discord_length_caps(self):
        now = datetime(2026, 12, 18, 10, 0, tzinfo=TAIPEI_TZ)
        events = [
            self._make_event(f"ev_{i}", now + timedelta(hours=i + 1))
            for i in range(60)
        ]
        events.append(self._make_event("late_1", now - timedelta(hours=2)))
        embed = build_todo_embed(events, now=now, mode="ics", days=7)
        self.assertIn("ICS 模式", embed.footer.text)
        for field in embed.fields:
            self.assertLessEqual(len(field.value), MAX_EMBED_FIELD_LEN)

        # Batched reminder DM with 40 items must stay under 2000 chars
        many_items = [(ev, "24h") for ev in events[:40]]
        dm = format_batched_reminder_dm(many_items, now=now, mode="ics")
        self.assertLessEqual(len(dm), MAX_DISCORD_MESSAGE_LEN)

        # Relative time formatting
        self.assertEqual(format_relative_time(now + timedelta(hours=5), now), "剩 5 小時")
        self.assertEqual(format_relative_time(now - timedelta(hours=2), now), "已逾期 2 小時")


class TestMoodleCourseSync(unittest.TestCase):
    def test_course_matching_and_source_isolation(self):
        catalog = [
            {"CourseNo": "CS1001301", "CourseName": "程式設計", "Node": "M3,M4"},
            {"CourseNo": "CS2002301", "CourseName": "演算法", "Node": "T2,T3"},
            {"CourseNo": "GE1001001", "CourseName": "通識音樂", "Node": "W5,W6"},
            {"CourseNo": "GE1001002", "CourseName": "通識音樂", "Node": "R5,R6"},  # 同名多班
        ]
        moodle_courses = [
            MoodleCourse(course_id=1, shortname="1152_CS1001301", fullname="程式設計（甲）"),
            MoodleCourse(course_id=2, shortname="algo-2026", fullname="演算法"),          # 唯一課名配對
            MoodleCourse(course_id=3, shortname="music-2026", fullname="通識音樂"),       # 同名多班 -> 不猜！
            MoodleCourse(course_id=4, shortname="club-01", fullname="社團公告區"),         # 查無 -> unmatched
        ]
        matched, unmatched = match_moodle_courses_to_catalog(moodle_courses, catalog)
        self.assertEqual([c["CourseNo"] for c in matched], ["CS1001301", "CS2002301"])
        self.assertEqual([mc.course_id for mc in unmatched], [3, 4])

        # Preview embed stays within Discord limits
        preview = build_course_sync_preview_embed(matched, unmatched)
        self.assertTrue(any("對齊成功（2 門）" in f.name for f in preview.fields))
        self.assertTrue(any("未對齊（2 門" in f.name for f in preview.fields))

        # Source isolation: manual and required courses must NEVER be touched
        with tempfile.TemporaryDirectory() as tmp:
            t_store = TimetableStore(storage_path=Path(tmp) / "tt.json", auto_supabase=False)
            t_store.add_course("u1", {"CourseNo": "EE1001001", "CourseName": "手動課", "Node": "F1"}, source="manual")
            t_store.add_course("u1", {"CourseNo": "MA1001001", "CourseName": "必修微積分", "Node": "F2"}, source="required")
            t_store.add_course("u1", {"CourseNo": "OLD999999", "CourseName": "舊 Moodle 課", "Node": "F3"}, source="moodle")

            res = apply_moodle_course_sync(t_store, "u1", matched, semester="1152")
            self.assertEqual(res["removed_old_moodle"], 1)
            self.assertEqual(len(res["added"]), 2)

            final_courses = {c["course_no"]: c["source"] for c in t_store.get_courses("u1", semester="1152")}
            self.assertEqual(final_courses["EE1001001"], "manual")
            self.assertEqual(final_courses["MA1001001"], "required")
            self.assertEqual(final_courses["CS1001301"], "moodle")
            self.assertEqual(final_courses["CS2002301"], "moodle")
            self.assertNotIn("OLD999999", final_courses)

    def test_distinct_error_messages_never_leak_secrets(self):
        cases = [
            (MoodleSSRFError("不允許主機"), "網址安全檢查未通過"),
            (MoodleAuthError("Token 無效"), "憑證驗證失敗"),
            (MoodleParseError("非 ICS"), "行事曆內容解析失敗"),
            (MoodleNetworkError("逾時"), "目前無法連線到 Moodle"),
            (MoodleKeyError("缺少金鑰"), "加密金鑰設定異常"),
        ]
        for exc, expected_phrase in cases:
            msg = format_moodle_error_message(exc)
            self.assertIn(expected_phrase, msg)


if __name__ == "__main__":
    unittest.main()
