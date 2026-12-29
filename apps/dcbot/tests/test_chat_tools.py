import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.fernet import Fernet
from google.genai import types

from chat_agent import run_chat_turn
from chat_memory import ChatMemoryStore, sanitize_for_memory
from chat_tools import ChatToolRuntime, PendingAction, build_gemini_tools
from moodle_store import MoodleStore
from timetable_service import TimetableStore
from ui_views import ChatActionView


def _response_with_call(name, args):
    content = types.Content(
        role="model",
        parts=[types.Part(function_call=types.FunctionCall(name=name, args=args))],
    )
    candidate = MagicMock()
    candidate.content = content
    resp = MagicMock()
    resp.candidates = [candidate]
    resp.text = ""
    resp.function_calls = []
    return resp


def _response_with_text(text):
    content = types.Content(role="model", parts=[types.Part(text=text)])
    candidate = MagicMock()
    candidate.content = content
    resp = MagicMock()
    resp.candidates = [candidate]
    resp.text = text
    resp.function_calls = []
    return resp


class ChatMemoryTests(unittest.TestCase):
    def test_truncation_expiry_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [1_000_000.0]
            store = ChatMemoryStore(
                Path(tmp) / "mem.json", max_turns=20, expiry_seconds=3600,
                now_fn=lambda: now[0],
            )
            for i in range(25):
                store.append_turn("u1", f"問題{i}", f"回答{i}")
            turns = store.get_turns("u1")
            self.assertEqual(len(turns), 20)
            self.assertEqual(turns[0]["user_message"], "問題5")
            self.assertEqual(turns[-1]["user_message"], "問題24")

            # 其他使用者互不干擾
            store.append_turn("u2", "嗨", "哈囉")
            self.assertEqual(len(store.get_turns("u2")), 1)
            self.assertEqual(len(store.get_turns("u1")), 20)

            # 閒置過期自動清除
            now[0] += 3601
            self.assertEqual(store.get_turns("u1"), [])
            self.assertEqual(store.get_turns("u2"), [])

            # 清除
            store.append_turn("u1", "再問", "再答")
            self.assertTrue(store.clear("u1"))
            self.assertEqual(store.get_turns("u1"), [])
            self.assertFalse(store.clear("u1"))

    def test_sanitize_strips_secrets(self):
        cleaned = sanitize_for_memory(
            {"token": "abc", "wstoken": "x", "nested": {"api_key": "k", "ok": 1},
             "fileurl": "https://x?token=y", "name": "作業"}
        )
        self.assertNotIn("token", cleaned)
        self.assertNotIn("wstoken", cleaned)
        self.assertNotIn("fileurl", cleaned)
        self.assertEqual(cleaned["nested"], {"ok": 1})
        self.assertEqual(cleaned["name"], "作業")


