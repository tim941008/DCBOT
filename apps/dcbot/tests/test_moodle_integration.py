"""Moodle 整合模組完整單元測試（加密、SSRF、SSO Token、WS 錯誤、去重與凌晨合併、修課同步、字數上限）。"""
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
    download_moodle_file,
    fetch_token_assignment_detail,
    fetch_token_assignments,
    fetch_token_course_contents,
    fetch_token_grades,
    fetch_token_notifications,
    parse_sso_launch_token,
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
        self.content.read = AsyncMock(side_effect=[self._body, b""])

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
        secret = "supersecret123token"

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
        raw = "POST https://moodle2.ntust.edu.tw/webservice/rest/server.php?authtoken=XYZ98765&wstoken=ABC12345"
        masked = redact_secret(raw, ("XYZ98765", "ABC12345"))
        self.assertNotIn("XYZ98765", masked)
        self.assertNotIn("ABC12345", masked)
        self.assertIn("[REDACTED]", masked)

    def test_ssrf_validation_strict_allowlist(self):
        good = "https://moodle2.ntust.edu.tw/webservice/rest/server.php"
        self.assertEqual(validate_moodle_url(good), good)

        bad_urls = [
            "http://moodle2.ntust.edu.tw/webservice/rest/server.php",  # non-https
            "https://127.0.0.1/webservice/rest/server.php",            # loopback IP
            "https://169.254.169.254/latest/meta-data/",                # cloud metadata IP
            "https://localhost/webservice/rest/server.php",            # localhost
            "https://evil.com/webservice/rest/server.php",             # foreign host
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


class TestMoodleWsClient(unittest.TestCase):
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

    def test_ws_blocks_cross_host_redirect(self):
        session = _FakeSession(
            [_FakeResponse(302, "", headers={"Location": "https://evil.example.com/steal"})]
        )
        with self.assertRaises(MoodleSSRFError):
            asyncio.run(call_moodle_ws("core_webservice_get_site_info", "tok", session=session))


class TestSsoLaunchTokenParse(unittest.TestCase):
    def test_parse_full_link(self):
        import base64 as b64
        raw = b64.b64encode(b"siteid:::0123456789abcdef0123456789abcdef:::priv").decode()
        self.assertEqual(
            parse_sso_launch_token(f"moodlemobile://token={raw}"),
            "0123456789abcdef0123456789abcdef",
        )

    def test_parse_bare_base64_and_raw_token(self):
        import base64 as b64
        raw = b64.b64encode(b"siteid:::aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa").decode()
        self.assertEqual(parse_sso_launch_token(raw), "a" * 32)
        self.assertEqual(parse_sso_launch_token("b" * 32), "b" * 32)

    def test_parse_garbage_raises(self):
        with self.assertRaises(MoodleParseError):
            parse_sso_launch_token("hello world")

class TestMoodleRemindersAndMorningPush(unittest.TestCase):
    def _make_event(self, eid: str, due: datetime, *, submitted: bool | None = None) -> MoodleEvent:
        return MoodleEvent(
            event_id=eid,
            title=f"作業 {eid}",
            course_name="資工系程式設計",
            due_at=due,
            url="https://moodle2.ntust.edu.tw/mod/assign/view.php?id=1",
            submitted=submitted,
        )

    def test_store_encryption_on_disk_and_unbind_cleans_all(self):
        key = generate_credential_key()
        with tempfile.TemporaryDirectory() as tmp:
            b_path = Path(tmp) / "bindings.json"
            r_path = Path(tmp) / "reminders.json"
            store = MoodleStore(bindings_path=b_path, reminders_path=r_path, encryption_key=key)

            raw_token = "MY_SECRET_TOKEN"
            store.save_binding("u1", secret=raw_token, moodle_userid=42)
            store.mark_reminder_sent("u1", "ev1", "24h")

            # 檔案內絕不能出現明文
            disk_text = b_path.read_text(encoding="utf-8")
            self.assertNotIn("MY_SECRET_TOKEN", disk_text)

            # 重啟後仍可解密且去重紀錄保留
            reloaded = MoodleStore(bindings_path=b_path, reminders_path=r_path, encryption_key=key)
            self.assertEqual(reloaded.get_decrypted_secret("u1"), raw_token)
            self.assertTrue(reloaded.is_reminder_sent("u1", "ev1", "24h"))

            # 解除綁定必須同時清除憑證與提醒紀錄
            self.assertTrue(reloaded.unbind_user("u1"))
            self.assertIsNone(reloaded.get_binding("u1"))
            self.assertFalse(reloaded.is_reminder_sent("u1", "ev1", "24h"))

    def test_legacy_non_token_binding_treated_as_unbound(self):
        # 舊版非 Token 綁定（mode != "token"）讀到時視為未綁定，不崩潰
        key = generate_credential_key()
        with tempfile.TemporaryDirectory() as tmp:
            b_path = Path(tmp) / "bindings.json"
            b_path.write_text(json.dumps({"bindings": {"u_old": {
                "user_id": "u_old", "mode": "ics",
                "encrypted_secret": encrypt_secret("old-secret", key=key),
            }}}), encoding="utf-8")
            store = MoodleStore(bindings_path=b_path, reminders_path=Path(tmp) / "r.json", encryption_key=key)
            self.assertIsNone(store.get_binding("u_old"))
            binding, events = asyncio.run(store.get_user_events("u_old"))
            self.assertIsNone(binding)
            self.assertEqual(events, [])

    def test_quiet_hours_clamp_and_batch_merge_and_dedup(self):
        key = generate_credential_key()
        with tempfile.TemporaryDirectory() as tmp:
            b_path = Path(tmp) / "bindings.json"
            r_path = Path(tmp) / "reminders.json"
            store = MoodleStore(bindings_path=b_path, reminders_path=r_path, encryption_key=key)
            store.save_binding("10001", secret="tok123", moodle_userid=42)

            # 早上 08:00 考試與 09:00 作業：凌晨 05:00 應靜音不發
            ev_exam = self._make_event("e_exam", datetime(2026, 12, 18, 8, 0, tzinfo=TAIPEI_TZ), submitted=False)
            ev_hw = self._make_event("e_hw", datetime(2026, 12, 18, 9, 0, tzinfo=TAIPEI_TZ), submitted=False)
            ev_done = self._make_event("e_done", datetime(2026, 12, 18, 8, 30, tzinfo=TAIPEI_TZ), submitted=True)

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
        far_ev = self._make_event("far", now + timedelta(hours=72), submitted=False)
        done_ev = self._make_event("done", now + timedelta(hours=10), submitted=True)
        near_ev = self._make_event("near", now + timedelta(hours=12), submitted=False)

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
        embed = build_todo_embed(events, now=now, days=7)
        self.assertIn("SSO 綁定", embed.footer.text)
        for field in embed.fields:
            self.assertLessEqual(len(field.value), MAX_EMBED_FIELD_LEN)

        # Batched reminder DM with 40 items must stay under 2000 chars
        many_items = [(ev, "24h") for ev in events[:40]]
        dm = format_batched_reminder_dm(many_items, now=now)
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
            (MoodleParseError("回應異常"), "Moodle 回應解析失敗"),
            (MoodleNetworkError("逾時"), "目前無法連線到 Moodle"),
            (MoodleKeyError("缺少金鑰"), "加密金鑰設定異常"),
        ]
        for exc, expected_phrase in cases:
            msg = format_moodle_error_message(exc)
            self.assertIn(expected_phrase, msg)


