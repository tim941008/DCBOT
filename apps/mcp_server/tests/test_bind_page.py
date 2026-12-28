"""手機綁定網頁 /bind 測試：代碼驗證、submit 成功/失敗、未授權拒絕。"""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

from aiohttp.test_utils import AioHTTPTestCase

_MCP_DIR = Path(__file__).resolve().parent.parent
if str(_MCP_DIR) not in sys.path:
    sys.path.insert(0, str(_MCP_DIR))

from server import create_app  # noqa: E402  (先載入，tools 會設定 dcbot 模組路徑)
from bind_codes import BindCodeStore  # noqa: E402
from tools import CampusToolRuntime  # noqa: E402

TEST_LINK = "web+dcbot://token=ZmFrZTo6OnNlY3JldA=="


class TestBindPage(AioHTTPTestCase):
    async def get_application(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        tmp = Path(self._tmpdir.name)
        self.code_store = BindCodeStore(path=tmp / "bind_codes.json")
        self.bind_calls: list[tuple[str, str]] = []

        async def fake_binder(user_id: str, link: str):
            self.bind_calls.append((user_id, link))
            if "bad" in link:
                raise ValueError(f"解析失敗 {link}")
            return {"account": "B11307024@ 蔡弈廷", "course_count": 52}

        runtime = CampusToolRuntime()
        return create_app(
            api_key="test-api-key",
            runtime=runtime,
            bind_code_store=self.code_store,
            bind_binder=fake_binder,
        )

    async def test_bind_page_with_valid_code(self):
        code = self.code_store.issue(999)
        resp = await self.client.get(f"/bind?code={code}")
        self.assertEqual(resp.status, 200)
        text = await resp.text()
        self.assertIn("開啟學校 SSO 登入頁", text)
        self.assertIn("registerProtocolHandler", text)
        self.assertIn("web+dcbot", text)

    async def test_bind_page_rejects_unknown_code(self):
        resp = await self.client.get("/bind?code=nope")
        self.assertEqual(resp.status, 200)
        self.assertIn("已過期或已被使用", await resp.text())

    async def test_submit_success_consumes_code(self):
        code = self.code_store.issue(999)
        resp = await self.client.post(
            "/bind/submit", json={"code": code, "link": TEST_LINK}
        )
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["course_count"], 52)
        self.assertEqual(self.bind_calls, [("999", TEST_LINK)])
        # 單次使用：重送被拒
        resp2 = await self.client.post(
            "/bind/submit", json={"code": code, "link": TEST_LINK}
        )
        self.assertEqual(resp2.status, 400)
        self.assertFalse((await resp2.json())["ok"])

    async def test_submit_rejects_unauthorized_code(self):
        resp = await self.client.post(
            "/bind/submit", json={"code": "forged", "link": TEST_LINK}
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(self.bind_calls, [])

    async def test_submit_failure_keeps_code_and_masks_link(self):
        code = self.code_store.issue(999)
        bad_link = "web+dcbot://token=badsecret"
        resp = await self.client.post(
            "/bind/submit", json={"code": code, "link": bad_link}
        )
        self.assertEqual(resp.status, 400)
        data = await resp.json()
        self.assertFalse(data["ok"])
        self.assertNotIn("badsecret", data["message"])
        # 驗證失敗不消耗代碼，可重試成功
        resp2 = await self.client.post(
            "/bind/submit", json={"code": code, "link": TEST_LINK}
        )
        self.assertEqual(resp2.status, 200)
        self.assertTrue((await resp2.json())["ok"])


if __name__ == "__main__":
    unittest.main()
