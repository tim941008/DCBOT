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
