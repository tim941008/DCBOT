"""Moodle 憑證加密（Fernet）、日誌遮罩與 SSRF 防護模組。"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import os
import re
from typing import Iterable
from urllib.parse import urljoin, urlparse

from cryptography.fernet import Fernet, InvalidToken

from config import MOODLE_ALLOWED_HOSTS

DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = ("moodle2.ntust.edu.tw",)

_SECRET_QUERY_RE = re.compile(
    r"([?&](?:wstoken|authtoken|token|password|key)=)([^&\s]+)",
    re.IGNORECASE,
)


class MoodleError(Exception):
    """Moodle 整合基礎錯誤。"""


class MoodleKeyError(MoodleError):
    """加密金鑰未設定或加解密失敗。"""


class MoodleSSRFError(MoodleError):
    """網址未通過 SSRF 白名單檢查（僅允許 HTTPS 與指定 Moodle 主機）。"""


class MoodleAuthError(MoodleError):
    """Moodle Token 無效、過期或權限不足。"""


class MoodleParseError(MoodleError):
    """ICS 或 API 回應格式無效。"""


class MoodleNetworkError(MoodleError):
    """Moodle 網路連線逾時或伺服器無回應。"""


def generate_credential_key() -> str:
    """產生一組可直接填入 .env MOODLE_CREDENTIAL_KEY 的 Fernet 金鑰。"""
    return Fernet.generate_key().decode("ascii")


_KEY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "moodle_credential_key")
_cached_key: str | None = None


def _load_or_create_key() -> str:
    """未設定 MOODLE_CREDENTIAL_KEY 時，自動產生並保存到 data/（權限 0600）。

    金鑰檔與加密後的憑證同在主機本機；刪除金鑰檔等於所有綁定失效需重綁。
    """
    global _cached_key
    if _cached_key:
        return _cached_key
    try:
        with open(_KEY_FILE, encoding="ascii") as fh:
            existing = fh.read().strip()
        if existing:
            _cached_key = existing
            return existing
    except OSError:
        pass
    new_key = generate_credential_key()
    try:
        os.makedirs(os.path.dirname(_KEY_FILE), exist_ok=True)
        fd = os.open(_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(new_key)
    except FileExistsError:
        with open(_KEY_FILE, encoding="ascii") as fh:
            new_key = fh.read().strip()
    except OSError as exc:
        raise MoodleKeyError(
            "系統尚未設定 MOODLE_CREDENTIAL_KEY，且無法自動建立金鑰檔，無法安全儲存 Moodle 憑證。"
        ) from exc
    _cached_key = new_key
    return new_key


def _build_fernet(key: str | None = None) -> Fernet:
    if key is not None:
        raw_key = key.strip()
        if not raw_key:
            raise MoodleKeyError("加密金鑰不可為空。")
    else:
        raw_key = os.getenv("MOODLE_CREDENTIAL_KEY", "").strip() or _load_or_create_key()
    raw_bytes = raw_key.encode("utf-8")
    try:
        return Fernet(raw_bytes)
    except Exception:
        # 允許任意高熵字串透過 SHA-256 轉為合法 32-byte urlsafe base64 Fernet key
        derived = base64.urlsafe_b64encode(hashlib.sha256(raw_bytes).digest())
        return Fernet(derived)


def encrypt_secret(plaintext: str, *, key: str | None = None) -> str:
    """使用 Fernet 加密敏感憑證（wstoken 或 ICS URL），回傳可安全儲存的密文字串。"""
    value = str(plaintext or "").strip()
    if not value:
        raise ValueError("憑證內容不可為空。")
    fernet = _build_fernet(key=key)
    return fernet.encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: str, *, key: str | None = None) -> str:
    """使用 Fernet 解密敏感憑證。"""
    token = str(ciphertext or "").strip()
    if not token:
        raise MoodleKeyError("找不到已加密的 Moodle 憑證。")
    fernet = _build_fernet(key=key)
    try:
        return fernet.decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError) as exc:
        raise MoodleKeyError("無法解密 Moodle 憑證（金鑰可能已變更或資料損毀），請重新綁定。") from exc


def redact_secret(text: str, secrets: Iterable[str] = ()) -> str:
    """遮罩日誌或錯誤訊息中的 token / authtoken / 原始密文，避免憑證外洩。"""
    masked = _SECRET_QUERY_RE.sub(r"\1[REDACTED]", str(text or ""))
    for sec in secrets or ():
        s = str(sec or "").strip()
        if s and len(s) >= 4:
            masked = masked.replace(s, "[REDACTED]")
    return masked


def get_allowed_hosts(allowed_hosts: Iterable[str] | None = None) -> tuple[str, ...]:
    if allowed_hosts is not None:
        hosts = tuple(str(h).strip().lower().rstrip(".") for h in allowed_hosts if str(h).strip())
        return hosts or DEFAULT_ALLOWED_HOSTS
    env_raw = os.getenv("MOODLE_ALLOWED_HOSTS", "").strip()
    if env_raw:
        hosts = tuple(h.strip().lower().rstrip(".") for h in env_raw.split(",") if h.strip())
        if hosts:
            return hosts
    return MOODLE_ALLOWED_HOSTS or DEFAULT_ALLOWED_HOSTS


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def validate_moodle_url(
    url: str,
    *,
    allowed_hosts: Iterable[str] | None = None,
) -> str:
    """嚴格驗證 Moodle URL（防止 SSRF）：
    - 僅允許 https
    - 禁止帳密片段（user:pass@host）
    - 禁止非預設埠號（僅允許未指定或 443）
    - 禁止 IP 位址與 localhost
    - 主機名稱必須在白名單內（預設僅 moodle2.ntust.edu.tw）
    """
    raw = str(url or "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise MoodleSSRFError("網址格式無效。")

    parsed = urlparse(raw)
    if parsed.scheme.lower() != "https":
        raise MoodleSSRFError("基於安全限制，只允許使用 https:// 開頭的 Moodle 網址。")
    if parsed.username or parsed.password:
        raise MoodleSSRFError("網址不可包含帳號或密碼資訊。")

    try:
        port = parsed.port
    except ValueError as exc:
        raise MoodleSSRFError("網址埠號無效。") from exc
    if port is not None and port != 443:
        raise MoodleSSRFError("基於安全限制，不允許指定非標準埠號。")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host in {"localhost", "localhost.localdomain"} or _is_ip_literal(host):
        raise MoodleSSRFError("基於安全限制，不允許連線至本機或 IP 位址。")

    whitelist = get_allowed_hosts(allowed_hosts)
    if host not in whitelist:
        allowed_display = "、".join(whitelist)
        raise MoodleSSRFError(f"網址主機不在允許清單內，目前僅支援：{allowed_display}。")

    return raw


def validate_redirect_target(
    current_url: str,
    location: str,
    *,
    allowed_hosts: Iterable[str] | None = None,
) -> str:
    """驗證 HTTP Redirect 的 Location 目標仍屬於同一安全白名單。"""
    target = urljoin(current_url, str(location or "").strip())
    return validate_moodle_url(target, allowed_hosts=allowed_hosts)
