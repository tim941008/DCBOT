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
from tools import (  # noqa: E402
    ASSISTANT_GUIDE,
    CampusToolRuntime,
    READ_TOOL_NAMES,
    TOOL_DEFINITIONS,
    WRITE_TOOL_NAMES,
)
from chat_tools import clear_moodle_tool_cache  # noqa: E402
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

    async def test_health_requires_no_auth_and_lists_tools(self):
        resp = await self.client.get("/health")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["write_tools_enabled"])
        self.assertEqual(data["tools"], [t["name"] for t in TOOL_DEFINITIONS])
        self.assertEqual(len(data["tools"]), 19)
        self.assertNotIn("moodle_submit_assignment", data["tools"])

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
        caps = init_data["result"]["capabilities"]
        self.assertIn("tools", caps)
        self.assertIn("prompts", caps)
        self.assertIn("resources", caps)
        instructions = init_data["result"]["instructions"]
        self.assertIn("先講結論", instructions)
        self.assertIn("confirmed=true", instructions)
        self.assertIn("繳交作業不包進 MCP", instructions)

        notif_resp = await self._rpc("notifications/initialized", req_id=None)
        self.assertEqual(notif_resp.status, 202)

        list_resp = await self._rpc("tools/list")
        self.assertEqual(list_resp.status, 200)
        tools = (await list_resp.json())["result"]["tools"]
        self.assertEqual(len(tools), 19)
        names = {t["name"] for t in tools}
        self.assertEqual(names, READ_TOOL_NAMES | WRITE_TOOL_NAMES)
        self.assertTrue(
            {"tracking_list", "class_timetable", "get_weather", "my_settings",
             "schedule_combinations"} <= names
        )
        self.assertTrue(
            {"add_tracking", "remove_tracking", "add_to_timetable",
             "remove_from_timetable", "update_settings",
             "apply_schedule_combination"} <= names
        )
        # 音樂、繳交作業、解除綁定不包進 MCP
        self.assertFalse(
            {"music_play", "moodle_submit_assignment", "moodle_unbind"} & names
        )
        for tool in tools:
            # 描述寫給 LLM：何時用/參數/回傳解讀，長度足以說明
            self.assertGreater(len(tool["description"]), 80, tool["name"])
            if tool["name"] in WRITE_TOOL_NAMES:
                self.assertFalse(tool["annotations"]["readOnlyHint"], tool["name"])
                self.assertIn("confirmed=true", tool["description"], tool["name"])
                self.assertIn("使用者明確同意", tool["description"], tool["name"])
                self.assertIn("confirmed", tool["inputSchema"]["properties"])
            else:
                self.assertTrue(tool["annotations"]["readOnlyHint"], tool["name"])
                self.assertFalse(tool["annotations"]["destructiveHint"], tool["name"])

    async def test_moodle_assignments_tool_filters_and_redacts(self):
        clear_moodle_tool_cache()
        now = datetime.now(TAIPEI_TZ)
        start = int((now - timedelta(days=30)).timestamp())
        fake_courses = [
            MoodleCourse(course_id=101, fullname="演算法", shortname="CS1001", startdate=start),
            MoodleCourse(course_id=102, fullname="資料庫", shortname="CS2002", startdate=start),
        ]
        fake_assignments = [
            {
                "id": 1,
                "course_id": 101,
                "course_name": "演算法",
                "name": "HW1 動態規劃",
                "duedate": now + timedelta(days=2),
                "cutoffdate": None,
            },
            {
                "id": 2,
                "course_id": 102,
                "course_name": "資料庫",
                "name": "期末專題",
                "duedate": now + timedelta(days=40),
                "cutoffdate": None,
            },
        ]
        with (
            patch("chat_tools.fetch_token_courses", new=AsyncMock(return_value=fake_courses)),
            patch("chat_tools.fetch_token_assignments", new=AsyncMock(return_value=fake_assignments)),
            patch(
                "chat_tools.fetch_token_submission_status",
                new=AsyncMock(return_value=False),
            ),
        ):
            resp = await self._rpc("tools/call", {"name": "moodle_assignments", "arguments": {"days": 7}})
            self.assertEqual(resp.status, 200)
            result = (await resp.json())["result"]
            self.assertFalse(result["isError"])
            sc = result["structuredContent"]
            # 摘要 + 最急，讓 LLM 先講結論
            self.assertEqual(sc["summary"]["unsubmitted"], 1)
            self.assertEqual(sc["summary"]["due_within_7d_unsubmitted"], 1)
            self.assertIn("HW1 動態規劃", sc["summary"]["most_urgent"])
            self.assertEqual(sc["urgent_assignments"][0]["name"], "HW1 動態規劃")
            self.assertEqual(sc["urgent_assignments"][0]["submission_status"], "未繳交")
            self.assertIn("semester", sc)
            self.assertNotIn(TEST_MOODLE_TOKEN, result["content"][0]["text"])

    async def test_moodle_assignment_detail_extracts_text_and_hides_fileurl(self):
        secret_fileurl = "https://moodle2.ntust.edu.tw/webservice/pluginfile.php/123/mod_assign/introattachment/0/hw1.txt"
        fake_detail = {
            "id": 55,
            "course_id": 101,
            "course_name": "演算法",
            "name": "HW1 動態規劃",
            "intro": "請實作最長共同子序列（LCS）。",
            "duedate": self.fixed_now + timedelta(days=3),
            "cutoffdate": None,
            "attachments": [
                {
                    "filename": "hw1.txt",
                    "filesize": 42,
                    "mimetype": "text/plain",
                    "fileurl": secret_fileurl,
                }
            ],
        }
        with (
            patch("tools.fetch_token_assignment_detail", new=AsyncMock(return_value=fake_detail)),
            patch("tools.download_moodle_file", new=AsyncMock(return_value="題目一：請證明時間複雜度 O(mn)".encode("utf-8"))),
        ):
            resp = await self._rpc(
                "tools/call",
                {"name": "moodle_assignment_detail", "arguments": {"course_id": 101, "assignment_id": 55}},
            )
            self.assertEqual(resp.status, 200)
            result = (await resp.json())["result"]
            self.assertFalse(result["isError"])
            sc = result["structuredContent"]
            self.assertEqual(sc["intro"], "請實作最長共同子序列（LCS）。")
            self.assertEqual(sc["attachment_count"], 1)
            self.assertEqual(sc["attachments"][0]["status"], "extracted")
            self.assertIn("時間複雜度 O(mn)", sc["attachments"][0]["text_content"])
            # 確保不洩漏 fileurl 與 wstoken
            raw_text = result["content"][0]["text"]
            self.assertNotIn(secret_fileurl, raw_text)
            self.assertNotIn(TEST_MOODLE_TOKEN, raw_text)

    async def test_submit_music_unbind_tools_not_packaged(self):
        # 繳交作業、音樂、解除綁定不包進 MCP：呼叫應回未知工具
        for name in ("moodle_submit_assignment", "music_play", "moodle_unbind"):
            resp = await self._rpc("tools/call", {"name": name, "arguments": {}})
            body = await resp.json()
            self.assertEqual(body["error"]["code"], -32602, name)

    async def test_moodle_course_materials_and_read_pptx(self):
        import io
        import zipfile

        # Build a minimal valid PPTX in memory
        pptx_buf = io.BytesIO()
        with zipfile.ZipFile(pptx_buf, "w") as zf:
            zf.writestr(
                "ppt/slides/slide1.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Lecture 4: Dynamic Programming</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld>"
                "</p:sld>",
            )
        pptx_bytes = pptx_buf.getvalue()

        secret_url = "https://moodle2.ntust.edu.tw/webservice/pluginfile.php/88/mod_resource/content/1/Lecture%204.pptx"
        fake_courses = [MoodleCourse(course_id=101, fullname="演算法", shortname="CS1001")]
        fake_sections = [
            {
                "name": "第 4 週",
                "modules": [
                    {
                        "name": "Lecture 4 投影片",
                        "modname": "resource",
                        "url": "https://moodle2.ntust.edu.tw/mod/resource/view.php?id=88",
                        "file_count": 1,
                        "files": ["Lecture 4.pptx"],
                        "file_entries": [
                            {
                                "filename": "Lecture 4.pptx",
                                "filesize": len(pptx_bytes),
                                "mimetype": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                                "fileurl": secret_url,
                            }
                        ],
                    }
                ],
            }
        ]

        with (
            patch("chat_tools.fetch_token_courses", new=AsyncMock(return_value=fake_courses)),
            patch("chat_tools.fetch_token_course_contents", new=AsyncMock(return_value=fake_sections)),
            patch("chat_tools.download_moodle_file", new=AsyncMock(return_value=pptx_bytes)),
        ):
            list_resp = await self._rpc(
                "tools/call",
                {"name": "moodle_course_materials", "arguments": {"course_filter": "演算法"}},
            )
            self.assertEqual(list_resp.status, 200)
            list_res = (await list_resp.json())["result"]
            self.assertFalse(list_res["isError"])
            self.assertEqual(list_res["structuredContent"]["courses"][0]["sections"][0]["items"][0]["files"], ["Lecture 4.pptx"])
            self.assertNotIn(secret_url, list_res["content"][0]["text"])

            read_resp = await self._rpc(
                "tools/call",
                {"name": "moodle_read_material", "arguments": {"filename": "Lecture 4"}},
            )
            self.assertEqual(read_resp.status, 200)
            read_res = (await read_resp.json())["result"]
            self.assertFalse(read_res["isError"])
            sc = read_res["structuredContent"]
            self.assertEqual(sc["filename"], "Lecture 4.pptx")
            self.assertEqual(sc["status"], "extracted")
            self.assertIn("Lecture 4: Dynamic Programming", sc["text_content"])
            self.assertNotIn(secret_url, read_res["content"][0]["text"])
            self.assertNotIn(TEST_MOODLE_TOKEN, read_res["content"][0]["text"])

    async def test_moodle_read_material_xlsx_and_format_descriptions(self):
        import io
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Scores"
        sheet.append(["Name", "Score"])
        sheet.append(["Amy", 95])
        buf = io.BytesIO()
        workbook.save(buf)
        xlsx_bytes = buf.getvalue()
        fake_courses = [MoodleCourse(course_id=102, fullname="超大型積體電路設計導論", shortname="EE3408")]
        fake_sections = [{
            "name": "成績",
            "modules": [{
                "name": "VLSI Score",
                "modname": "resource",
                "file_count": 1,
                "files": ["VLSI_Score.xlsx"],
                "file_entries": [{
                    "filename": "VLSI_Score.xlsx",
                    "filesize": len(xlsx_bytes),
                    "mimetype": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "fileurl": "https://moodle2.ntust.edu.tw/webservice/pluginfile.php/99/mod_resource/content/1/VLSI_Score.xlsx",
                }],
            }],
        }]
        with (
            patch("chat_tools.fetch_token_courses", new=AsyncMock(return_value=fake_courses)),
            patch("chat_tools.fetch_token_course_contents", new=AsyncMock(return_value=fake_sections)),
            patch("chat_tools.download_moodle_file", new=AsyncMock(return_value=xlsx_bytes)),
        ):
            resp = await self._rpc(
                "tools/call",
                {"name": "moodle_read_material", "arguments": {"filename": "VLSI_Score.xlsx"}},
            )
        self.assertEqual(resp.status, 200)
        result = (await resp.json())["result"]
        self.assertFalse(result["isError"])
        sc = result["structuredContent"]
        self.assertEqual(sc["filename"], "VLSI_Score.xlsx")
        self.assertEqual(sc["status"], "extracted")
        self.assertIn("--- Sheet: Scores", sc["text_content"])
        self.assertIn("Amy | 95", sc["text_content"])

        descriptions = {tool["name"]: tool["description"] for tool in TOOL_DEFINITIONS}
        self.assertIn("XLSX/XLS", descriptions["moodle_read_material"])
        self.assertIn("ZIP（只列目錄）", descriptions["moodle_read_material"])
        self.assertIn("XLSX/XLS", descriptions["moodle_assignment_detail"])
        self.assertIn("不要宣稱不支援 xlsx", ASSISTANT_GUIDE)

    async def test_moodle_grades_tool(self):
        clear_moodle_tool_cache()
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
            patch("chat_tools.fetch_token_courses", new=AsyncMock(return_value=fake_courses)),
            patch("chat_tools.fetch_token_grades", new=AsyncMock(return_value=fake_grades)),
        ):
            resp = await self._rpc("tools/call", {"name": "moodle_grades", "arguments": {"course_filter": "演算法"}})
            self.assertEqual(resp.status, 200)
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertEqual(sc["course_count"], 1)
            self.assertEqual(sc["courses"][0]["items"][0]["grade"], "92.00")
            self.assertEqual(sc["summary"]["graded_items"], 1)

    async def test_moodle_notifications_tool_unread_filter(self):
        clear_moodle_tool_cache()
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
        with (
            patch("chat_tools.fetch_token_notifications", new=AsyncMock(return_value=fake_notifs)),
            patch(
                "chat_tools.fetch_token_courses",
                new=AsyncMock(return_value=[MoodleCourse(course_id=101, fullname="演算法", shortname="CS1001")]),
            ),
        ):
            resp = await self._rpc(
                "tools/call",
                {"name": "moodle_notifications", "arguments": {"limit": 5, "unread_only": True, "semester": "all"}},
            )
            self.assertEqual(resp.status, 200)
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertEqual(sc["count"], 1)
            self.assertEqual(sc["summary"]["unread"], 1)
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
        with patch("chat_tools.run_search", new=AsyncMock(return_value=fake_outcome)):
            resp = await self._rpc(
                "tools/call",
                {"name": "search_courses", "arguments": {"query": "週四下午英文通識", "only_available": True}},
            )
            self.assertEqual(resp.status, 200)
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertEqual(sc["returned"], 1)
            self.assertEqual(sc["courses"][0]["course_no"], "GE1001301")
            self.assertEqual(sc["courses"][0]["remaining"], 20)
            self.assertEqual(sc["courses"][0]["dimension_label"], "哲學、邏輯與倫理")
            self.assertIn("conflicts_with_my_timetable", sc["courses"][0])

    async def test_my_timetable_tool_and_day_filter(self):
        resp = await self._rpc("tools/call", {"name": "my_timetable", "arguments": {"semester": "1152", "day": "星期一"}})
        self.assertEqual(resp.status, 200)
        sc = (await resp.json())["result"]["structuredContent"]
        self.assertEqual(sc["course_count"], 1)
        self.assertEqual(sc["courses"][0]["course_name"], "演算法")
        self.assertEqual(sc["schedule"][0]["day_label"], "週一")
        self.assertEqual(sc["schedule"][0]["classes"][0]["time"], "10:20-11:10")

        bad_resp = await self._rpc("tools/call", {"name": "my_timetable", "arguments": {"day": "星期八"}})
        self.assertEqual(bad_resp.status, 200)
        self.assertTrue((await bad_resp.json())["result"]["isError"])


    async def test_prompts_and_resources_guide(self):
        list_resp = await self._rpc("prompts/list")
        prompts = (await list_resp.json())["result"]["prompts"]
        self.assertEqual([p["name"] for p in prompts], ["campus_assistant"])

        get_resp = await self._rpc("prompts/get", {"name": "campus_assistant"})
        messages = (await get_resp.json())["result"]["messages"]
        self.assertIn("先講結論", messages[0]["content"]["text"])
        self.assertIn("音樂播放不包進 MCP", messages[0]["content"]["text"])
        self.assertIn("Discord 使用 `/moodle`", messages[0]["content"]["text"])

        bad_resp = await self._rpc("prompts/get", {"name": "nope"})
        self.assertEqual((await bad_resp.json())["error"]["code"], -32602)

        res_resp = await self._rpc("resources/list")
        resources = (await res_resp.json())["result"]["resources"]
        self.assertEqual(resources[0]["uri"], "ntust-campus://guide")

        read_resp = await self._rpc("resources/read", {"uri": "ntust-campus://guide"})
        contents = (await read_resp.json())["result"]["contents"]
        self.assertEqual(contents[0]["text"], ASSISTANT_GUIDE)
        self.assertIn("兩段式", contents[0]["text"])

    async def test_new_read_tools(self):
        # tracking_list
        with (
            patch(
                "database.get_user_tracking_records",
                return_value=[{"course_no": "CS1001301", "course_name": "演算法", "note": ""}],
            ),
            patch(
                "chat_tools.ChatToolRuntime._fetch_course_by_no",
                new=AsyncMock(return_value={
                    "CourseNo": "CS1001301", "CourseName": "演算法", "CourseTeacher": "林老師",
                    "CreditPoint": "3", "Node": "M3,M4", "ClassRoomNo": "RB-105",
                    "ChooseStudent": "40", "Restrict2": "50",
                }),
            ),
        ):
            resp = await self._rpc("tools/call", {"name": "tracking_list", "arguments": {}})
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertEqual(sc["count"], 1)
            self.assertEqual(sc["courses"][0]["remaining"], 10)

        # class_timetable
        with patch(
            "chat_tools.fetch_class_timetable",
            new=AsyncMock(return_value={
                "dept_label": "電機三甲", "total_required": 1, "total_elective": 0,
                "courses": [{
                    "CourseNo": "EE3001301", "CourseName": "控制系統", "CourseTeacher": "黃老師",
                    "CreditPoint": "3", "Node": "T2,T3", "ClassRoomNo": "EE-1",
                    "ChooseStudent": "50", "Restrict2": "60", "is_required": True,
                }],
                "notices": [],
            }),
        ):
            resp = await self._rpc("tools/call", {"name": "class_timetable", "arguments": {}})
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertEqual(sc["dept_label"], "電機三甲")
            self.assertTrue(sc["courses"][0]["required"])

        # get_weather
        with patch(
            "chat_tools.fetch_weather",
            new=AsyncMock(return_value={"location": "台北", "days": [{"date": "2026-12-31", "rain_probability": 80}]}),
        ):
            resp = await self._rpc(
                "tools/call", {"name": "get_weather", "arguments": {"location": "台北", "days": 2}}
            )
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertEqual(sc["location"], "台北")

        # my_settings
        with patch(
            "chat_tools.get_user_settings",
            return_value={
                "dept_label": "電機三甲", "edu_code": "EE3", "grade": "3",
                "semester": "1152", "timetable_theme": "dark",
            },
        ):
            resp = await self._rpc("tools/call", {"name": "my_settings", "arguments": {}})
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertEqual(sc["academic"], "電機三甲")
            self.assertTrue(sc["configured"])
            self.assertIn("deadline_reminder", sc)

        # schedule_combinations
        async def fake_fetch(_self, course_no, semester=""):
            nodes = {"CS4001301": "F3,F4", "EE4002301": "R6,R7"}
            return {
                "CourseNo": course_no, "CourseName": course_no, "Node": nodes[course_no],
                "ClassRoomNo": "R1", "CourseTeacher": "師", "CreditPoint": "3",
            }

        with patch("chat_tools.ChatToolRuntime._fetch_course_by_no", new=fake_fetch):
            resp = await self._rpc(
                "tools/call",
                {"name": "schedule_combinations",
                 "arguments": {"course_nos": "CS4001301,EE4002301", "semester": "1152"}},
            )
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertTrue(sc["combinations"])
            self.assertIn("apply_schedule_combination", sc["message"])

    async def test_write_tools_two_step_confirmation(self):
        async def fake_fetch(_self, course_no, semester=""):
            return {
                "CourseNo": course_no, "CourseName": "新課程", "CourseTeacher": "師",
                "CreditPoint": "3", "Node": "M3", "ClassRoomNo": "R9",
                "ChooseStudent": "10", "Restrict2": "50",
            }

        # add_to_timetable：未確認不執行、摘要含衝堂；確認後才加入
        with patch("chat_tools.ChatToolRuntime._fetch_course_by_no", new=fake_fetch):
            resp = await self._rpc(
                "tools/call",
                {"name": "add_to_timetable",
                 "arguments": {"course_no": "CS9999301", "semester": "1152"}},
            )
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertEqual(sc["status"], "pending_confirmation")
            self.assertFalse(sc["executed"])
            self.assertTrue(sc["requires_user_confirmation"])
            self.assertIn("衝堂", sc["detail"])  # 與既有週一 M3 演算法衝堂
            courses = self.timetable_store.get_courses(TEST_USER_ID, semester="1152")
            self.assertNotIn("CS9999301", [c.get("course_no") for c in courses])

            resp = await self._rpc(
                "tools/call",
                {"name": "add_to_timetable",
                 "arguments": {"course_no": "CS9999301", "semester": "1152", "confirmed": True}},
            )
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertTrue(sc["executed"])
            self.assertTrue(sc["ok"])
            courses = self.timetable_store.get_courses(TEST_USER_ID, semester="1152")
            self.assertIn("CS9999301", [c.get("course_no") for c in courses])

        # remove_from_timetable：參數 user_id 冒充他人會被忽略，只動自己的
        self.timetable_store.add_course(
            "222",
            {"CourseNo": "CS1001301", "CourseName": "別人的演算法", "CourseTeacher": "師",
             "CreditPoint": "3", "Node": "M3", "ClassRoomNo": "R1"},
            semester="1152",
        )
        resp = await self._rpc(
            "tools/call",
            {"name": "remove_from_timetable",
             "arguments": {"course_no": "CS1001301", "semester": "1152",
                           "confirmed": True, "user_id": "222"}},
        )
        sc = (await resp.json())["result"]["structuredContent"]
        self.assertTrue(sc["ok"])
        other = self.timetable_store.get_courses("222", semester="1152")
        self.assertIn("CS1001301", [c.get("course_no") for c in other])

    async def test_write_tracking_and_settings_confirmation(self):
        async def fake_fetch(_self, course_no, semester=""):
            return {
                "CourseNo": course_no, "CourseName": "追蹤課", "CourseTeacher": "師",
                "CreditPoint": "3", "Node": "F2", "ClassRoomNo": "R2",
                "ChooseStudent": "49", "Restrict2": "50",
            }

        inserted = {}

        def fake_insert(supabase, user_id, course_no, course_name):
            inserted.update(user_id=user_id, course_no=course_no)
            return True

        with (
            patch("chat_tools.ChatToolRuntime._fetch_course_by_no", new=fake_fetch),
            patch("database.insert_tracking_record", side_effect=fake_insert),
        ):
            resp = await self._rpc(
                "tools/call", {"name": "add_tracking", "arguments": {"course_no": "CS2001301"}}
            )
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertFalse(sc["executed"])
            self.assertIn("同步", sc["detail"])
            self.assertEqual(inserted, {})

            resp = await self._rpc(
                "tools/call",
                {"name": "add_tracking",
                 "arguments": {"course_no": "CS2001301", "confirmed": True}},
            )
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertTrue(sc["ok"])
            self.assertEqual(inserted, {"user_id": TEST_USER_ID, "course_no": "CS2001301"})

        deleted = {}
        with (
            patch(
                "database.get_tracking_record",
                return_value={"course_no": "CS2001301", "course_name": "追蹤課"},
            ),
            patch(
                "database.delete_tracking_record",
                side_effect=lambda sb, uid, cno: deleted.update(user_id=uid, course_no=cno) or True,
            ),
        ):
            resp = await self._rpc(
                "tools/call",
                {"name": "remove_tracking",
                 "arguments": {"course_no": "CS2001301", "confirmed": True}},
            )
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertTrue(sc["ok"])
            self.assertEqual(deleted["user_id"], TEST_USER_ID)

        # update_settings：死線提醒偏好，未確認不寫入
        saved = {}

        def fake_upsert(user_id, **changes):
            saved.update(user_id=user_id, changes=changes)
            return {"user_id": user_id, **changes}

        with (
            patch("chat_tools.get_user_settings", return_value={}),
            patch("chat_tools.upsert_user_settings", side_effect=fake_upsert),
        ):
            resp = await self._rpc(
                "tools/call",
                {"name": "update_settings",
                 "arguments": {"deadline_reminder_thresholds": "1天前",
                               "deadline_quiet_hours": "23:00-08:00"}},
            )
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertFalse(sc["executed"])
            self.assertIn("死線提醒", sc["summary"])
            self.assertEqual(saved, {})

            resp = await self._rpc(
                "tools/call",
                {"name": "update_settings",
                 "arguments": {"deadline_reminder_thresholds": "1天前",
                               "deadline_quiet_hours": "23:00-08:00",
                               "confirmed": True}},
            )
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertTrue(sc["ok"])
            self.assertEqual(saved["user_id"], TEST_USER_ID)
            prefs = saved["changes"]["deadline_reminder_prefs"]
            self.assertEqual(prefs["thresholds"], [24])
            self.assertEqual(prefs["quiet"], "23-08")

    async def test_apply_schedule_combination_confirmation(self):
        async def fake_fetch(_self, course_no, semester=""):
            return {
                "CourseNo": course_no, "CourseName": f"課{course_no}", "CourseTeacher": "師",
                "CreditPoint": "3", "Node": "F3" if course_no.endswith("301") else "F4",
                "ClassRoomNo": "R3", "ChooseStudent": "10", "Restrict2": "50",
            }

        with patch("chat_tools.ChatToolRuntime._fetch_course_by_no", new=fake_fetch):
            resp = await self._rpc(
                "tools/call",
                {"name": "apply_schedule_combination",
                 "arguments": {"course_nos": "CS3001301,CS3002301", "semester": "1152"}},
            )
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertFalse(sc["executed"])
            courses = self.timetable_store.get_courses(TEST_USER_ID, semester="1152")
            self.assertNotIn("CS3001301", [c.get("course_no") for c in courses])

            resp = await self._rpc(
                "tools/call",
                {"name": "apply_schedule_combination",
                 "arguments": {"course_nos": "CS3001301,CS3002301",
                               "semester": "1152", "confirmed": True}},
            )
            sc = (await resp.json())["result"]["structuredContent"]
            self.assertTrue(sc["ok"])
            courses = self.timetable_store.get_courses(TEST_USER_ID, semester="1152")
            nos = [c.get("course_no") for c in courses]
            self.assertIn("CS3001301", nos)
            self.assertIn("CS3002301", nos)

    async def test_not_bound_guidance_for_mcp(self):
        clear_moodle_tool_cache()
        runtime = CampusToolRuntime(
            moodle_store=MoodleStore(
                bindings_path=Path(self._tmpdir.name) / "empty_b.json",
                reminders_path=Path(self._tmpdir.name) / "empty_r.json",
                encryption_key=Fernet.generate_key().decode("ascii"),
            ),
            timetable_store=self.timetable_store,
        )
        result = await runtime.call_tool("moodle_assignments", {}, user_id="999")
        self.assertEqual(result["status"], "not_bound")
        self.assertIn("/moodle", result["message"])
        self.assertNotIn("按鈕", result["message"])

    async def test_unknown_tool_and_empty_key_guard(self):
        resp = await self._rpc("tools/call", {"name": "delete_everything", "arguments": {}})
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertEqual(body["error"]["code"], -32602)

        with self.assertRaises(ValueError):
            create_app(api_key="", runtime=self.runtime)

    async def test_oauth21_discovery_dcr_pkce_and_token_flow(self):
        import base64
        import hashlib
        from urllib.parse import parse_qs, urlsplit

        # 1. 401 advertises RFC 9728 resource_metadata
        unauth = await self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(unauth.status, 401)
        self.assertIn("resource_metadata=", unauth.headers.get("WWW-Authenticate", ""))

        # 2. Protected resource & authorization server metadata
        prm = await self.client.get("/.well-known/oauth-protected-resource")
        self.assertEqual(prm.status, 200)
        prm_data = await prm.json()
        self.assertTrue(prm_data["resource"].endswith("/mcp"))

        asm = await self.client.get("/.well-known/oauth-authorization-server")
        self.assertEqual(asm.status, 200)
        asm_data = await asm.json()
        self.assertIn("S256", asm_data["code_challenge_methods_supported"])

        # 3. Dynamic Client Registration
        reg = await self.client.post(
            "/oauth/register",
            json={
                "client_name": "Gemini Web",
                "redirect_uris": ["https://gemini.google.com/oauth/callback"],
                "token_endpoint_auth_method": "none",
            },
        )
        self.assertEqual(reg.status, 201)
        client_id = (await reg.json())["client_id"]

        # 4. Authorization Code + PKCE
        verifier = "test-pkce-verifier-string-0123456789abcdef"
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")

        # Wrong key stays on consent page (200) instead of redirecting
        bad_auth = await self.client.post(
            "/oauth/authorize",
            data={
                "client_id": client_id,
                "redirect_uri": "https://gemini.google.com/oauth/callback",
                "state": "xyz",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "api_key": "wrong-key",
            },
            allow_redirects=False,
        )
        self.assertEqual(bad_auth.status, 200)

        # Correct key redirects with authorization code
        ok_auth = await self.client.post(
            "/oauth/authorize",
            data={
                "client_id": client_id,
                "redirect_uri": "https://gemini.google.com/oauth/callback",
                "state": "xyz",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "api_key": TEST_API_KEY,
            },
            allow_redirects=False,
        )
        self.assertEqual(ok_auth.status, 302)
        qs = parse_qs(urlsplit(ok_auth.headers["Location"]).query)
        self.assertEqual(qs["state"][0], "xyz")
        code = qs["code"][0]

        # 5. Exchange code for access + refresh token
        tok_resp = await self.client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": "https://gemini.google.com/oauth/callback",
                "client_id": client_id,
                "code_verifier": verifier,
            },
        )
        self.assertEqual(tok_resp.status, 200)
        tok_data = await tok_resp.json()
        access_token = tok_data["access_token"]
        refresh_token = tok_data["refresh_token"]

        # 6. Call /mcp using OAuth access token
        mcp_resp = await self._rpc("tools/list", headers={"Authorization": f"Bearer {access_token}"})
        self.assertEqual(mcp_resp.status, 200)
        self.assertEqual(len((await mcp_resp.json())["result"]["tools"]), 19)

        # 7. Refresh token issues a new valid access token
        ref_resp = await self.client.post(
            "/oauth/token",
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        )
        self.assertEqual(ref_resp.status, 200)
        new_access = (await ref_resp.json())["access_token"]
        mcp_resp2 = await self._rpc("ping", headers={"Authorization": f"Bearer {new_access}"})
        self.assertEqual(mcp_resp2.status, 200)



