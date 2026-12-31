import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.fernet import Fernet
from google.genai import types

from chat_agent import SYSTEM_INSTRUCTION, ChatTurnResult, run_chat_turn
from chat_memory import ChatMemoryStore, sanitize_for_memory
from chat_tools import ChatToolRuntime, PendingAction, build_gemini_tools, clear_moodle_tool_cache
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
                self.assertIn("🎓 前往綁定", result["message"])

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
                "moodle_course_materials", "moodle_read_material", "moodle_assignment_analysis",
                "class_timetable", "get_weather", "music_queue", "my_settings",
                "timetable_image", "schedule_combinations", "mcp_status", "mcp_setup_tutorial",
                "add_tracking", "remove_tracking", "add_to_timetable", "remove_from_timetable",
                "music_play", "music_pause", "music_resume", "music_next", "music_stop",
                "music_volume", "update_settings", "apply_schedule_combination",
                "moodle_unbind", "mcp_issue_key", "mcp_tunnel", "moodle_submit_assignment",
                "set_timetable_background", "import_timetable_screenshot",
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

            async def fake_generate(contents, *, system_instruction=None, tools=None, **kwargs):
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

            async def fake_generate(contents, *, system_instruction=None, tools=None, **kwargs):
                return responses.pop(0)

            result = asyncio.run(
                run_chat_turn("這週有什麼作業", [], runtime, generate_fn=fake_generate)
            )
            self.assertIn("/moodle", result.text)
            self.assertEqual(result.tool_records[0]["result"]["status"], "not_bound")
            self.assertTrue(result.needs_moodle_binding)
            self.assertFalse(result.needs_settings)
            self.assertIn("前往綁定", result.tool_records[0]["result"]["message"])


    def test_isolated_command_marker_cleaned_from_model_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Fernet.generate_key().decode("ascii")
            m_store = MoodleStore(
                bindings_path=Path(tmp) / "m.json",
                reminders_path=Path(tmp) / "r.json",
                encryption_key=key,
            )
            t_store = TimetableStore(storage_path=Path(tmp) / "t.json", supabase=None, auto_supabase=False)
            runtime = ChatToolRuntime(MagicMock(), "u1", timetable_store=t_store, moodle_store=m_store)

            async def fake_generate(contents, *, system_instruction=None, tools=None, **kwargs):
                return _response_with_text("這是你 1152 學期的課表，總計 18 學分。\n\n!課表\n")

            result = asyncio.run(
                run_chat_turn("課表", [], runtime, generate_fn=fake_generate)
            )
            self.assertNotIn("!課表", result.text)
            self.assertIn("總計 18 學分", result.text)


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


class ChatGuidanceTests(unittest.TestCase):
    def test_capability_list_in_system_instruction(self):
        for phrase in (
            "你能做什麼",
            "能直接查（唯讀）",
            "查課",
            "Moodle 作業",
            "天氣",
            "確認按鈕",
            "確認按鈕",
            "第一次綁定 Moodle",
            "領取／重新產生 MCP KEY",
            "改設定",
            "播放",
            "換課表背景圖",
            "只有第一次綁定 Moodle 引導指令",
            "沒有工具結果證明完成前",
            "不可宣稱已設定／已完成",
            "附件意圖分清楚，不要混淆或扯無關動作",
            "附圖＋明說匯入課表→import_timetable_screenshot",
            "附圖＋明說設背景→set_timetable_background",
            "只附圖沒說→先問要匯入課表",
            "matched／unmatched 分開列",
            "不要假裝全部匯入成功",
            "set_timetable_background",
            "最新學期",
            "🎓 前往綁定",
            "⚙️ 前往設定",
        ):
            self.assertIn(phrase, SYSTEM_INSTRUCTION)

    def test_answer_style_in_system_instruction(self):
        for phrase in (
            "先講結論、再給重點",
            "不講廢話、不重複問題、不逐項複誦資料",
            "以使用者身分思考",
            "給下一步建議，不要只丟資料",
            "數字與狀態以工具結果為準",
            "查不到明說查不到",
            "個人未繳不代表整組未繳",
            "短段落＋條列，重點用粗體",
            "逾期／緊急標示清楚",
            "emoji 少用，不要客服腔",
            "很高興為您服務",
            "給 2–3 個具體選項讓他選，不要開放式反問",
            "寫入操作確認前先講清楚會發生什麼",
            "不可假裝完成",
            "閒聊也能聊",
            "不要偏離校園助理定位太遠",
            "你是 DCBOT 校園助理",
            "不要自稱台科大系統或學校官方系統",
            # 既有功能規則保留
            "not_bound",
            "missing_settings",
            "dm_not_supported",
            "估算，非保證",
            "速度優先",
        ):
            self.assertIn(phrase, SYSTEM_INSTRUCTION)
        # 速度包壓縮成果：改寫後仍控制長度，避免拖慢
        self.assertLessEqual(len(SYSTEM_INSTRUCTION), 2000)

    def test_guidance_flags_from_tool_results(self):
        result = ChatTurnResult(
            text="x",
            tool_records=[
                {"name": "class_timetable", "args": {}, "result": {"status": "missing_settings"}}
            ],
        )
        self.assertTrue(result.needs_settings)
        self.assertFalse(result.needs_moodle_binding)

    def test_guidance_buttons_open_panels(self):
        view = ChatActionView(
            42,
            show_moodle_bind_button=True,
            show_settings_button=True,
        )
        labels = [item.label for item in view.children]
        self.assertIn("🎓 前往綁定", labels)
        self.assertIn("⚙️ 前往設定", labels)

        def fake_interaction():
            interaction = MagicMock()
            interaction.user.id = 42
            interaction.response.defer = AsyncMock()
            interaction.response.send_message = AsyncMock()
            sent = MagicMock()
            interaction.followup.send = AsyncMock(return_value=sent)
            return interaction

        bind_btn = next(i for i in view.children if i.label == "🎓 前往綁定")
        interaction = fake_interaction()
        with patch(
            "moodle_store.default_moodle_store.get_binding", return_value=None
        ):
            asyncio.run(bind_btn.callback(interaction))
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        kwargs = interaction.followup.send.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertEqual(kwargs["embed"].title, "🔗 綁定 Moodle")
        self.assertEqual(type(kwargs["view"]).__name__, "MoodleSettingsView")

        settings_btn = next(i for i in view.children if i.label == "⚙️ 前往設定")
        interaction = fake_interaction()
        with patch("user_settings.get_user_settings", return_value=None):
            asyncio.run(settings_btn.callback(interaction))
        kwargs = interaction.followup.send.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertEqual(type(kwargs["view"]).__name__, "SettingsDashboardView")

    def test_guidance_buttons_absent_by_default(self):
        view = ChatActionView(42)
        labels = [item.label for item in view.children]
        self.assertNotIn("🎓 前往綁定", labels)
        self.assertNotIn("⚙️ 前往設定", labels)