class ChatToolRuntimeTests(unittest.TestCase):
    def _runtime(self, tmp, *, bound=False):
        key = Fernet.generate_key().decode("ascii")
        m_store = MoodleStore(
            bindings_path=Path(tmp) / "m.json",
            reminders_path=Path(tmp) / "r.json",
            encryption_key=key,
        )
        if bound:
            m_store.save_binding("u1", secret="dummy-token", moodle_userid=7, moodle_fullname="小明")
        t_store = TimetableStore(storage_path=Path(tmp) / "t.json", supabase=None, auto_supabase=False)
        return ChatToolRuntime(MagicMock(), "u1", timetable_store=t_store, moodle_store=m_store), t_store

    def test_unbound_moodle_guides_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = self._runtime(tmp)
            for name, args in [
                ("moodle_assignments", {}),
                ("moodle_grades", {}),
                ("moodle_notifications", {}),
                ("moodle_course_materials", {}),
                ("moodle_read_material", {"filename": "Lecture 1"}),
            ]:
                result = asyncio.run(runtime.execute_read(name, args))
                self.assertEqual(result["status"], "not_bound", name)
                self.assertIn("/moodle", result["message"])

    def test_my_timetable_credits_and_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, t_store = self._runtime(tmp)
            t_store.add_course("u1", {"CourseNo": "CS101", "CourseName": "演算法", "Node": "W3,W4", "CreditPoint": "3"}, semester="1152")
            t_store.add_course("u1", {"CourseNo": "MA101", "CourseName": "微積分", "Node": "W4,W5", "CreditPoint": "2"}, semester="1152")
            result = asyncio.run(runtime.execute_read("my_timetable", {"semester": "1152"}))
            self.assertEqual(result["course_count"], 2)
            self.assertEqual(result["total_credits"], 5.0)
            self.assertTrue(result["conflicts"])

    def test_write_prepare_and_execute_timetable(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, t_store = self._runtime(tmp)
            live = {"CourseNo": "CS101", "CourseName": "演算法", "Node": "W3,W4", "CreditPoint": "3"}
            with patch.object(runtime, "_fetch_course_by_no", new=AsyncMock(return_value=live)):
                action, result = asyncio.run(runtime.prepare_write("add_to_timetable", {"course_no": "cs101"}))
            self.assertIsNotNone(action)
            self.assertEqual(result["status"], "pending_confirmation")
            # 未確認前課表不變
            self.assertEqual(t_store.get_courses("u1", semester="1152"), [])

            executed = asyncio.run(runtime.execute_write(action))
            self.assertTrue(executed["ok"])
            self.assertEqual(len(t_store.get_courses("u1", semester="1152")), 1)

            action2, _ = asyncio.run(runtime.prepare_write("remove_from_timetable", {"course_no": "CS101"}))
            self.assertIsNotNone(action2)
            self.assertTrue(asyncio.run(runtime.execute_write(action2))["ok"])
            self.assertEqual(t_store.get_courses("u1", semester="1152"), [])

            # 不在課表時不產生待確認動作
            action3, result3 = asyncio.run(runtime.prepare_write("remove_from_timetable", {"course_no": "CS101"}))
            self.assertIsNone(action3)
            self.assertEqual(result3["status"], "not_in_timetable")

    def test_tool_definitions_cover_confirmed_list(self):
        tools = build_gemini_tools()
        names = {d.name for d in tools[0].function_declarations}
        self.assertEqual(
            names,
            {
                "search_courses", "my_timetable", "tracking_list",
                "moodle_assignments", "moodle_grades", "moodle_notifications",
                "moodle_course_materials", "moodle_read_material", "class_timetable",
                "add_tracking", "remove_tracking", "add_to_timetable", "remove_from_timetable",
            },
        )


class ChatAgentTests(unittest.TestCase):
    def test_function_call_loop_and_pending_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Fernet.generate_key().decode("ascii")
            m_store = MoodleStore(
                bindings_path=Path(tmp) / "m.json",
                reminders_path=Path(tmp) / "r.json",
                encryption_key=key,
            )
            t_store = TimetableStore(storage_path=Path(tmp) / "t.json", supabase=None, auto_supabase=False)
            runtime = ChatToolRuntime(MagicMock(), "u1", timetable_store=t_store, moodle_store=m_store)

            live = {"CourseNo": "CS101", "CourseName": "演算法", "Node": "W3", "CreditPoint": "3"}
            responses = [
                _response_with_call("search_courses", {"query": "演算法"}),
                _response_with_call("add_tracking", {"course_no": "CS101"}),
                _response_with_text("找到演算法了，已幫你準備加追蹤，按下方確認才會生效。"),
            ]
            calls = []

            async def fake_generate(contents, *, system_instruction=None, tools=None):
                calls.append(contents)
                return responses.pop(0)

            search_result = {"courses": [{"course_no": "CS101", "course_name": "演算法"}]}
            with (
                patch.object(runtime, "execute_read", new=AsyncMock(return_value=search_result)),
                patch.object(runtime, "_fetch_course_by_no", new=AsyncMock(return_value=live)),
            ):
                result = asyncio.run(
                    run_chat_turn(
                        "幫我找演算法並追蹤",
                        [{"user_message": "上一輪", "assistant_message": "好", "tools": []}],
                        runtime,
                        generate_fn=fake_generate,
                    )
                )
            self.assertIn("確認", result.text)
            self.assertEqual(len(result.pending_actions), 1)
            self.assertEqual(result.pending_actions[0].tool, "add_tracking")
            self.assertEqual([r["name"] for r in result.tool_records], ["search_courses", "add_tracking"])
            self.assertEqual(result.tools_used_labels, ["查課", "加追蹤"])
            # 歷史有進 contents
            first_contents = calls[0]
            self.assertGreaterEqual(len(first_contents), 3)

    def test_unbound_moodle_via_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Fernet.generate_key().decode("ascii")
            m_store = MoodleStore(
                bindings_path=Path(tmp) / "m.json",
                reminders_path=Path(tmp) / "r.json",
                encryption_key=key,
            )
            t_store = TimetableStore(storage_path=Path(tmp) / "t.json", supabase=None, auto_supabase=False)
            runtime = ChatToolRuntime(MagicMock(), "u1", timetable_store=t_store, moodle_store=m_store)
            responses = [
                _response_with_call("moodle_assignments", {}),
                _response_with_text("你還沒綁定 Moodle，請先用 /moodle 綁定。"),
            ]

            async def fake_generate(contents, *, system_instruction=None, tools=None):
                return responses.pop(0)

            result = asyncio.run(
                run_chat_turn("這週有什麼作業", [], runtime, generate_fn=fake_generate)
            )
            self.assertIn("/moodle", result.text)
            self.assertEqual(result.tool_records[0]["result"]["status"], "not_bound")


class ChatActionViewTests(unittest.TestCase):
    def test_confirm_executes_and_cancel_does_not(self):
        executed = []

        async def fake_execute(action):
            executed.append(action.tool)
            return {"ok": True, "message": "✅ 完成"}

        async def fake_clear():
            executed.append("clear")

        actions = [
            PendingAction(tool="add_tracking", course_no="CS101", course_name="演算法"),
            PendingAction(tool="remove_tracking", course_no="MA101", course_name="微積分"),
        ]
        view = ChatActionView(
            42, pending_actions=actions,
            execute_write_fn=fake_execute, clear_memory_fn=fake_clear,
        )
        labels = [item.label for item in view.children]
        self.assertTrue(any("確認加追蹤" in label for label in labels))
        self.assertTrue(any("清除記憶" in label for label in labels))

        def fake_interaction():
            interaction = MagicMock()
            interaction.user.id = 42
            interaction.response.defer = AsyncMock()
            interaction.response.send_message = AsyncMock()
            interaction.followup.send = AsyncMock()
            interaction.edit_original_response = AsyncMock()
            return interaction

        confirm_btn = view.children[0]
        asyncio.run(confirm_btn.callback(fake_interaction()))
        self.assertEqual(executed, ["add_tracking"])
        self.assertTrue(confirm_btn.disabled)

        cancel_btn = view.children[3]
        asyncio.run(cancel_btn.callback(fake_interaction()))
        self.assertEqual(executed, ["add_tracking"])  # 取消不執行
        self.assertTrue(cancel_btn.disabled)


if __name__ == "__main__":
    unittest.main()
