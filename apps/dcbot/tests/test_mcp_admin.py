"""MCP 設定面板測試：KEY 格式、.env 寫入、tunnel URL 解析、權限判斷。"""
from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from mcp_admin import (
    generate_mcp_key,
    is_mcp_admin,
    mask_key,
    parse_tunnel_url,
    read_env_value,
    upsert_env_values,
)


class TestMcpAdmin(unittest.TestCase):
    def test_key_format_matches_server_generate_key(self):
        key = generate_mcp_key()
        # secrets.token_urlsafe(32)：43 字元 URL-safe
        self.assertRegex(key, r"^[A-Za-z0-9_-]{43}$")
        self.assertNotEqual(key, generate_mcp_key())

    def test_upsert_preserves_other_lines(self):
        with tempfile.TemporaryDirectory() as td:
            env = Path(td) / ".env"
            env.write_text("# comment\nDISCORD_TOKEN=abc\nMCP_API_KEY=old\nOTHER=1\n", encoding="utf-8")
            upsert_env_values(env, {"MCP_API_KEY": "newkey", "MCP_DEFAULT_USER_ID": "123"})
            text = env.read_text(encoding="utf-8")
            self.assertIn("# comment", text)
            self.assertIn("DISCORD_TOKEN=abc", text)
            self.assertIn("OTHER=1", text)
            self.assertEqual(read_env_value(env, "MCP_API_KEY"), "newkey")
            self.assertEqual(read_env_value(env, "MCP_DEFAULT_USER_ID"), "123")
            self.assertEqual(text.count("MCP_API_KEY="), 1)

    def test_upsert_creates_file(self):
        with tempfile.TemporaryDirectory() as td:
            env = Path(td) / "sub" / ".env"
            upsert_env_values(env, {"MCP_API_KEY": "k"})
            self.assertEqual(read_env_value(env, "MCP_API_KEY"), "k")

    def test_parse_tunnel_url(self):
        log = "|  https://random-words-here.trycloudflare.com  |"
        self.assertEqual(parse_tunnel_url(log), "https://random-words-here.trycloudflare.com")
        self.assertIsNone(parse_tunnel_url("no url here"))
        self.assertIsNone(parse_tunnel_url("https://example.com/mcp"))

    def test_admin_permission(self):
        self.assertTrue(is_mcp_admin(111, "111"))
        self.assertFalse(is_mcp_admin(222, "111"))
        self.assertFalse(is_mcp_admin(111, ""))
        self.assertTrue(is_mcp_admin(222, "", guild_administrator=True))
        self.assertTrue(is_mcp_admin(222, "", is_bot_owner=True))

    def test_mask_key(self):
        self.assertEqual(mask_key("abcdefgh"), "••••efgh")
        self.assertNotIn("abcd", mask_key("abcdefgh"))


if __name__ == "__main__":
    unittest.main()


class TestMcpKeyStore(unittest.TestCase):
    def _store(self, td):
        from mcp_keys import McpKeyStore
        return McpKeyStore(path=Path(td) / "mcp_keys.json")

    def test_hash_only_storage_and_resolve(self):
        from mcp_keys import hash_mcp_key
        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            key = store.issue_key(111)
            raw = (Path(td) / "mcp_keys.json").read_text(encoding="utf-8")
            self.assertNotIn(key, raw)  # 明文不落地
            self.assertIn(hash_mcp_key(key), raw)
            self.assertEqual(store.resolve_key(key)[0], "111")
            self.assertIsNone(store.resolve_key("wrong-key"))

    def test_user_isolation_and_regen_invalidates_old(self):
        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            key_a = store.issue_key(111)
            key_b = store.issue_key(222)
            self.assertEqual(store.resolve_key(key_a)[0], "111")
            self.assertEqual(store.resolve_key(key_b)[0], "222")
            fp_a = store.resolve_key(key_a)[1]
            self.assertTrue(store.validate_subject("111", fp_a))
            new_a = store.issue_key(111)  # 重新產生
            self.assertIsNone(store.resolve_key(key_a))       # 舊 key 立即失效
            self.assertFalse(store.validate_subject("111", fp_a))  # 舊 OAuth token 失效
            self.assertEqual(store.resolve_key(new_a)[0], "111")
            self.assertEqual(store.resolve_key(key_b)[0], "222")  # B 不受影響


class _FakeUser:
    def __init__(self, uid, *, fail=False):
        self.id = uid
        self.fail = fail
        self.sent = []

    async def send(self, text):
        if self.fail:
            raise RuntimeError("Cannot send messages to this user")
        self.sent.append(text)


class _FakeBot:
    def __init__(self, users):
        self.users = users  # {int uid: _FakeUser}

    def get_user(self, uid):
        return self.users.get(uid)

    async def fetch_user(self, uid):
        return self.users[uid]


