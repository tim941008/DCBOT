"""run_host /api/moodle-bind endpoint 解析與保存流程測試（mock binder，不打真 Moodle）。"""
import importlib.util
import sys
import unittest
from pathlib import Path

RUN_HOST = Path(__file__).resolve().parent.parent / "scripts" / "run_host.py"
spec = importlib.util.spec_from_file_location("run_host", RUN_HOST)
run_host = importlib.util.module_from_spec(spec)
sys.modules["run_host"] = run_host
spec.loader.exec_module(run_host)

LINK = "dcbot://token=c2l0ZWlkOjo6YWJjZGVmMDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODk6Ojo6cHJpdmF0ZQ=="
UID = "123456789012345678"


class MoodleBindTests(unittest.TestCase):
    def test_success_saves_via_binder(self):
        seen = {}

        def fake_binder(uid, link):
            seen["uid"] = uid
            seen["link"] = link
            return {"account": "B11307024@ 蔡弈廷", "course_count": 52}

        code, payload = run_host.handle_moodle_bind(
            {"discord_user_id": UID, "link": LINK}, binder=fake_binder
        )
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["course_count"], 52)
        self.assertEqual(seen, {"uid": UID, "link": LINK})

    def test_invalid_discord_id_rejected(self):
        code, payload = run_host.handle_moodle_bind(
            {"discord_user_id": "abc", "link": LINK}, binder=lambda u, l: {}
        )
        self.assertEqual(code, 400)
        self.assertFalse(payload["ok"])

    def test_missing_link_rejected(self):
        code, payload = run_host.handle_moodle_bind(
            {"discord_user_id": UID, "link": ""}, binder=lambda u, l: {}
        )
        self.assertEqual(code, 400)
        self.assertFalse(payload["ok"])

    def test_error_message_redacts_token(self):
        def failing_binder(uid, link):
            raise ValueError(f"token 無效：{link}")

        code, payload = run_host.handle_moodle_bind(
            {"discord_user_id": UID, "link": LINK}, binder=failing_binder
        )
        self.assertEqual(code, 400)
        self.assertNotIn("c2l0ZWlk", payload["message"])
        self.assertIn("***", payload["message"])


if __name__ == "__main__":
    unittest.main()
