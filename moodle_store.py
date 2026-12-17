"""Moodle 加密憑證儲存、事件快取與持久化死線提醒去重。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Literal

from config import MOODLE_BASE_URL, ROOT_DIR
from moodle_client import MoodleEvent, fetch_ics_events, fetch_token_events
from moodle_security import decrypt_secret, encrypt_secret

logger = logging.getLogger(__name__)

DEFAULT_BINDINGS_PATH = ROOT_DIR / ".cache" / "moodle_bindings.json"
DEFAULT_REMINDERS_PATH = ROOT_DIR / ".cache" / "moodle_reminders_sent.json"
DEFAULT_CACHE_TTL_SECONDS = 30 * 60  # 30 分鐘快取，避免頻繁打 Moodle
MOODLE_BINDINGS_TABLE = "moodle_bindings"


@dataclass(frozen=True)
class MoodleBinding:
    """使用者已解密前的綁定中繼資料（不含明文憑證）。"""

    user_id: str
    mode: Literal["ics", "token"]
    encrypted_secret: str
    base_url: str = MOODLE_BASE_URL
    moodle_userid: int | None = None
    moodle_fullname: str = ""
    reminders_enabled: bool = True
    updated_at: str = ""

    def to_record(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "mode": self.mode,
            "encrypted_secret": self.encrypted_secret,
            "base_url": self.base_url,
            "moodle_userid": self.moodle_userid,
            "moodle_fullname": self.moodle_fullname,
            "reminders_enabled": bool(self.reminders_enabled),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_record(cls, raw: dict[str, Any]) -> MoodleBinding | None:
        if not isinstance(raw, dict):
            return None
        uid = str(raw.get("user_id") or "").strip()
        mode = str(raw.get("mode") or "").strip().lower()
        enc = str(raw.get("encrypted_secret") or "").strip()
        if not uid or mode not in {"ics", "token"} or not enc:
            return None
        m_uid_raw = raw.get("moodle_userid")
        try:
            m_uid = int(m_uid_raw) if m_uid_raw is not None and str(m_uid_raw).strip() != "" else None
        except (TypeError, ValueError):
            m_uid = None
        return cls(
            user_id=uid,
            mode=mode,  # type: ignore[arg-type]
            encrypted_secret=enc,
            base_url=str(raw.get("base_url") or MOODLE_BASE_URL).strip().rstrip("/"),
            moodle_userid=m_uid,
            moodle_fullname=str(raw.get("moodle_fullname") or "").strip(),
            reminders_enabled=bool(raw.get("reminders_enabled", True)),
            updated_at=str(raw.get("updated_at") or "").strip(),
        )


class MoodleStore:
    """管理 Moodle 加密綁定資料、事件 TTL 快取與持久化提醒去重集合。"""

    def __init__(
        self,
        *,
        bindings_path: Path | None = DEFAULT_BINDINGS_PATH,
        reminders_path: Path | None = DEFAULT_REMINDERS_PATH,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        encryption_key: str | None = None,
        supabase=None,
    ) -> None:
        self.bindings_path = Path(bindings_path) if bindings_path is not None else None
        self.reminders_path = Path(reminders_path) if reminders_path is not None else None
        self.cache_ttl_seconds = float(cache_ttl_seconds)
        self._encryption_key = encryption_key
        self._supabase = supabase
        self._lock = threading.RLock()
        self._bindings: dict[str, MoodleBinding] = {}
        self._sent_reminders: dict[str, list[str]] = {}  # user_id -> ["event_id|threshold", ...]
        self._event_cache: dict[str, tuple[float, list[MoodleEvent]]] = {}
        self.reload()

    def set_supabase(self, supabase) -> None:
        with self._lock:
            self._supabase = supabase

    def reload(self) -> None:
        with self._lock:
            self._bindings = self._load_bindings_file()
            self._sent_reminders = self._load_reminders_file()

    def _load_bindings_file(self) -> dict[str, MoodleBinding]:
        if self.bindings_path is None or not self.bindings_path.exists():
            return {}
        try:
            raw = json.loads(self.bindings_path.read_text(encoding="utf-8"))
        except Exception:
            logger.exception("讀取 Moodle 綁定檔失敗")
            return {}
        items = raw.get("bindings", {}) if isinstance(raw, dict) else {}
        loaded: dict[str, MoodleBinding] = {}
        if isinstance(items, dict):
            for uid, rec in items.items():
                b = MoodleBinding.from_record(rec)
                if b is not None:
                    loaded[str(uid)] = b
        return loaded

    def _save_bindings_file(self) -> None:
        if self.bindings_path is None:
            return
        self.bindings_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.bindings_path.with_suffix(self.bindings_path.suffix + ".tmp")
        payload = {
            "bindings": {uid: b.to_record() for uid, b in self._bindings.items()},
        }
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.bindings_path)

    def _load_reminders_file(self) -> dict[str, list[str]]:
        if self.reminders_path is None or not self.reminders_path.exists():
            return {}
        try:
            raw = json.loads(self.reminders_path.read_text(encoding="utf-8"))
        except Exception:
            logger.exception("讀取 Moodle 提醒去重檔失敗")
            return {}
        sent = raw.get("sent", {}) if isinstance(raw, dict) else {}
        loaded: dict[str, list[str]] = {}
        if isinstance(sent, dict):
            for uid, keys in sent.items():
                if isinstance(keys, list):
                    loaded[str(uid)] = [str(k) for k in keys if str(k)]
        return loaded

    def _save_reminders_file(self) -> None:
        if self.reminders_path is None:
            return
        self.reminders_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.reminders_path.with_suffix(self.reminders_path.suffix + ".tmp")
        payload = {"sent": self._sent_reminders}
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.reminders_path)

    def save_binding(
        self,
        user_id: int | str,
        *,
        mode: Literal["ics", "token"],
        secret: str,
        base_url: str = MOODLE_BASE_URL,
        moodle_userid: int | None = None,
        moodle_fullname: str = "",
        reminders_enabled: bool = True,
    ) -> MoodleBinding:
        """加密憑證並儲存綁定設定（絕不存明文）。"""
        uid = str(user_id).strip()
        if not uid:
            raise ValueError("user_id 不可為空。")
        if mode not in {"ics", "token"}:
            raise ValueError("mode 必須為 'ics' 或 'token'。")

        encrypted = encrypt_secret(secret, key=self._encryption_key)
        now_iso = datetime.now(timezone.utc).isoformat()
        binding = MoodleBinding(
            user_id=uid,
            mode=mode,
            encrypted_secret=encrypted,
            base_url=str(base_url or MOODLE_BASE_URL).strip().rstrip("/"),
            moodle_userid=moodle_userid,
            moodle_fullname=str(moodle_fullname or "").strip(),
            reminders_enabled=bool(reminders_enabled),
            updated_at=now_iso,
        )
        with self._lock:
            self._bindings[uid] = binding
            self._event_cache.pop(uid, None)
            self._save_bindings_file()
            if self._supabase is not None:
                try:
                    self._supabase.table(MOODLE_BINDINGS_TABLE).upsert(
                        binding.to_record(),
                        on_conflict="user_id",
                    ).execute()
                except Exception:
                    logger.debug("Supabase moodle_bindings 寫入略過（已保存至本地加密檔）")
        return binding

    def get_binding(self, user_id: int | str) -> MoodleBinding | None:
        uid = str(user_id).strip()
        with self._lock:
            binding = self._bindings.get(uid)
            if binding is not None:
                return binding
            if self._supabase is not None:
                try:
                    resp = (
                        self._supabase.table(MOODLE_BINDINGS_TABLE)
                        .select("*")
                        .eq("user_id", uid)
                        .limit(1)
                        .execute()
                    )
                    rows = resp.data or []
                    if rows:
                        parsed = MoodleBinding.from_record(rows[0])
                        if parsed is not None:
                            self._bindings[uid] = parsed
                            return parsed
                except Exception:
                    logger.debug("Supabase moodle_bindings 查詢略過")
            return None

    def get_decrypted_secret(self, user_id: int | str) -> str:
        binding = self.get_binding(user_id)
        if binding is None:
            raise ValueError("尚未綁定 Moodle。")
        return decrypt_secret(binding.encrypted_secret, key=self._encryption_key)

    def set_reminders_enabled(self, user_id: int | str, enabled: bool) -> MoodleBinding | None:
        uid = str(user_id).strip()
        with self._lock:
            current = self._bindings.get(uid)
            if current is None:
                return None
            updated = MoodleBinding(
                user_id=current.user_id,
                mode=current.mode,
                encrypted_secret=current.encrypted_secret,
                base_url=current.base_url,
                moodle_userid=current.moodle_userid,
                moodle_fullname=current.moodle_fullname,
                reminders_enabled=bool(enabled),
                updated_at=datetime.now(timezone.utc).isoformat(),
            )
            self._bindings[uid] = updated
            self._save_bindings_file()
            if self._supabase is not None:
                try:
                    self._supabase.table(MOODLE_BINDINGS_TABLE).upsert(
                        updated.to_record(),
                        on_conflict="user_id",
                    ).execute()
                except Exception:
                    logger.debug("Supabase moodle_bindings 更新略過")
            return updated

    def list_bindings(self) -> list[MoodleBinding]:
        with self._lock:
            return list(self._bindings.values())

    def unbind_user(self, user_id: int | str) -> bool:
        """解除綁定：刪除加密憑證、清除快取、並一併清除該使用者的提醒去重紀錄。"""
        uid = str(user_id).strip()
        with self._lock:
            existed = uid in self._bindings or uid in self._sent_reminders
            self._bindings.pop(uid, None)
            self._sent_reminders.pop(uid, None)
            self._event_cache.pop(uid, None)
            self._save_bindings_file()
            self._save_reminders_file()
            if self._supabase is not None:
                try:
                    self._supabase.table(MOODLE_BINDINGS_TABLE).delete().eq("user_id", uid).execute()
                except Exception:
                    logger.debug("Supabase moodle_bindings 刪除略過")
            return existed

    # ------------------------------------------------------------------
    # 提醒去重紀錄（持久化至磁碟，重啟不重發）
    # ------------------------------------------------------------------
    @staticmethod
    def _reminder_key(event_id: str, threshold: str) -> str:
        return f"{event_id}|{threshold}"

    def is_reminder_sent(self, user_id: int | str, event_id: str, threshold: str) -> bool:
        uid = str(user_id).strip()
        key = self._reminder_key(event_id, threshold)
        with self._lock:
            return key in self._sent_reminders.get(uid, [])

    def mark_reminder_sent(self, user_id: int | str, event_id: str, threshold: str) -> None:
        uid = str(user_id).strip()
        key = self._reminder_key(event_id, threshold)
        with self._lock:
            bucket = self._sent_reminders.setdefault(uid, [])
            if key not in bucket:
                bucket.append(key)
                # 只保留最新 500 筆避免檔案無限成長
                if len(bucket) > 500:
                    self._sent_reminders[uid] = bucket[-500:]
                self._save_reminders_file()

    # ------------------------------------------------------------------
    # 事件快取與抓取
    # ------------------------------------------------------------------
    def invalidate_cache(self, user_id: int | str | None = None) -> None:
        with self._lock:
            if user_id is None:
                self._event_cache.clear()
            else:
                self._event_cache.pop(str(user_id).strip(), None)

    async def get_user_events(
        self,
        user_id: int | str,
        *,
        force_refresh: bool = False,
        now: datetime | None = None,
        session=None,
    ) -> tuple[MoodleBinding | None, list[MoodleEvent]]:
        """取得使用者的 Moodle 事件（預設使用 30 分鐘 TTL 快取）。"""
        uid = str(user_id).strip()
        binding = self.get_binding(uid)
        if binding is None:
            return None, []

        if not force_refresh:
            with self._lock:
                cached = self._event_cache.get(uid)
                if cached is not None and (time.monotonic() - cached[0]) < self.cache_ttl_seconds:
                    return binding, list(cached[1])

        secret = decrypt_secret(binding.encrypted_secret, key=self._encryption_key)
        if binding.mode == "ics":
            events = await fetch_ics_events(secret, session=session)
        else:
            events = await fetch_token_events(
                secret,
                now=now,
                base_url=binding.base_url,
                session=session,
            )

        with self._lock:
            self._event_cache[uid] = (time.monotonic(), list(events))
        return binding, events


default_moodle_store = MoodleStore()


def configure_moodle_supabase(supabase) -> None:
    default_moodle_store.set_supabase(supabase)