class TestMcpMultiUser(AioHTTPTestCase):
    """多人個人 key：A/B 課表隔離、重新產生舊 key 失效、管理員 key 相容。"""

    async def get_application(self):
        from mcp_keys import McpKeyStore

        self._tmpdir = tempfile.TemporaryDirectory()
        tmp = Path(self._tmpdir.name)
        self.timetable_store = TimetableStore(
            storage_path=tmp / "timetables.json", supabase=None, auto_supabase=False
        )
        for uid, course in (("111", "CourseA"), ("222", "CourseB")):
            self.timetable_store.add_course(
                uid,
                {"CourseNo": "CS1", "CourseName": course, "CourseTeacher": "師",
                 "CreditPoint": "3", "Node": "M3", "ClassRoomNo": "R1"},
                semester="1152",
            )
        self.key_store = McpKeyStore(path=tmp / "mcp_keys.json")
        self.key_a = self.key_store.issue_key(111)
        self.key_b = self.key_store.issue_key(222)
        runtime = CampusToolRuntime(
            moodle_store=MoodleStore(
                bindings_path=tmp / "b.json", reminders_path=tmp / "r.json",
                encryption_key=Fernet.generate_key().decode("ascii"),
            ),
            timetable_store=self.timetable_store,
            default_user_id="111",
        )
        return create_app(api_key=TEST_API_KEY, runtime=runtime, key_store=self.key_store)

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self._tmpdir.cleanup()

    async def _timetable_text(self, key: str) -> tuple[int, str]:
        resp = await self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": "my_timetable", "arguments": {}}},
            headers={"Authorization": f"Bearer {key}"},
        )
        return resp.status, await resp.text()

    async def test_personal_keys_isolate_users(self):
        status, text = await self._timetable_text(self.key_a)
        self.assertEqual(status, 200)
        self.assertIn("CourseA", text)
        self.assertNotIn("CourseB", text)
        status, text = await self._timetable_text(self.key_b)
        self.assertIn("CourseB", text)
        self.assertNotIn("CourseA", text)


    async def test_personal_key_write_isolation(self):
        # A 的 KEY 確認移出自己的課，不影響 B 的同課號課程
        resp = await self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": "remove_from_timetable",
                             "arguments": {"course_no": "CS1", "semester": "1152",
                                           "confirmed": True, "user_id": "222"}}},
            headers={"Authorization": f"Bearer {self.key_a}"},
        )
        self.assertEqual(resp.status, 200)
        sc = (await resp.json())["result"]["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertEqual(self.timetable_store.get_courses("111", semester="1152"), [])
        b_courses = self.timetable_store.get_courses("222", semester="1152")
        self.assertEqual([c.get("course_name") for c in b_courses], ["CourseB"])

    async def test_regen_invalidates_old_key_and_admin_key_compat(self):
        self.key_store.issue_key(111)
        status, _ = await self._timetable_text(self.key_a)
        self.assertEqual(status, 401)
        status, text = await self._timetable_text(TEST_API_KEY)  # 管理員 .env key → default user
        self.assertEqual(status, 200)
        self.assertIn("CourseA", text)


if __name__ == "__main__":
    unittest.main()
