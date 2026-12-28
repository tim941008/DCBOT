"""手機綁定網頁一次性代碼測試：產生、過期、單次使用、只存雜湊。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bind_codes import BIND_CODE_TTL_SECONDS, BindCodeStore, hash_bind_code


class TestBindCodes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "bind_codes.json"
        self.store = BindCodeStore(path=self.path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_issue_peek_consume_single_use(self):
        code = self.store.issue(111, now=1000.0)
        self.assertEqual(self.store.peek(code, now=1001.0), "111")
        # peek 不消耗
        self.assertEqual(self.store.peek(code, now=1002.0), "111")
        self.assertEqual(self.store.consume(code, now=1003.0), "111")
        # 單次使用：第二次兌換與 peek 都失敗
        self.assertIsNone(self.store.consume(code, now=1004.0))
        self.assertIsNone(self.store.peek(code, now=1004.0))

    def test_expired_code_rejected(self):
        code = self.store.issue(222, now=1000.0)
        after = 1000.0 + BIND_CODE_TTL_SECONDS + 1
        self.assertIsNone(self.store.peek(code, now=after))
        self.assertIsNone(self.store.consume(code, now=after))

    def test_unknown_code_rejected(self):
        self.assertIsNone(self.store.peek("no-such-code", now=1000.0))
        self.assertIsNone(self.store.consume("", now=1000.0))

    def test_only_hash_stored(self):
        code = self.store.issue(333, now=1000.0)
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn(code, raw)
        self.assertIn(hash_bind_code(code), raw)

    def test_reissue_invalidates_previous_code(self):
        first = self.store.issue(444, now=1000.0)
        second = self.store.issue(444, now=1001.0)
        self.assertIsNone(self.store.peek(first, now=1002.0))
        self.assertEqual(self.store.peek(second, now=1002.0), "444")

    def test_cross_process_store_shares_file(self):
        # 機器人產生、MCP server 兌換：不同 store 實例共用同一檔案
        code = self.store.issue(555, now=1000.0)
        other = BindCodeStore(path=self.path)
        self.assertEqual(other.consume(code, now=1001.0), "555")


if __name__ == "__main__":
    unittest.main()
