"""手機綁定網頁的一次性代碼：綁 Discord user ID、10 分鐘有效、單次使用、只存雜湊。

機器人（Discord）產生代碼、MCP server 的 /bind 網頁兌換代碼，兩者是同機
不同 process，共用本機 .cache/bind_codes.json（每次操作都重讀檔案）。
代碼明文只出現在給使用者的 ephemeral 連結裡，檔案與日誌只留 SHA-256 雜湊。
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from config import ROOT_DIR

logger = logging.getLogger(__name__)

DEFAULT_BIND_CODES_PATH = ROOT_DIR / ".cache" / "bind_codes.json"
BIND_CODE_TTL_SECONDS = 10 * 60


def hash_bind_code(code: str) -> str:
    return hashlib.sha256((code or "").encode("utf-8")).hexdigest()


class BindCodeStore:
    def __init__(self, *, path: Path | None = DEFAULT_BIND_CODES_PATH) -> None:
        self.path = Path(path) if path is not None else None
        self._lock = threading.RLock()

    # ---- 檔案存取（跨 process 共用，每次重讀） ----
    def _load(self) -> dict[str, dict[str, Any]]:
        if self.path is None or not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    @staticmethod
    def _purge_expired(data: dict[str, dict[str, Any]], now: float) -> dict[str, dict[str, Any]]:
        return {
            h: rec
            for h, rec in data.items()
            if isinstance(rec, dict) and float(rec.get("expires_at") or 0) > now
        }

    # ---- 操作 ----
    def issue(self, user_id: int | str, *, now: float | None = None) -> str:
        """產生一次性代碼（同一使用者舊代碼立即失效），回傳明文。"""
        ts = time.time() if now is None else now
        uid = str(user_id)
        code = secrets.token_urlsafe(24)
        with self._lock:
            data = self._purge_expired(self._load(), ts)
            data = {h: r for h, r in data.items() if str(r.get("user_id")) != uid}
            data[hash_bind_code(code)] = {
                "user_id": uid,
                "created_at": ts,
                "expires_at": ts + BIND_CODE_TTL_SECONDS,
            }
            self._save(data)
        return code

    def peek(self, code: str, *, now: float | None = None) -> str | None:
        """查代碼對應的 Discord user ID（不消耗）；無效或過期回 None。"""
        if not code:
            return None
        ts = time.time() if now is None else now
        with self._lock:
            rec = self._load().get(hash_bind_code(code))
        if not rec or float(rec.get("expires_at") or 0) <= ts:
            return None
        return str(rec.get("user_id") or "") or None

    def consume(self, code: str, *, now: float | None = None) -> str | None:
        """兌換代碼：有效則刪除並回傳 user ID（單次使用）；無效或過期回 None。"""
        if not code:
            return None
        ts = time.time() if now is None else now
        with self._lock:
            data = self._load()
            rec = data.pop(hash_bind_code(code), None)
            data = self._purge_expired(data, ts)
            self._save(data)
        if not rec or float(rec.get("expires_at") or 0) <= ts:
            return None
        return str(rec.get("user_id") or "") or None


default_bind_code_store = BindCodeStore()
