"""多人 MCP 存取金鑰：每位 Discord 使用者一組 key，只存 SHA-256 雜湊。

Supabase 資料表（需先在 Supabase SQL Editor 建立）：
    CREATE TABLE IF NOT EXISTS mcp_keys (
        user_id text PRIMARY KEY,
        key_hash text NOT NULL,
        key_hint text NOT NULL DEFAULT '',
        updated_at timestamptz NOT NULL DEFAULT now()
    );
Supabase 不可用時退回本機 .cache/mcp_keys.json（同樣只存雜湊）。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import ROOT_DIR

logger = logging.getLogger(__name__)

MCP_KEYS_TABLE = "mcp_keys"
DEFAULT_KEYS_PATH = ROOT_DIR / ".cache" / "mcp_keys.json"


def generate_mcp_key() -> str:
    return secrets.token_urlsafe(32)


def hash_mcp_key(key: str) -> str:
    return hashlib.sha256((key or "").encode("utf-8")).hexdigest()


def key_fingerprint(key_hash: str) -> str:
    """雜湊前綴，用於 OAuth token 綁定目前 key 版本（重新產生後舊 token 失效）。"""
    return (key_hash or "")[:16]


class McpKeyStore:
    def __init__(self, *, path: Path | None = DEFAULT_KEYS_PATH, supabase=None) -> None:
        self.path = Path(path) if path is not None else None
        self._supabase = supabase
        self._lock = threading.RLock()

    def set_supabase(self, supabase) -> None:
        with self._lock:
            self._supabase = supabase

    # ---- 本機檔案 ----
    def _load_file(self) -> dict[str, dict[str, Any]]:
        if self.path is None or not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def _save_file(self, data: dict[str, dict[str, Any]]) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    # ---- 操作 ----
    def issue_key(self, user_id: int | str) -> str:
        """產生新 key（舊 key 立即失效），回傳明文（只顯示一次）。"""
        uid = str(user_id)
        key = generate_mcp_key()
        record = {
            "user_id": uid,
            "key_hash": hash_mcp_key(key),
            "key_hint": key[-4:],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            data = self._load_file()
            data[uid] = record
            self._save_file(data)
            if self._supabase is not None:
                try:
                    self._supabase.table(MCP_KEYS_TABLE).upsert(record).execute()
                except Exception as exc:
                    logger.warning("MCP key 寫入 Supabase 失敗（已存本機）：%s", type(exc).__name__)
        return key

    def get_record(self, user_id: int | str) -> dict[str, Any] | None:
        uid = str(user_id)
        if self._supabase is not None:
            try:
                resp = (
                    self._supabase.table(MCP_KEYS_TABLE)
                    .select("*").eq("user_id", uid).limit(1).execute()
                )
                rows = getattr(resp, "data", None) or []
                if rows:
                    return rows[0]
            except Exception as exc:
                logger.warning("MCP key 讀取 Supabase 失敗（改讀本機）：%s", type(exc).__name__)
        with self._lock:
            return self._load_file().get(uid)

    def has_key(self, user_id: int | str) -> bool:
        return self.get_record(user_id) is not None

    def key_hint(self, user_id: int | str) -> str:
        rec = self.get_record(user_id)
        return str((rec or {}).get("key_hint") or "")

    def resolve_key(self, presented: str) -> tuple[str, str] | None:
        """以明文 key 查 (user_id, fingerprint)；查無回 None。"""
        if not presented:
            return None
        digest = hash_mcp_key(presented)
        if self._supabase is not None:
            try:
                resp = (
                    self._supabase.table(MCP_KEYS_TABLE)
                    .select("*").eq("key_hash", digest).limit(1).execute()
                )
                rows = getattr(resp, "data", None) or []
                if rows:
                    return str(rows[0]["user_id"]), key_fingerprint(digest)
            except Exception as exc:
                logger.warning("MCP key 查詢 Supabase 失敗（改查本機）：%s", type(exc).__name__)
        with self._lock:
            for uid, rec in self._load_file().items():
                stored = str((rec or {}).get("key_hash") or "")
                if stored and hmac.compare_digest(stored, digest):
                    return uid, key_fingerprint(digest)
        return None

    def list_user_ids(self) -> list[str]:
        """所有領過 KEY 的使用者 id（Supabase 與本機合併去重，排序穩定）。"""
        ids: set[str] = set()
        if self._supabase is not None:
            try:
                resp = self._supabase.table(MCP_KEYS_TABLE).select("user_id").execute()
                for row in getattr(resp, "data", None) or []:
                    uid = str((row or {}).get("user_id") or "").strip()
                    if uid:
                        ids.add(uid)
            except Exception as exc:
                logger.warning("MCP key 名單讀取 Supabase 失敗（改讀本機）：%s", type(exc).__name__)
        with self._lock:
            ids.update(str(uid) for uid in self._load_file().keys())
        return sorted(ids, key=lambda s: (len(s), s))

    def validate_subject(self, user_id: str, fingerprint: str) -> bool:
        """OAuth token 的 key 指紋是否仍為該使用者目前的 key。"""
        rec = self.get_record(user_id)
        if not rec:
            return False
        return hmac.compare_digest(key_fingerprint(str(rec.get("key_hash") or "")), fingerprint or "")


default_mcp_key_store = McpKeyStore()


def configure_mcp_keys_supabase(supabase) -> None:
    default_mcp_key_store.set_supabase(supabase)