class TestMoodleHubClientParsing(unittest.TestCase):
    def test_fetch_token_grades_parsing(self):
        payload = {
            "usergrades": [
                {
                    "gradeitems": [
                        {
                            "itemname": "期中考",
                            "itemtype": "mod",
                            "gradeformatted": "88.00",
                            "percentageformatted": "88.00 %",
                            "feedback": "<p>做得<b>不錯</b></p>",
                        },
                        {"itemname": "課程總分", "itemtype": "course", "gradeformatted": "-"},
                    ]
                }
            ]
        }
        session = _FakeSession([_FakeResponse(200, json.dumps(payload))])
        grades = asyncio.run(fetch_token_grades("tok", 101, 42, session=session))
        self.assertEqual(len(grades), 2)
        self.assertEqual(grades[0]["gradeformatted"], "88.00")
        self.assertEqual(grades[0]["feedback"], "做得 不錯")
        self.assertEqual(session.calls[0]["data"]["wsfunction"], "gradereport_user_get_grade_items")
        self.assertEqual(session.calls[0]["data"]["courseid"], 101)
        self.assertEqual(session.calls[0]["data"]["userid"], 42)

    def test_fetch_token_notifications_parsing(self):
        payload = {
            "notifications": [
                {
                    "subject": "作業已批改",
                    "smallmessage": "你的作業 <b>HW1</b> 已批改",
                    "fullmessage": "完整內容",
                    "contexturl": "https://moodle2.ntust.edu.tw/mod/assign/view.php?id=9",
                    "timecreated": 1767000000,
                    "read": 0,
                }
            ],
            "unreadcount": 1,
        }
        session = _FakeSession([_FakeResponse(200, json.dumps(payload))])
        notes = asyncio.run(fetch_token_notifications("tok", 42, limit=10, session=session))
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["subject"], "作業已批改")
        self.assertEqual(notes[0]["message"], "你的作業 HW1 已批改")
        self.assertFalse(notes[0]["read"])
        self.assertIsNotNone(notes[0]["timecreated"])
        data = session.calls[0]["data"]
        self.assertEqual(data["wsfunction"], "message_popup_get_popup_notifications")
        self.assertEqual(data["useridto"], 42)
        self.assertEqual(data["newestfirst"], 1)
        self.assertEqual(data["limit"], 10)
        self.assertEqual(data["offset"], 0)

    def test_fetch_token_course_contents_never_leaks_fileurl(self):
        payload = [
            {
                "name": "第 1 週",
                "modules": [
                    {
                        "name": "講義",
                        "modname": "resource",
                        "url": "https://moodle2.ntust.edu.tw/mod/resource/view.php?id=5",
                        "contents": [
                            {
                                "type": "file",
                                "filename": "lecture1.pdf",
                                "fileurl": "https://moodle2.ntust.edu.tw/webservice/pluginfile.php/1/lecture1.pdf?token=SECRET",
                            }
                        ],
                    },
                    {"name": "公告", "modname": "forum", "url": "", "contents": []},
                ],
            }
        ]
        session = _FakeSession([_FakeResponse(200, json.dumps(payload))])
        sections = asyncio.run(fetch_token_course_contents("tok", 101, session=session))
        self.assertEqual(sections[0]["modules"][0]["file_count"], 1)
        self.assertEqual(sections[0]["modules"][0]["files"], ["lecture1.pdf"])
        self.assertNotIn("SECRET", json.dumps(sections))
        self.assertNotIn("fileurl", json.dumps(sections))
        self.assertEqual(session.calls[0]["data"]["wsfunction"], "core_course_get_contents")

    def test_fetch_token_assignments_params_and_sorting(self):
        payload = {
            "courses": [
                {
                    "id": 101,
                    "fullname": "程式設計",
                    "assignments": [
                        {"name": "無截止作業", "duedate": 0, "cutoffdate": 0},
                        {"name": "HW2", "duedate": 1768000000, "cutoffdate": 1768100000},
                        {"name": "HW1", "duedate": 1767000000, "cutoffdate": 0},
                    ],
                }
            ]
        }
        session = _FakeSession([_FakeResponse(200, json.dumps(payload))])
        items = asyncio.run(fetch_token_assignments("tok", [101, 102], session=session))
        self.assertEqual([a["name"] for a in items], ["HW1", "HW2", "無截止作業"])
        self.assertEqual(items[0]["course_name"], "程式設計")
        self.assertIsNotNone(items[1]["cutoffdate"])
        self.assertIsNone(items[2]["duedate"])
        data = session.calls[0]["data"]
        self.assertEqual(data["wsfunction"], "mod_assign_get_assignments")
        self.assertEqual(data["courseids[0]"], 101)
        self.assertEqual(data["courseids[1]"], 102)

    def test_fetch_token_assignments_empty_courseids(self):
        self.assertEqual(asyncio.run(fetch_token_assignments("tok", [])), [])

    def test_fetch_token_assignment_detail_parsing(self):
        payload = {
            "courses": [
                {
                    "id": 101,
                    "fullname": "程式設計",
                    "assignments": [
                        {
                            "id": 55,
                            "name": "HW1",
                            "intro": "<p>請完成<b>第一題</b></p><p>繳交 PDF</p>",
                            "duedate": 1767000000,
                            "cutoffdate": 1767100000,
                            "introattachments": [
                                {
                                    "filename": "spec.pdf",
                                    "filesize": 12345,
                                    "mimetype": "application/pdf",
                                    "fileurl": "https://moodle2.ntust.edu.tw/webservice/pluginfile.php/1/spec.pdf",
                                }
                            ],
                        },
                        {"id": 56, "name": "HW2", "intro": "", "duedate": 0},
                    ],
                }
            ]
        }
        session = _FakeSession([_FakeResponse(200, json.dumps(payload))])
        detail = asyncio.run(fetch_token_assignment_detail("tok", 101, 55, session=session))
        self.assertIsNotNone(detail)
        self.assertEqual(detail["name"], "HW1")
        self.assertEqual(detail["course_name"], "程式設計")
        self.assertIn("請完成 第一題", detail["intro"])
        self.assertIn("繳交 PDF", detail["intro"])
        self.assertNotIn("<p>", detail["intro"])
        self.assertEqual(detail["attachments"][0]["filename"], "spec.pdf")
        self.assertEqual(detail["attachments"][0]["filesize"], 12345)
        self.assertIsNotNone(detail["duedate"])
        data = session.calls[0]["data"]
        self.assertEqual(data["wsfunction"], "mod_assign_get_assignments")
        self.assertEqual(data["courseids[0]"], 101)

        session2 = _FakeSession([_FakeResponse(200, json.dumps(payload))])
        self.assertIsNone(
            asyncio.run(fetch_token_assignment_detail("tok", 101, 999, session=session2))
        )

    def test_download_moodle_file_appends_token_server_side(self):
        session = _FakeSession([_FakeResponse(200, "hello attachment")])
        raw = asyncio.run(
            download_moodle_file(
                "secret_tok",
                "https://moodle2.ntust.edu.tw/webservice/pluginfile.php/1/spec.txt",
                session=session,
            )
        )
        self.assertEqual(raw, b"hello attachment")
        self.assertEqual(session.calls[0]["method"], "GET")
        self.assertIn("token=secret_tok", session.calls[0]["url"])

    def test_download_moodle_file_blocks_cross_host_and_oversize(self):
        with self.assertRaises(MoodleSSRFError):
            asyncio.run(
                download_moodle_file("tok", "https://evil.example.com/spec.pdf", session=_FakeSession([]))
            )
        session = _FakeSession([_FakeResponse(200, "x" * 2048)])
        with self.assertRaises(MoodleParseError):
            asyncio.run(
                download_moodle_file(
                    "tok",
                    "https://moodle2.ntust.edu.tw/webservice/pluginfile.php/1/big.pdf",
                    max_bytes=1024,
                    session=session,
                )
            )


if __name__ == "__main__":
    unittest.main()