class TestTunnelUrlNotifier(unittest.IsolatedAsyncioTestCase):
    OLD = "https://old-words.trycloudflare.com"
    NEW = "https://new-words.trycloudflare.com"

    def _setup(self, td, users, *, seed=None, debounce=0.0):
        from mcp_admin import TunnelUrlNotifier, TunnelUrlStateStore
        from mcp_keys import McpKeyStore

        key_store = McpKeyStore(path=Path(td) / "mcp_keys.json")
        for uid in users:
            key_store.issue_key(uid)
        state = TunnelUrlStateStore(path=Path(td) / "mcp_tunnel_state.json")
        if seed:
            state.save(url=seed, notified_url=seed)
        bot = _FakeBot(users)
        notifier = TunnelUrlNotifier(
            bot, state_store=state, key_store=key_store, debounce_seconds=debounce
        )
        return notifier, state, key_store

    async def test_url_change_notifies_all_key_holders(self):
        with tempfile.TemporaryDirectory() as td:
            users = {111: _FakeUser(111), 222: _FakeUser(222)}
            notifier, state, _ = self._setup(td, users, seed=self.OLD)
            result = await notifier.notify_now(self.NEW)
            self.assertEqual((result["sent"], result["failed"]), (2, 0))
            for user in users.values():
                self.assertEqual(len(user.sent), 1)
                self.assertIn(f"{self.NEW}/mcp", user.sent[0])
                self.assertIn("KEY 不用換", user.sent[0])
                self.assertIn("ChatGPT", user.sent[0])
            self.assertEqual(state.load()["notified_url"], self.NEW)

    async def test_same_url_not_notified_again(self):
        with tempfile.TemporaryDirectory() as td:
            users = {111: _FakeUser(111)}
            notifier, _, _ = self._setup(td, users, seed=self.NEW)
            result = await notifier.notify_now(self.NEW)
            self.assertEqual(result["skipped"], "already_notified")
            self.assertEqual(users[111].sent, [])

    async def test_first_run_records_without_notifying(self):
        with tempfile.TemporaryDirectory() as td:
            users = {111: _FakeUser(111)}
            notifier, state, _ = self._setup(td, users)  # 無舊紀錄
            result = await notifier.notify_now(self.NEW)
            self.assertEqual(result["skipped"], "first_run")
            self.assertEqual(users[111].sent, [])
            self.assertEqual(state.load(), {"url": self.NEW, "notified_url": self.NEW})
            # 之後真的換網址就會通知
            newer = "https://even-newer.trycloudflare.com"
            result2 = await notifier.notify_now(newer)
            self.assertEqual(result2["sent"], 1)
            self.assertIn(f"{newer}/mcp", users[111].sent[0])

    async def test_dm_failure_does_not_interrupt_others(self):
        with tempfile.TemporaryDirectory() as td:
            users = {111: _FakeUser(111, fail=True), 222: _FakeUser(222)}
            notifier, state, _ = self._setup(td, users, seed=self.OLD)
            result = await notifier.notify_now(self.NEW)
            self.assertEqual((result["sent"], result["failed"]), (1, 1))
            self.assertEqual(len(users[222].sent), 1)
            # 失敗者不造成重發：已標記通知
            self.assertEqual(state.load()["notified_url"], self.NEW)
            again = await notifier.notify_now(self.NEW)
            self.assertEqual(again["skipped"], "already_notified")

    async def test_debounce_only_latest_url_sent(self):
        import asyncio

        with tempfile.TemporaryDirectory() as td:
            users = {111: _FakeUser(111)}
            notifier, _, _ = self._setup(td, users, seed=self.OLD, debounce=0.05)
            notifier.schedule("https://first-new.trycloudflare.com")
            notifier.schedule(self.NEW)  # 連續重啟，只發最新
            await asyncio.sleep(0.2)
            self.assertEqual(len(users[111].sent), 1)
            self.assertIn(f"{self.NEW}/mcp", users[111].sent[0])

    async def test_list_user_ids_and_state_persistence(self):
        with tempfile.TemporaryDirectory() as td:
            users = {111: _FakeUser(111), 222: _FakeUser(222)}
            _, state, key_store = self._setup(td, users, seed=self.OLD)
            self.assertEqual(key_store.list_user_ids(), ["111", "222"])
            self.assertEqual(state.load(), {"url": self.OLD, "notified_url": self.OLD})

    async def test_running_tunnel_start_does_not_refire_callback(self):
        from mcp_admin import QuickTunnelManager

        manager = QuickTunnelManager()
        fired = []
        manager.on_url = fired.append
        manager.url = self.NEW

        class _Proc:
            returncode = None

        manager.proc = _Proc()  # type: ignore[assignment]
        self.assertEqual(await manager.start(), self.NEW)
        self.assertEqual(fired, [])