class FullToolCoverageTests(unittest.TestCase):
    """全功能工具化：每類 prepare→confirm、權限、私訊音樂拒絕、學期範圍。"""

    def _runtime(self, tmp, **kwargs):
        key = Fernet.generate_key().decode("ascii")
        m_store = MoodleStore(
            bindings_path=Path(tmp) / "m.json",
            reminders_path=Path(tmp) / "r.json",
            encryption_key=key,
        )
        t_store = TimetableStore(
            storage_path=Path(tmp) / "t.json", supabase=None, auto_supabase=False
        )
        runtime = ChatToolRuntime(
            MagicMock(), "42", timetable_store=t_store, moodle_store=m_store, **kwargs
        )
        return runtime, t_store, m_store

    def test_music_dm_rejected_and_guild_prepare_confirm(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _t, _m = self._runtime(tmp)  # 私訊：guild_id=None
            action, result = asyncio.run(
                runtime.prepare_write("music_play", {"query": "周杰倫"})
            )
            self.assertIsNone(action)
            self.assertEqual(result["status"], "dm_not_supported")
            queue = asyncio.run(runtime.execute_read("music_queue", {}))
            self.assertEqual(queue["status"], "dm_not_supported")

            vm = MagicMock()
            vm.has_active_connection.return_value = True
            vm.enqueue_music = AsyncMock(return_value=0)
            vm.pause.return_value = True
            vm.set_volume.return_value = 0.8
            vm.get_queue_snapshot.return_value = {
                "connected": True, "is_playing": True, "is_paused": False,
                "volume": 0.5, "current_track": None, "music_queue": [],
            }
            runtime2, _t2, _m2 = self._runtime(
                tmp, guild_id=555, member=MagicMock(), voice_manager=vm
            )
            with patch("config.is_voice_enabled", return_value=True):
                action, result = asyncio.run(
                    runtime2.prepare_write("music_play", {"query": "周杰倫 晴天"})
                )
                self.assertIsNotNone(action)
                self.assertEqual(result["status"], "pending_confirmation")
                vm.enqueue_music.assert_not_awaited()  # 確認前不播放
                track = MagicMock(title="晴天")
                with patch(
                    "music_resolver.search_track", new=AsyncMock(return_value=track)
                ):
                    done = asyncio.run(runtime2.execute_write(action))
                self.assertTrue(done["ok"])
                vm.enqueue_music.assert_awaited_once()

                action, _ = asyncio.run(runtime2.prepare_write("music_pause", {}))
                self.assertTrue(asyncio.run(runtime2.execute_write(action))["ok"])
                vm.pause.assert_called_once_with(555)

                action, _ = asyncio.run(
                    runtime2.prepare_write("music_volume", {"volume_percent": 80})
                )
                done = asyncio.run(runtime2.execute_write(action))
                self.assertIn("80%", done["message"])

                queue = asyncio.run(runtime2.execute_read("music_queue", {}))
                self.assertTrue(queue["connected"])
                self.assertEqual(queue["volume_percent"], 50)

    def test_settings_prepare_confirm_and_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _t, _m = self._runtime(tmp)
            with patch(
                "user_settings.upsert_user_settings",
                return_value={"timetable_theme": "sakura", "exclude_external": True},
            ) as mock_upsert:
                # user_settings 模組函式被 chat_tools 直接 import，patch chat_tools 名稱
                with patch("chat_tools.upsert_user_settings", mock_upsert):
                    action, result = asyncio.run(
                        runtime.prepare_write(
                            "update_settings",
                            {"timetable_theme": "櫻花粉", "exclude_external": True},
                        )
                    )
                    self.assertIsNotNone(action)
                    mock_upsert.assert_not_called()  # 確認前不寫入
                    done = asyncio.run(runtime.execute_write(action))
                    self.assertTrue(done["ok"])
                    mock_upsert.assert_called_once()
                    kwargs = mock_upsert.call_args.kwargs
                    self.assertEqual(kwargs["timetable_theme"], "sakura")
                    self.assertTrue(kwargs["exclude_external"])
            with patch.object(runtime, "settings", return_value={"edu_code": "EE3", "dept_label": "電機三"}):
                mine = asyncio.run(runtime.execute_read("my_settings", {}))
                self.assertTrue(mine["configured"])
                self.assertEqual(mine["academic"], "電機三")

    def test_timetable_image_attached(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, t_store, _m = self._runtime(tmp)
            t_store.add_course(
                "42",
                {"CourseNo": "CS101", "CourseName": "演算法", "Node": "W3,W4", "CreditPoint": "3"},
                semester="1152",
            )
            result = asyncio.run(runtime.execute_read("timetable_image", {}))
            self.assertEqual(result["status"], "image_attached")
            self.assertEqual(result["semester"], "1152")
            self.assertEqual(len(runtime.output_files), 1)
            self.assertTrue(runtime.output_files[0][1].startswith(b"\x89PNG"))

    def test_timetable_image_reaches_chat_reply_files(self):
        # 附圖路徑：工具產圖 → run_chat_turn 回傳 files（bot.py 再附到訊息）
        with tempfile.TemporaryDirectory() as tmp:
            runtime, t_store, _m = self._runtime(tmp)
            t_store.add_course(
                "42",
                {"CourseNo": "CS101", "CourseName": "演算法", "Node": "W3,W4", "CreditPoint": "3"},
                semester="1152",
            )
            responses = [
                _response_with_call("timetable_image", {}),
                _response_with_text("這是你的課表。"),
            ]
            seen_configs = []

            async def fake_generate(contents, *, system_instruction=None, tools=None, **kwargs):
                seen_configs.append(kwargs.get("tool_config"))
                return responses.pop(0)

            result = asyncio.run(
                run_chat_turn("看課表", [], runtime, generate_fn=fake_generate)
            )
            self.assertEqual(len(result.files), 1)
            self.assertTrue(result.files[0][0].endswith(".png"))
            self.assertTrue(result.files[0][1].startswith(b"\x89PNG"))
            # 第一輪預判強制 timetable_image
            first = seen_configs[0].function_calling_config
            self.assertEqual(list(first.allowed_function_names), ["timetable_image"])

    def test_timetable_image_failure_text_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, t_store, _m = self._runtime(tmp)
            t_store.add_course(
                "42",
                {"CourseNo": "CS101", "CourseName": "演算法", "Node": "W3,W4",
                 "CreditPoint": "3", "ClassRoomNo": "TR-101"},
                semester="1152",
            )
            with patch(
                "timetable_renderer.render_weekly_timetable",
                side_effect=RuntimeError("boom"),
            ):
                result = asyncio.run(runtime.execute_read("timetable_image", {}))
            self.assertEqual(result["status"], "image_failed")
            self.assertEqual(runtime.output_files, [])
            self.assertTrue(any("演算法" in line for line in result["courses_text"]))
            self.assertIn("沒有附圖", result["message"])

    def test_set_timetable_background_prepare_confirm_and_apply(self):
        import io
        import os

        from PIL import Image

        import timetable_renderer as tr

        def image_bytes(fmt, color):
            buf = io.BytesIO()
            Image.new("RGB", (320, 240), color).save(buf, format=fmt)
            return buf.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            runtime, t_store, _m = self._runtime(tmp)
            t_store.add_course(
                "42",
                {"CourseNo": "CS101", "CourseName": "演算法", "Node": "W3,W4", "CreditPoint": "3"},
                semester="1152",
            )
            with patch.dict(os.environ, {"TIMETABLE_BG_DIR": str(Path(tmp) / "bg")}):
                before = asyncio.run(runtime.execute_read("timetable_image", {}))
                self.assertEqual(before["status"], "image_attached")
                plain_png = runtime.output_files[-1][1]
                runtime.output_files.clear()

                # 沒附件：拒絕，不產生確認動作，也沒偷偷設定
                action, result = asyncio.run(
                    runtime.prepare_write("set_timetable_background", {})
                )
                self.assertIsNone(action)
                self.assertEqual(result["status"], "no_attachment")
                self.assertIn("尚未設定", result["message"])
                self.assertFalse(tr.has_background_image("42"))

                # 格式限制：GIF 與假 PNG 都拒絕
                runtime.attachments = [
                    ("bg.gif", image_bytes("GIF", (0, 200, 0)), "image/gif")
                ]
                action, result = asyncio.run(
                    runtime.prepare_write("set_timetable_background", {})
                )
                self.assertIsNone(action)
                self.assertEqual(result["status"], "unsupported_format")

                runtime.attachments = [("fake.png", b"not an image", "image/png")]
                action, result = asyncio.run(
                    runtime.prepare_write("set_timetable_background", {})
                )
                self.assertIsNone(action)
                self.assertEqual(result["status"], "unsupported_format")

                # 大小限制：超過 8MB 拒絕
                runtime.attachments = [
                    ("big.png", b"x" * (tr.BACKGROUND_MAX_BYTES + 1), "image/png")
                ]
                action, result = asyncio.run(
                    runtime.prepare_write("set_timetable_background", {})
                )
                self.assertIsNone(action)
                self.assertEqual(result["status"], "too_large")
                self.assertFalse(tr.has_background_image("42"))

                # 正常附件：prepare 只跳確認，確認前背景不變
                runtime.attachments = [
                    ("bg.png", image_bytes("PNG", (220, 40, 40)), "image/png")
                ]
                action, prep = asyncio.run(
                    runtime.prepare_write("set_timetable_background", {})
                )
                self.assertIsNotNone(action)
                self.assertEqual(prep["status"], "pending_confirmation")
                self.assertIn("bg.png", action.detail)
                self.assertIn("僅你本人可按", action.detail)
                self.assertFalse(tr.has_background_image("42"))

                done = asyncio.run(runtime.execute_write(action))
                self.assertTrue(done["ok"])
                self.assertIn("已設定課表背景", done["message"])
                self.assertTrue(tr.has_background_image("42"))

                # 之後 timetable_image 真的套用背景（與無背景圖不同）
                after = asyncio.run(runtime.execute_read("timetable_image", {}))
                self.assertEqual(after["status"], "image_attached")
                self.assertNotEqual(runtime.output_files[-1][1], plain_png)

    def test_import_timetable_screenshot_prepare_confirm_and_unmatched(self):
        catalog_courses = [
            {"CourseNo": "CS101", "CourseName": "演算法", "Node": "W3,W4", "CreditPoint": "3"},
            {"CourseNo": "MA101", "CourseName": "微積分", "Node": "R3,R4", "CreditPoint": "2"},
        ]
        parsed = [
            {"name": "演算法", "slots": ["W3", "W4"]},
            {"name": "微積分", "slots": ["R3"]},
            {"name": "神秘課程", "slots": ["F1"]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            runtime, t_store, _m = self._runtime(tmp)
            # 既有課程與演算法 W4 衝堂，prepare 要標示
            t_store.add_course(
                "42",
                {"CourseNo": "PH101", "CourseName": "物理", "Node": "W4", "CreditPoint": "2"},
                semester="1152",
            )

            # 沒附件：拒絕，不產生確認動作
            action, result = asyncio.run(
                runtime.prepare_write("import_timetable_screenshot", {})
            )
            self.assertIsNone(action)
            self.assertEqual(result["status"], "no_attachment")
            self.assertIn("尚未匯入", result["message"])

            runtime.attachments = [("tat.png", b"fake-png-bytes", "image/png")]
            with (
                patch(
                    "tat_import.recognize_timetable_screenshot",
                    new=AsyncMock(return_value=parsed),
                ),
                patch("course_search.catalog") as mock_catalog,
            ):
                mock_catalog.ready = True
                mock_catalog.courses = catalog_courses
                action, prep = asyncio.run(
                    runtime.prepare_write("import_timetable_screenshot", {})
                )
            self.assertIsNotNone(action)
            self.assertEqual(prep["status"], "pending_confirmation")
            self.assertEqual(prep["recognized_count"], 3)
            self.assertEqual(
                [c["course_no"] for c in prep["matched"]], ["CS101", "MA101"]
            )
            # 比對失敗分開列，明說未匯入
            self.assertEqual([c["name"] for c in prep["unmatched"]], ["神秘課程"])
            self.assertIn("未匯入", action.detail)
            self.assertTrue(any("衝堂" in line for line in prep["conflicts"]))
            # 確認前課表不變（只有原本的物理）
            self.assertEqual(len(t_store.get_courses("42", semester="1152")), 1)

            done = asyncio.run(runtime.execute_write(action))
            self.assertTrue(done["ok"])
            self.assertIn("已匯入 **2** 門", done["message"])
            self.assertIn("神秘課程", done["message"])
            self.assertIn("未匯入", done["message"])
            self.assertIn("衝堂", done["message"])
            nos = {
                c["course_no"] for c in t_store.get_courses("42", semester="1152")
            }
            self.assertEqual(nos, {"PH101", "CS101", "MA101"})

            # 辨識不到課表：不產生確認動作、不假裝匯入
            with patch(
                "tat_import.recognize_timetable_screenshot",
                new=AsyncMock(return_value=[]),
            ):
                action2, result2 = asyncio.run(
                    runtime.prepare_write("import_timetable_screenshot", {})
                )
            self.assertIsNone(action2)
            self.assertEqual(result2["status"], "no_courses_recognized")
            self.assertIn("尚未匯入", result2["message"])

            # 辨識到但目錄全對不到：列 unmatched，不產生確認動作
            with (
                patch(
                    "tat_import.recognize_timetable_screenshot",
                    new=AsyncMock(
                        return_value=[{"name": "神秘課程", "slots": ["F1"]}]
                    ),
                ),
                patch("course_search.catalog") as mock_catalog,
            ):
                mock_catalog.ready = True
                mock_catalog.courses = catalog_courses
                action3, result3 = asyncio.run(
                    runtime.prepare_write("import_timetable_screenshot", {})
                )
            self.assertIsNone(action3)
            self.assertEqual(result3["status"], "no_matches")
            self.assertEqual(
                [c["name"] for c in result3["unmatched"]], ["神秘課程"]
            )

    def test_schedule_combinations_and_apply_confirm(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, t_store, _m = self._runtime(tmp)
            live = {
                "CS101": {"CourseNo": "CS101", "CourseName": "演算法", "Node": "W3,W4", "CreditPoint": "3"},
                "MA101": {"CourseNo": "MA101", "CourseName": "微積分", "Node": "R3,R4", "CreditPoint": "2"},
            }

            async def fake_fetch(no, semester=""):
                return live.get(no)

            with patch.object(runtime, "_fetch_course_by_no", side_effect=fake_fetch):
                result = asyncio.run(
                    runtime.execute_read(
                        "schedule_combinations",
                        {"course_nos": "CS101,MA101", "avoid_early": True},
                    )
                )
                self.assertTrue(result["combinations"])
                self.assertIn("避開早八", result["prefs"])
                action, prep = asyncio.run(
                    runtime.prepare_write(
                        "apply_schedule_combination", {"course_nos": "CS101,MA101"}
                    )
                )
                self.assertIsNotNone(action)
                self.assertEqual(t_store.get_courses("42", semester="1152"), [])
                done = asyncio.run(runtime.execute_write(action))
                self.assertTrue(done["ok"])
                self.assertEqual(len(t_store.get_courses("42", semester="1152")), 2)

    def test_moodle_unbind_prepare_confirm(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _t, m_store = self._runtime(tmp)
            m_store.save_binding("42", secret="tok", moodle_userid=7, moodle_fullname="小明")
            action, result = asyncio.run(runtime.prepare_write("moodle_unbind", {}))
            self.assertIsNotNone(action)
            self.assertTrue(action.danger)
            self.assertIn("死線提醒停止", action.detail)
            self.assertIsNotNone(m_store.get_binding("42"))  # 確認前未解除
            done = asyncio.run(runtime.execute_write(action))
            self.assertTrue(done["ok"])
            self.assertIsNone(m_store.get_binding("42"))

    def test_mcp_status_issue_key_and_tunnel_admin_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            from mcp_keys import McpKeyStore

            key_store = McpKeyStore(path=Path(tmp) / "keys.json")
            tunnel = MagicMock()
            tunnel.running = False
            tunnel.url = None
            tunnel.start = AsyncMock(return_value="https://demo.ngrok-free.dev")
            tunnel.missing_config = ""
            tunnel.display_url = None
            tunnel.stop = AsyncMock()
            runtime, _t, _m = self._runtime(
                tmp, mcp_key_store=key_store, tunnel_manager=tunnel, is_admin=False
            )
            with patch("mcp_admin.check_mcp_health", return_value=True):
                status = asyncio.run(runtime.execute_read("mcp_status", {}))
            self.assertFalse(status["key_issued"])
            self.assertTrue(status["server_healthy"])

            # 一般使用者不能開 tunnel
            action, result = asyncio.run(
                runtime.prepare_write("mcp_tunnel", {"action": "start"})
            )
            self.assertIsNone(action)
            self.assertEqual(result["status"], "forbidden")

            # 領 KEY：prepare 不產生、confirm 才產生且只在結果訊息出現
            action, prep = asyncio.run(runtime.prepare_write("mcp_issue_key", {}))
            self.assertIsNotNone(action)
            self.assertFalse(key_store.has_key("42"))
            done = asyncio.run(runtime.execute_write(action))
            self.assertTrue(done["ok"])
            self.assertTrue(key_store.has_key("42"))
            hint = key_store.key_hint("42")
            with patch("mcp_admin.check_mcp_health", return_value=True):
                status = asyncio.run(runtime.execute_read("mcp_status", {}))
            self.assertEqual(status["key_hint"], f"••••{hint}")
            self.assertNotIn("key", {k for k in status if k not in {"key_issued", "key_hint"}})

            # 管理員開 tunnel prepare→confirm
            admin_runtime, _t2, _m2 = self._runtime(
                tmp, mcp_key_store=key_store, tunnel_manager=tunnel, is_admin=True
            )
            action, _ = asyncio.run(
                admin_runtime.prepare_write("mcp_tunnel", {"action": "start"})
            )
            self.assertIsNotNone(action)
            tunnel.start.assert_not_awaited()
            done = asyncio.run(admin_runtime.execute_write(action))
            self.assertTrue(done["ok"])
            self.assertIn("https://demo.ngrok-free.dev/mcp", done["message"])

    def test_submit_assignment_requires_attachment_and_confirm(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _t, m_store = self._runtime(tmp)
            m_store.save_binding("42", secret="tok", moodle_userid=7, moodle_fullname="小明")
            assignment = {
                "id": 11, "course_id": 1, "course_name": "控制系統",
                "name": "HW1", "duedate": None,
            }
            with patch.object(
                runtime, "_find_assignment",
                new=AsyncMock(return_value=(("tok", 7, "https://moodle2.ntust.edu.tw"), assignment, "1152")),
            ):
                # 沒附件：拒絕，不產生確認動作
                action, result = asyncio.run(
                    runtime.prepare_write("moodle_submit_assignment", {"assignment_name": "HW1"})
                )
                self.assertIsNone(action)
                self.assertEqual(result["status"], "no_attachment")

                runtime.attachments = [("hw1.pdf", b"%PDF-fake", "application/pdf")]
                action, prep = asyncio.run(
                    runtime.prepare_write("moodle_submit_assignment", {"assignment_name": "HW1"})
                )
                self.assertIsNotNone(action)
                self.assertTrue(action.danger)
                self.assertIn("hw1.pdf", action.detail)
                self.assertIn("控制系統", action.detail)

                with (
                    patch("chat_tools.upload_moodle_draft_file", new=AsyncMock(return_value=99)) as mock_upload,
                    patch(
                        "chat_tools.submit_token_assignment",
                        new=AsyncMock(return_value={"submitted_for_grading": True, "warnings": []}),
                    ) as mock_submit,
                ):
                    mock_upload.assert_not_awaited()  # 確認前不上傳
                    done = asyncio.run(runtime.execute_write(action))
                    self.assertTrue(done["ok"])
                    self.assertIn("已正式繳交", done["message"])
                    mock_upload.assert_awaited_once()
                    self.assertTrue(mock_submit.await_args.kwargs["submit_for_grading"])

    def test_assignment_analysis_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _t, m_store = self._runtime(tmp)
            m_store.save_binding("42", secret="tok", moodle_userid=7, moodle_fullname="小明")
            assignment = {"id": 11, "course_id": 1, "course_name": "控制系統", "name": "HW1"}
            detail = {
                "course_name": "控制系統", "name": "HW1", "intro": "做根軌跡",
                "duedate": None, "cutoffdate": None, "attachments": [],
            }
            with (
                patch.object(
                    runtime, "_find_assignment",
                    new=AsyncMock(return_value=(("tok", 7, "https://moodle2.ntust.edu.tw"), assignment, "1152")),
                ),
                patch("chat_tools.fetch_token_assignment_detail", new=AsyncMock(return_value=detail)),
            ):
                result = asyncio.run(
                    runtime.execute_read("moodle_assignment_analysis", {"assignment_name": "HW1"})
                )
            self.assertEqual(result["assignment_name"], "HW1")
            self.assertIn("解題步驟", result["note"])

    def test_semester_scope_latest_default_and_all(self):
        from datetime import datetime, timedelta

        from moodle_client import MoodleCourse, TAIPEI_TZ

        with tempfile.TemporaryDirectory() as tmp:
            runtime, _t, _m = self._runtime(tmp)
            # 1152 課程 2027-02 開課、1151 課程 2026-09 開課、1142 更早
            def ts(y, m):
                return int(datetime(y, m, 15, tzinfo=TAIPEI_TZ).timestamp())

            courses = [
                MoodleCourse(course_id=1, shortname="A", fullname="新課", startdate=ts(2027, 2)),
                MoodleCourse(course_id=2, shortname="B", fullname="上學期課", startdate=ts(2026, 9)),
                MoodleCourse(course_id=3, shortname="C", fullname="舊課", startdate=ts(2026, 2)),
            ]
            scoped, label = runtime._scope_courses(courses, "")
            self.assertEqual(label, "1152")
            self.assertEqual([c.course_id for c in scoped], [1])
            scoped, label = runtime._scope_courses(courses, "1151")
            self.assertEqual([c.course_id for c in scoped], [2])
            scoped, label = runtime._scope_courses(courses, "all")
            self.assertEqual(label, "全部歷年")
            self.assertEqual(len(scoped), 3)
            # 查課/課表沒指定學期 = 最新學期
            self.assertEqual(runtime.semester(), "1152")
            self.assertEqual(runtime.semester("1142"), "1142")

    def test_notifications_unread_summary_and_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _t, m_store = self._runtime(tmp)
            m_store.save_binding("42", secret="tok", moodle_userid=7, moodle_fullname="小明")
            from datetime import datetime

            from moodle_client import MoodleCourse, TAIPEI_TZ

            now = datetime.now(TAIPEI_TZ)
            courses = [
                MoodleCourse(
                    course_id=1, shortname="A", fullname="控制系統",
                    startdate=int(now.timestamp()) - 86400 * 10,
                )
            ]
            raw = [
                {"subject": "未讀1", "message": "m1", "timecreated": now, "read": False},
                {"subject": "未讀2", "message": "m2", "timecreated": now, "read": False},
                {"subject": "已讀", "message": "m3", "timecreated": now, "read": True},
            ]
            clear_moodle_tool_cache()
            with (
                patch("chat_tools.fetch_token_courses", new=AsyncMock(return_value=courses)),
                patch(
                    "chat_tools.fetch_token_notifications",
                    new=AsyncMock(return_value=raw),
                ) as mock_notif,
            ):
                result = asyncio.run(runtime.execute_read("moodle_notifications", {}))
                self.assertEqual(result["summary"]["unread"], 2)
                self.assertEqual(len(result["unread_notifications"]), 2)
                self.assertEqual(len(result["recent_read_notifications"]), 1)
                again = asyncio.run(runtime.execute_read("moodle_notifications", {}))
                self.assertTrue(again["cached"])
                self.assertEqual(mock_notif.await_count, 1)
            clear_moodle_tool_cache()


if __name__ == "__main__":
    unittest.main()


class MoodleAssignmentsSpeedTests(unittest.TestCase):
    def _bound_runtime(self, tmp):
        key = Fernet.generate_key().decode("ascii")
        m_store = MoodleStore(
            bindings_path=Path(tmp) / "m.json",
            reminders_path=Path(tmp) / "r.json",
            encryption_key=key,
        )
        m_store.save_binding("u1", secret="dummy-token", moodle_userid=7, moodle_fullname="小明")
        t_store = TimetableStore(storage_path=Path(tmp) / "t.json", supabase=None, auto_supabase=False)
        return ChatToolRuntime(MagicMock(), "u1", timetable_store=t_store, moodle_store=m_store)

    def test_assignments_include_submitted_and_cache(self):
        from datetime import datetime, timedelta

        from chat_tools import clear_moodle_tool_cache
        from moodle_client import TAIPEI_TZ, MoodleCourse

        clear_moodle_tool_cache()
        now = datetime.now(TAIPEI_TZ)
        # 52 門課：只有 2 門近期，其餘歷年已結束
        courses = [
            MoodleCourse(course_id=1, shortname="A", fullname="控制系統",
                         visible=True, startdate=int((now - timedelta(days=30)).timestamp()),
                         enddate=int((now + timedelta(days=60)).timestamp())),
            MoodleCourse(course_id=2, shortname="B", fullname="電機機械",
                         visible=True, startdate=int((now - timedelta(days=30)).timestamp()),
                         enddate=int((now + timedelta(days=60)).timestamp())),
        ] + [
            MoodleCourse(course_id=100 + i, shortname=f"OLD{i}", fullname=f"舊課{i}",
                         visible=True, startdate=int((now - timedelta(days=700)).timestamp()),
                         enddate=int((now - timedelta(days=500)).timestamp()))
            for i in range(50)
        ]
        raw_assignments = [
            {"id": 11, "course_id": 1, "course_name": "控制系統", "name": "HW1",
             "duedate": now + timedelta(days=2), "cutoffdate": None},
            {"id": 12, "course_id": 2, "course_name": "電機機械", "name": "HW2",
             "duedate": now + timedelta(days=3), "cutoffdate": None},
            {"id": 13, "course_id": 1, "course_name": "控制系統", "name": "過期作業",
             "duedate": now - timedelta(days=30), "cutoffdate": None},
        ]
        status_map = {11: True, 12: False}
        checked_course_ids = []

        async def fake_assignments(token, courseids, base_url=""):
            checked_course_ids.append(list(courseids))
            return raw_assignments

        async def fake_status(token, assignid, base_url=""):
            return status_map.get(assignid)

        with tempfile.TemporaryDirectory() as tmp:
            runtime = self._bound_runtime(tmp)
            with (
                patch("chat_tools.fetch_token_courses", new=AsyncMock(return_value=courses)) as mock_courses,
                patch("chat_tools.fetch_token_assignments", side_effect=fake_assignments),
                patch("chat_tools.fetch_token_submission_status", side_effect=fake_status),
            ):
                result = asyncio.run(runtime.execute_read("moodle_assignments", {}))
                # 只查近期 2 門，不帶全部 52 門
                self.assertEqual(sorted(checked_course_ids[0]), [1, 2])
                self.assertEqual(result["courses_checked"], 2)
                self.assertEqual(result["total_courses"], 52)
                self.assertEqual(result["count"], 2)
                # 重點摘要：未繳進 urgent、已繳只留名稱，不整包回傳
                self.assertEqual([a["name"] for a in result["urgent_assignments"]], ["HW2"])
                self.assertIs(result["urgent_assignments"][0]["submitted"], False)
                self.assertEqual(result["submitted_names"], ["控制系統「HW1」"])
                self.assertEqual(result["summary"]["unsubmitted"], 1)
                self.assertIn("HW2", result["summary"]["most_urgent"])
                self.assertEqual(result["unsubmitted_count"], 1)
                self.assertFalse(result["cached"])
                self.assertIn("fetched_at", result)

                # 30 秒內連點重複問走快取，不重打 Moodle
                again = asyncio.run(runtime.execute_read("moodle_assignments", {}))
                self.assertTrue(again["cached"])
                self.assertEqual(mock_courses.await_count, 1)
                self.assertEqual(len(checked_course_ids), 1)
        clear_moodle_tool_cache()


class ChatAgentSpeedTests(unittest.TestCase):
    def test_duplicate_read_calls_deduped_and_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Fernet.generate_key().decode("ascii")
            m_store = MoodleStore(
                bindings_path=Path(tmp) / "m.json",
                reminders_path=Path(tmp) / "r.json",
                encryption_key=key,
            )
            t_store = TimetableStore(storage_path=Path(tmp) / "t.json", supabase=None, auto_supabase=False)
            runtime = ChatToolRuntime(MagicMock(), "u1", timetable_store=t_store, moodle_store=m_store)

            # 模型同一輪重複呼叫相同工具兩次
            dup_content = types.Content(
                role="model",
                parts=[
                    types.Part(function_call=types.FunctionCall(name="moodle_assignments", args={})),
                    types.Part(function_call=types.FunctionCall(name="moodle_assignments", args={})),
                ],
            )
            candidate = MagicMock()
            candidate.content = dup_content
            dup_resp = MagicMock()
            dup_resp.candidates = [candidate]
            dup_resp.text = ""
            dup_resp.function_calls = []
            responses = [dup_resp, _response_with_text("HW2 還沒交。")]

            async def fake_generate(contents, *, system_instruction=None, tools=None, **kwargs):
                return responses.pop(0)

            progress = []

            async def on_progress(text):
                progress.append(text)

            execute = AsyncMock(return_value={"assignments": [], "count": 0})
            with patch.object(runtime, "execute_read", new=execute):
                result = asyncio.run(
                    run_chat_turn(
                        "作業有沒有交", [], runtime,
                        generate_fn=fake_generate, on_progress=on_progress,
                    )
                )
            self.assertEqual(execute.await_count, 1)  # 去重，只查一次
            self.assertIn("還沒交", result.text)
            self.assertTrue(any("查詢中" in p for p in progress))

    def test_history_compacted_and_capped(self):
        from chat_agent import _compact_tool_result, _history_contents

        big = {"assignments": [{"name": f"作業{i}", "note": "x" * 500} for i in range(20)]}
        compacted = _compact_tool_result(big)
        self.assertLessEqual(len(compacted["assignments"]), 6)
        self.assertLess(len(str(compacted)), len(str(big)) // 3)

        turns = [
            {"user_message": f"問{i}", "assistant_message": f"答{i}", "tools": []}
            for i in range(20)
        ]
        contents = _history_contents(turns)
        # 只帶最近 4 輪 = 8 則 content（記憶仍存 20 輪）
        self.assertEqual(len(contents), 8)


class ChatSpeedPackTests(unittest.TestCase):
    """速度優化包：快模型順序、thinking 0、意圖預判、歷史 4 輪、快取 TTL。"""

    def test_chat_model_list_flash_lite_first_hydrogen_last(self):
        from gemini_client import build_chat_model_list

        # 主機 GEMINI_MODEL=hydrogen 時聊天仍快模型優先、hydrogen 最後
        models = build_chat_model_list("gemini-4-hydrogen")
        self.assertEqual(models[0], "gemini-3.1-flash-lite")
        self.assertEqual(models[-1], "gemini-4-hydrogen")
        self.assertLess(models.index("gemini-3.5-flash-lite"), models.index("gemini-4-hydrogen"))
        # models/ 前綴與自訂模型：自訂排快模型後、hydrogen 前
        models = build_chat_model_list("models/custom-fast")
        self.assertEqual(models[-2:], ["custom-fast", "gemini-4-hydrogen"])
        # 未設定也一樣
        self.assertEqual(build_chat_model_list("")[0], "gemini-3.1-flash-lite")

    def test_predict_forced_tools(self):
        from chat_agent import predict_forced_tools

        self.assertEqual(predict_forced_tools("我作業交了沒"), ["moodle_assignments"])
        self.assertEqual(predict_forced_tools("這週有什麼作業要交"), ["moodle_assignments"])
        self.assertEqual(predict_forced_tools("這學期成績怎樣"), ["moodle_grades"])
        self.assertEqual(predict_forced_tools("有什麼新通知"), ["moodle_notifications"])
        self.assertEqual(predict_forced_tools("明天台北天氣"), ["get_weather"])
        # 看課表預期圖片：一律 timetable_image 附圖
        self.assertEqual(predict_forced_tools("我的課表"), ["timetable_image"])
        self.assertEqual(predict_forced_tools("看課表"), ["timetable_image"])
        self.assertEqual(predict_forced_tools("給我看我的課表"), ["timetable_image"])
        self.assertEqual(predict_forced_tools("給我課表圖"), ["timetable_image"])
        self.assertEqual(predict_forced_tools("班級課表"), ["class_timetable"])
        # 明確問文字資訊才用文字版
        self.assertEqual(predict_forced_tools("週三有什麼課"), ["my_timetable"])
        self.assertEqual(predict_forced_tools("今天有什麼課"), ["my_timetable"])
        self.assertEqual(predict_forced_tools("我的課表有衝堂嗎"), ["my_timetable"])
        self.assertEqual(predict_forced_tools("課表幾學分"), ["my_timetable"])
        # 找課不是看自己課表，不強制
        self.assertEqual(predict_forced_tools("週三下午的通識"), [])
        # 多意圖可平行強制
        self.assertEqual(
            predict_forced_tools("作業交了沒，成績也看一下"),
            ["moodle_assignments", "moodle_grades"],
        )
        # 寫入／設定／分析類不強制，交模型判斷
        self.assertEqual(predict_forced_tools("作業提前一天提醒我就好"), [])
        self.assertEqual(predict_forced_tools("幫我繳交作業"), [])
        self.assertEqual(predict_forced_tools("分析這份作業怎麼做"), [])
        self.assertEqual(predict_forced_tools("把這門課加到課表"), [])
        # 匯入是寫入意圖，無附件不強制看課表圖
        self.assertEqual(predict_forced_tools("匯入課表"), [])
        # MCP 設定教學附影片；領 KEY／查狀態／開 Tunnel 不強制
        self.assertEqual(predict_forced_tools("MCP 怎麼設定"), ["mcp_setup_tutorial"])
        self.assertEqual(predict_forced_tools("Gemini 設定 MCP"), ["mcp_setup_tutorial"])
        self.assertEqual(predict_forced_tools("給我 MCP 教學影片"), ["mcp_setup_tutorial"])
        self.assertEqual(predict_forced_tools("領 MCP KEY"), [])
        self.assertEqual(predict_forced_tools("查 MCP 狀態"), [])
        self.assertEqual(predict_forced_tools("開啟 MCP Tunnel"), [])
        self.assertEqual(predict_forced_tools("你好"), [])
        self.assertEqual(predict_forced_tools("那第二門呢"), [])

    def test_mcp_setup_tutorial_attaches_video_and_fallback(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = ChatToolRuntimeTests()._runtime(tmp)
            runtime._tunnel_manager = SimpleNamespace(
                display_url="https://captive-imperfect-unmarked.ngrok-free.dev",
                running=True,
            )
            video = Path(tmp) / "tutorial.mp4"
            video.write_bytes(b"fake-mp4")
            runtime._mcp_tutorial_path = video
            result = asyncio.run(runtime.execute_read("mcp_setup_tutorial", {}))
            self.assertEqual(result["status"], "video_attached")
            self.assertTrue(result["video_attached"])
            self.assertEqual(
                result["mcp_url"],
                "https://captive-imperfect-unmarked.ngrok-free.dev/mcp",
            )
            self.assertIn("Customize", result["steps"])
            self.assertEqual(runtime.output_files, [("gemini-mcp-tutorial.mp4", b"fake-mp4")])
            # 重複呼叫不重複附檔
            asyncio.run(runtime.execute_read("mcp_setup_tutorial", {}))
            self.assertEqual(len(runtime.output_files), 1)

            runtime.output_files.clear()
            runtime._mcp_tutorial_path = Path(tmp) / "missing.mp4"
            fallback = asyncio.run(runtime.execute_read("mcp_setup_tutorial", {}))
            self.assertEqual(fallback["status"], "video_unavailable")
            self.assertFalse(fallback["video_attached"])
            self.assertEqual(runtime.output_files, [])
            self.assertIn("gemini.google.com", fallback["steps"])

    def test_predict_attachment_tools_intent_split(self):
        from chat_agent import predict_attachment_tools

        # 附圖＋明說匯入 → 匯入工具（不扯背景）
        self.assertEqual(
            predict_attachment_tools("匯入課表"), ["import_timetable_screenshot"]
        )
        self.assertEqual(
            predict_attachment_tools("幫我把這張課表匯入"),
            ["import_timetable_screenshot"],
        )
        # 附圖＋明說設背景 → 背景工具
        self.assertEqual(
            predict_attachment_tools("設為課表背景"), ["set_timetable_background"]
        )
        self.assertEqual(
            predict_attachment_tools("換背景圖"), ["set_timetable_background"]
        )
        # 只傳圖沒明說 → 不強制，交模型先問選項
        self.assertEqual(predict_attachment_tools(""), [])
        self.assertEqual(predict_attachment_tools("這張圖好看嗎"), [])
        # 兩者都提以先出現的意圖為準
        self.assertEqual(
            predict_attachment_tools("匯入課表，不要設背景"),
            ["import_timetable_screenshot"],
        )

    def test_run_chat_turn_attachment_import_forced_first_round(self):
        # 附截圖＋「匯入課表」第一輪強制匯入工具，不讓模型扯背景或要課號
        with tempfile.TemporaryDirectory() as tmp:
            key = Fernet.generate_key().decode("ascii")
            m_store = MoodleStore(
                bindings_path=Path(tmp) / "m.json",
                reminders_path=Path(tmp) / "r.json",
                encryption_key=key,
            )
            t_store = TimetableStore(
                storage_path=Path(tmp) / "t.json", supabase=None, auto_supabase=False
            )
            runtime = ChatToolRuntime(
                MagicMock(), "u1", timetable_store=t_store, moodle_store=m_store,
                attachments=[("tat.png", b"fake", "image/png")],
            )
            responses = [
                _response_with_call("import_timetable_screenshot", {}),
                _response_with_text("辨識到 2 門，按下方確認才會匯入。"),
            ]
            seen = []

            async def fake_generate(contents, *, system_instruction=None, tools=None, **kwargs):
                seen.append(kwargs)
                return responses.pop(0)

            action = PendingAction(tool="import_timetable_screenshot", summary="匯入課表截圖：2 門課")
            with patch.object(
                runtime, "prepare_write",
                new=AsyncMock(return_value=(action, action.to_result())),
            ):
                result = asyncio.run(
                    run_chat_turn(
                        "匯入課表", [], runtime,
                        attachments=[(b"fake", "image/png")],
                        generate_fn=fake_generate,
                    )
                )
            self.assertEqual(len(result.pending_actions), 1)
            first_config = seen[0].get("tool_config")
            self.assertIsNotNone(first_config)
            self.assertEqual(
                list(first_config.function_calling_config.allowed_function_names),
                ["import_timetable_screenshot"],
            )
            # 第二輪不強制
            self.assertIsNone(seen[1].get("tool_config"))

    def test_run_chat_turn_fast_models_thinking_off_and_forced_first_round(self):
        from chat_agent import CHAT_THINKING_BUDGET, HISTORY_TURNS_TO_MODEL, MAX_TOOL_ROUNDS

        self.assertEqual(CHAT_THINKING_BUDGET, 0)
        self.assertEqual(HISTORY_TURNS_TO_MODEL, 4)
        self.assertEqual(MAX_TOOL_ROUNDS, 3)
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
                _response_with_text("1 份未繳。"),
            ]
            seen = []

            async def fake_generate(contents, *, system_instruction=None, tools=None, **kwargs):
                seen.append(kwargs)
                return responses.pop(0)

            with patch.object(
                runtime, "execute_read",
                new=AsyncMock(return_value={"summary": {"unsubmitted": 1}}),
            ):
                with self.assertLogs("chat_agent", level="INFO") as logs:
                    result = asyncio.run(
                        run_chat_turn("作業交了沒", [], runtime, generate_fn=fake_generate)
                    )
            self.assertIn("未繳", result.text)
            # 每輪都用快模型清單＋thinking 0
            for kwargs in seen:
                self.assertEqual(kwargs["thinking_budget"], 0)
                self.assertEqual(kwargs["models"][0], "gemini-3.1-flash-lite")
                self.assertEqual(kwargs["models"][-1], "gemini-4-hydrogen")
            # 第一輪強制 moodle_assignments，第二輪不強制
            first_config = seen[0]["tool_config"]
            self.assertIsNotNone(first_config)
            fcc = first_config.function_calling_config
            self.assertEqual(fcc.mode, types.FunctionCallingConfigMode.ANY)
            self.assertEqual(list(fcc.allowed_function_names), ["moodle_assignments"])
            self.assertIsNone(seen[1]["tool_config"])
            # 計時 log 有總耗時與各段
            self.assertTrue(any("chat timing total=" in line for line in logs.output))

    def test_moodle_cache_ttl_fresh_data(self):
        from chat_tools import (
            MOODLE_CACHE_TTL_SECONDS,
            MOODLE_COURSES_CACHE_TTL_SECONDS,
        )

        # 作業／通知／成績以最新為準，只留 30 秒防連點；修課清單 10 分鐘
        self.assertEqual(MOODLE_CACHE_TTL_SECONDS, 30.0)
        self.assertEqual(MOODLE_COURSES_CACHE_TTL_SECONDS, 600.0)


class GeminiChatModelFallbackTests(unittest.TestCase):
    def test_explicit_models_fallback_without_touching_shared_index(self):
        from gemini_client import GeminiManager

        manager = GeminiManager.__new__(GeminiManager)
        manager.models = ["gemini-4-hydrogen", "gemini-3.1-flash-lite"]
        manager.current_model_idx = 0
        manager.last_successful_model = None
        tried = []
        configs = []

        class FakeModels:
            def generate_content(self, *, model, contents, config=None):
                tried.append(model)
                configs.append(config)
                if model == "gemini-3.1-flash-lite":
                    raise RuntimeError("503 UNAVAILABLE")
                resp = MagicMock()
                resp.text = "ok"
                return resp

        manager.client = MagicMock()
        manager.client.models = FakeModels()
        resp = asyncio.run(
            manager.generate_content_with_fallback(
                "hi",
                system_instruction="s",
                thinking_budget=0,
                models=["gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-4-hydrogen"],
            )
        )
        self.assertEqual(resp.text, "ok")
        # 快模型先試、失敗才往下；不動其他功能共用的 current_model_idx
        self.assertEqual(tried, ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"])
        self.assertEqual(manager.current_model_idx, 0)
        self.assertEqual(manager.last_successful_model, "gemini-3.5-flash-lite")
        # thinking_budget=0 有進 config
        self.assertEqual(configs[0].thinking_config.thinking_budget, 0)
