"""Unit & HTTP integration tests for apps/mcp_server."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import AioHTTPTestCase

_MCP_DIR = Path(__file__).resolve().parent.parent
if str(_MCP_DIR) not in sys.path:
    sys.path.insert(0, str(_MCP_DIR))

from server import create_app  # noqa: E402
from tools import CampusToolRuntime, TOOL_DEFINITIONS  # noqa: E402
from course_search import SearchOutcome  # noqa: E402
from moodle_client import MoodleCourse, TAIPEI_TZ  # noqa: E402
from cryptography.fernet import Fernet  # noqa: E402
from moodle_store import MoodleStore  # noqa: E402
from timetable_service import TimetableStore  # noqa: E402


TEST_API_KEY = "test-secret-mcp-key-987654321"
TEST_MOODLE_TOKEN = "super-secret-moodle-wstoken-never-leak"
TEST_USER_ID = "1234567890"


class TestMcpServerAuthAndTools(AioHTTPTestCase):
    async def get_application(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        tmp = Path(self._tmpdir.name)
        fernet_key = Fernet.generate_key().decode("ascii")

        self.moodle_store = MoodleStore(
            bindings_path=tmp / "moodle_bindings.json",
            reminders_path=tmp / "moodle_reminders.json",
            encryption_key=fernet_key,
        )
        self.moodle_store.save_binding(
            TEST_USER_ID,
            secret=TEST_MOODLE_TOKEN,
            moodle_userid=99,
            moodle_fullname="王小明",
        )

        self.timetable_store = TimetableStore(
            storage_path=tmp / "timetables.json",
            supabase=None,
            auto_supabase=False,
        )
        self.timetable_store.add_course(
            TEST_USER_ID,
            {
                "CourseNo": "CS1001301",
                "CourseName": "演算法",
                "CourseTeacher": "林老師",
                "CreditPoint": "3",
                "Node": "M3,M4",
                "ClassRoomNo": "RB-105",
            },
            semester="1152",
        )
        self.timetable_store.add_course(
            TEST_USER_ID,
            {
                "CourseNo": "EE2002301",
                "CourseName": "線性代數",
                "CourseTeacher": "陳老師",
                "CreditPoint": "3",
                "Node": "W6,W7",
                "ClassRoomNo": "EE-201",
            },
            semester="1152",
        )

        self.fixed_now = datetime(2026, 4, 15, 10, 0, tzinfo=TAIPEI_TZ)
        self.runtime = CampusToolRuntime(
            moodle_store=self.moodle_store,
            timetable_store=self.timetable_store,
            default_user_id=TEST_USER_ID,
            now_fn=lambda: self.fixed_now,
        )
        return create_app(api_key=TEST_API_KEY, runtime=self.runtime)

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self._tmpdir.cleanup()

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {TEST_API_KEY}"}

    async def _rpc(self, method: str, params: dict | None = None, *, req_id: int | None = 1, headers: dict | None = None):
        payload: dict = {"jsonrpc": "2.0", "method": method}
        if req_id is not None:
            payload["id"] = req_id
        if params is not None:
            payload["params"] = params
        return await self.client.post("/mcp", json=payload, headers=headers or self._auth_headers())

    async def test_health_requires_no_auth_and_marks_read_only(self):
        resp = await self.client.get("/health")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["read_only"])
        self.assertEqual(
            data["tools"],
            ["moodle_assignments", "moodle_grades", "moodle_notifications", "search_courses", "my_timetable"],
        )

    async def test_auth_rejects_missing_wrong_and_query_key(self):
        resp_missing = await self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(resp_missing.status, 401)

        resp_wrong = await self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": "Bearer wrong-key"},
        )
        self.assertEqual(resp_wrong.status, 401)

        resp_query = await self.client.post(
            f"/mcp?api_key={TEST_API_KEY}",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        self.assertEqual(resp_query.status, 401)

    async def test_auth_accepts_bearer_and_x_api_key(self):
        resp_bearer = await self._rpc("ping")
        self.assertEqual(resp_bearer.status, 200)

        resp_xkey = await self._rpc("ping", headers={"X-API-Key": TEST_API_KEY})
        self.assertEqual(resp_xkey.status, 200)

    async def test_initialize_notification_and_tools_list(self):
        init_resp = await self._rpc("initialize", {"protocolVersion": "2025-03-26"})
        self.assertEqual(init_resp.status, 200)
        self.assertTrue(init_resp.headers.get("Mcp-Session-Id"))
        init_data = await init_resp.json()
        self.assertEqual(init_data["result"]["protocolVersion"], "2025-03-26")

        notif_resp = await self._rpc("notifications/initialized", req_id=None)
        self.assertEqual(notif_resp.status, 202)

        list_resp = await self._rpc("tools/list")
        self.assertEqual(list_resp.status, 200)
        tools = (await list_resp.json())["result"]["tools"]
        self.assertEqual(len(tools), 5)
        for tool in tools:
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertFalse(tool["annotations"]["destructiveHint"])

    async def test_moodle_assignments_tool_filters_and_redacts(self):
        fake_courses = [
            MoodleCourse(course_id=101, fullname="演算法", shortname="CS1001"),
            MoodleCourse(course_id=102, fullname="資料庫", shortname="CS2002"),
        ]
        fake_assignments = [
            {
                "id": 1,
                "course_id": 101,
                "course_name": "演算法",
                "name": "HW1 動態規劃",
                "duedate": self.fixed_now + timedelta(days=2),
                "cutoffdate": None,
            },
            {
                "id": 2,
                "course_id": 102,
                "course_name": "資料庫",
                "name": "期末專題",
                "duedate": self.fixed_now + timedelta(days=40),
                "cutoffdate": None,
            },
        ]
        with (
            patch("tools.fetch_token_courses", new=AsyncMock(return_value=fake_courses)),
            patch("tools.fetch_token_assignments", new=AsyncMock(return_value=fake_assignments)),
        ):
            resp = await self._rpc("tools/call", {"name": "moodle_assignments", "arguments": {"days": 7}})
            self.assertEqual(resp.status, 200)
            body = await resp.json()
            result = body["result"]
            self.assertFalse(result["isError"])
            sc = result["structuredContent"]
            self.assertEqual(sc["count"], 1)
            self.assertEqual(sc["assignments"][0]["name"], "HW1 動態規劃")
            self.assertNotIn(TEST_MOODLE_TOKEN, result["content"][0]["text"])

    async def test_moodle_grades_tool(self):
        fake_courses = [MoodleCourse(course_id=101, fullname="演算法", shortname="CS1001")]
        fake_grades = [
            {
                "itemname": "期中考",
                "itemtype": "mod",
                "gradeformatted": "92.00",
                "percentageformatted": "92.00 %",
                "feedback": "表現優秀",
            }
        ]
        with (
            patch("tools.fetch_token_courses", new=AsyncMock(return_value=fake_courses)),
            patch("tools.fetch_token_grades", new=AsyncMock(return_value=fake_grades)),
        ):
            resp = await self._rpc("tools/call", {"name": "moodle_grades", "arguments": {"course_filter": "演算法"}})
            self.assertEqual(resp.status, 200)
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertEqual(sc["course_count"], 1)
            self.assertEqual(sc["courses"][0]["items"][0]["gradeformatted"], "92.00")

    async def test_moodle_notifications_tool_unread_filter(self):
        fake_notifs = [
            {
                "subject": "作業批改完成",
                "message": "HW1 已公布分數",
                "timecreated": self.fixed_now - timedelta(hours=1),
                "contexturl": "https://moodle2.ntust.edu.tw/mod/assign/view.php?id=1",
                "read": False,
            },
            {
                "subject": "舊通知",
                "message": "已讀內容",
                "timecreated": self.fixed_now - timedelta(days=2),
                "contexturl": "",
                "read": True,
            },
        ]
        with patch("tools.fetch_token_notifications", new=AsyncMock(return_value=fake_notifs)):
            resp = await self._rpc(
                "tools/call",
                {"name": "moodle_notifications", "arguments": {"limit": 5, "unread_only": True}},
            )
            self.assertEqual(resp.status, 200)
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertEqual(sc["count"], 1)
            self.assertEqual(sc["notifications"][0]["subject"], "作業批改完成")

    async def test_search_courses_tool(self):
        fake_outcome = SearchOutcome(
            courses=[
                {
                    "CourseNo": "GE1001301",
                    "CourseName": "英語演說",
                    "CourseTeacher": "王老師",
                    "CreditPoint": "2",
                    "Node": "R6,R7",
                    "ClassRoomNo": "IB-301",
                    "Dimension": "A",
                    "ChooseStudent": "30",
                    "Restrict2": "50",
                    "Contents": "英文授課",
                }
            ],
            used_catalog=True,
            catalog_age_seconds=10.0,
            api_failed=False,
        )
        with patch("tools.run_search", new=AsyncMock(return_value=fake_outcome)):
            resp = await self._rpc(
                "tools/call",
                {"name": "search_courses", "arguments": {"query": "週四下午英文通識", "only_available": True}},
            )
            self.assertEqual(resp.status, 200)
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertEqual(sc["returned"], 1)
            self.assertEqual(sc["courses"][0]["course_no"], "GE1001301")
            self.assertEqual(sc["courses"][0]["remaining"], 20)

    async def test_my_timetable_tool_and_day_filter(self):
        resp = await self._rpc("tools/call", {"name": "my_timetable", "arguments": {"semester": "1152", "day": "星期一"}})
        self.assertEqual(resp.status, 200)
        sc = (await resp.json())["result"]["structuredContent"]
        self.assertEqual(sc["course_count"], 1)
        self.assertEqual(sc["courses"][0]["course_name"], "演算法")
        self.assertEqual(sc["schedule"][0]["day_label"], "星期一")
        self.assertEqual(sc["schedule"][0]["classes"][0]["time"], "10:20-11:10")

        bad_resp = await self._rpc("tools/call", {"name": "my_timetable", "arguments": {"day": "星期八"}})
        self.assertEqual(bad_resp.status, 200)
        self.assertTrue((await bad_resp.json())["result"]["isError"])

    async def test_unknown_tool_and_empty_key_guard(self):
        resp = await self._rpc("tools/call", {"name": "delete_everything", "arguments": {}})
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertEqual(body["error"]["code"], -32602)

        with self.assertRaises(ValueError):
            create_app(api_key="", runtime=self.runtime)


if __name__ == "__main__":
    unittest.main()
