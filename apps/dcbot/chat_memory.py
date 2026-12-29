""" /聊 上下文記憶：每位使用者一份本機 JSON 紀錄（.cache/，git-ignored）。

保留最近 20 輪對話（含工具呼叫與結果摘要，供追問），閒置 24 小時自動過期。
紀錄只存對話文字與工具結果摘要，寫入前會剔除 token／金鑰類欄位。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from config import ROOT_DIR

logger = logging.getLogger(__name__)

MAX_TURNS = 20
EXPIRY_SECONDS = 24 * 60 * 60
MAX_TEXT_CHARS = 6_000
MAX_TOOL_RESULT_CHARS = 4_000

_SENSITIVE_KEYS = {
    "token", "wstoken", "privatetoken", "api_key", "apikey", "key",
    "password", "secret", "encrypted_secret", "authorization", "fileurl",
}


def sanitize_for_memory(value: Any, *, _depth: int = 0) -> Any:
    """剔除敏感欄位並截斷過長文字，確保記憶檔不含 token／金鑰。"""
    if _depth > 6:
        return "…"
    if isinstance(value, dict):
        return {
            str(k): sanitize_for_memory(v, _depth=_depth + 1)
            for k, v in value.items()
            if str(k).strip().lower() not in _SENSITIVE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_for_memory(v, _depth=_depth + 1) for v in value[:50]]
    if isinstance(value, str):
        return value[:MAX_TOOL_RESULT_CHARS]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:MAX_TOOL_RESULT_CHARS]


class ChatMemoryStore:
    """以單一 JSON 檔保存所有使用者的 /聊 對話（主機本機）。"""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        max_turns: int = MAX_TURNS,
        expiry_seconds: float = EXPIRY_SECONDS,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.path = Path(path) if path else ROOT_DIR / ".cache" / "chat_memory.json"
        self.max_turns = max(1, int(max_turns))
        self.expiry_seconds = float(expiry_seconds)
        self._now_fn = now_fn or time.time
        self._lock = threading.Lock()

    # -- 內部讀寫 -----------------------------------------------------------
    def _load_all(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _save_all(self, data: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def _is_expired(self, entry: dict[str, Any], now: float) -> bool:
        updated = entry.get("updated_at")
        try:
            return now - float(updated) > self.expiry_seconds
        except (TypeError, ValueError):
            return True

    # -- 公開介面 -----------------------------------------------------------
    def get_turns(self, user_id: int | str) -> list[dict[str, Any]]:
        """回傳使用者最近對話（舊→新）；閒置逾 24 小時視為過期並清除。"""
        uid = str(user_id).strip()
        if not uid:
            return []
        now = self._now_fn()
        with self._lock:
            data = self._load_all()
            entry = data.get(uid)
            if not isinstance(entry, dict):
                return []
            if self._is_expired(entry, now):
                data.pop(uid, None)
                try:
                    self._save_all(data)
                except OSError:
                    logger.warning("清除過期聊天記憶失敗", exc_info=True)
                return []
            turns = entry.get("turns")
            if not isinstance(turns, list):
                return []
            return [dict(t) for t in turns[-self.max_turns:] if isinstance(t, dict)]

    def append_turn(
        self,
        user_id: int | str,
        user_message: str,
        assistant_message: str,
        *,
        tool_records: list[dict[str, Any]] | None = None,
    ) -> None:
        uid = str(user_id).strip()
        if not uid:
            return
        now = self._now_fn()
        turn = {
            "user_message": str(user_message or "")[:MAX_TEXT_CHARS],
            "assistant_message": str(assistant_message or "")[:MAX_TEXT_CHARS],
            "tools": sanitize_for_memory(tool_records or []),
            "ts": now,
        }
        with self._lock:
            data = self._load_all()
            # 順手清掉其他使用者的過期紀錄，避免檔案無限長大
            for other in [k for k, v in data.items() if isinstance(v, dict) and self._is_expired(v, now)]:
                if other != uid:
                    data.pop(other, None)
            entry = data.get(uid)
            turns: list[dict[str, Any]] = []
            if isinstance(entry, dict) and not self._is_expired(entry, now):
                raw_turns = entry.get("turns")
                if isinstance(raw_turns, list):
                    turns = [t for t in raw_turns if isinstance(t, dict)]
            turns.append(turn)
            data[uid] = {"updated_at": now, "turns": turns[-self.max_turns:]}
            self._save_all(data)

    def clear(self, user_id: int | str) -> bool:
        uid = str(user_id).strip()
        if not uid:
            return False
        with self._lock:
            data = self._load_all()
            existed = data.pop(uid, None) is not None
            if existed:
                self._save_all(data)
            return existed


default_chat_memory = ChatMemoryStore()
