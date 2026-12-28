"""輕量標準 MCP OAuth 2.1 授權伺服器（PKCE + Dynamic Client Registration）。

專為 Gemini、ChatGPT、Claude 等遠端 MCP 用戶端設計：
- 實作 RFC 9728 (Protected Resource Metadata)
- 實作 RFC 8414 (Authorization Server Metadata)
- 實作 RFC 7591 (Dynamic Client Registration)
- 實作 OAuth 2.1 Authorization Code + PKCE (S256) + Refresh Token
- 授權頁面以 MCP_API_KEY 驗證擁有者身分；核發的 access_token / refresh_token
  採 HMAC-SHA256 無狀態簽章，手機重啟後已授權的連線仍持續有效。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import secrets
import time
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

from aiohttp import web

ACCESS_TOKEN_TTL_SECONDS = 30 * 24 * 3600    # 30 天
REFRESH_TOKEN_TTL_SECONDS = 180 * 24 * 3600  # 180 天
AUTH_CODE_TTL_SECONDS = 300                  # 5 分鐘
MAX_REGISTERED_CLIENTS = 200
MAX_PENDING_CODES = 200


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + padding).encode("ascii"))


def _compute_s256_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return _b64url_encode(digest)


def _public_origin(request: web.Request) -> str:
    proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "https").split(",")[0].strip()
    host = (request.headers.get("X-Forwarded-Host") or request.host or "127.0.0.1").split(",")[0].strip()
    return f"{proto}://{host}"


def _append_query_params(url: str, params: dict[str, str]) -> str:
    parts = urlsplit(url)
    extra = urlencode(params)
    query = f"{parts.query}&{extra}" if parts.query else extra
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _is_valid_redirect_uri(uri: str) -> bool:
    try:
        parsed = urlsplit(uri)
    except Exception:
        return False
    if parsed.scheme == "https" and parsed.netloc:
        return True
    if parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"}:
        return True
    return False


class OAuthProvider:
    """使用 MCP_API_KEY 作為主金鑰的無狀態簽章 OAuth 2.1 Provider。"""

    def __init__(self, api_key: str, *, key_resolver=None, subject_validator=None, default_user_id: str = "") -> None:
        # key_resolver(presented) -> (user_id, fingerprint) | None（多人個人 key）
        # subject_validator(user_id, fingerprint) -> bool（key 重新產生後舊 token 失效）
        self._key_resolver = key_resolver
        self._subject_validator = subject_validator
        self._default_user_id = (default_user_id or "").strip()
        self._api_key = api_key
        self._signing_key = hashlib.sha256(f"ntust-mcp-oauth:{api_key}".encode("utf-8")).digest()
        self._clients: dict[str, dict[str, Any]] = {}
        self._auth_codes: dict[str, dict[str, Any]] = {}

    def issue_signed_token(self, *, token_type: str, client_id: str, scope: str, ttl: int, subject: str = "", fingerprint: str = "") -> str:
        payload = {
            "typ": token_type,
            "cid": client_id,
            "sub": subject,
            "kfp": fingerprint,
            "scp": scope,
            "iat": int(time.time()),
            "exp": int(time.time()) + int(ttl),
            "jti": secrets.token_urlsafe(8),
        }
        body = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        sig = _b64url_encode(hmac.new(self._signing_key, body.encode("ascii"), hashlib.sha256).digest())
        return f"mcp_{body}.{sig}"

    def verify_signed_token(self, token: str, *, expected_type: str = "access") -> dict[str, Any] | None:
        if not token or not token.startswith("mcp_") or "." not in token:
            return None
        raw = token[4:]
        body, sig = raw.split(".", 1)
        expected_sig = _b64url_encode(hmac.new(self._signing_key, body.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(sig.encode("ascii"), expected_sig.encode("ascii")):
            return None
        try:
            payload = json.loads(_b64url_decode(body).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("typ") != expected_type:
            return None
        if int(payload.get("exp") or 0) < int(time.time()):
            return None
        return payload

    def resolve_presented_key(self, presented: str) -> tuple[str, str] | None:
        """明文 key -> (user_id, fingerprint)；管理員 .env key 對應 default_user_id。"""
        if not presented:
            return None
        if self._api_key and hmac.compare_digest(presented.encode("utf-8"), self._api_key.encode("utf-8")):
            fp = hashlib.sha256(presented.encode("utf-8")).hexdigest()[:16]
            return (self._default_user_id, fp)
        if self._key_resolver is not None:
            try:
                resolved = self._key_resolver(presented)
            except Exception:
                resolved = None
            if resolved:
                return (str(resolved[0]), str(resolved[1]))
        return None

    def verify_bearer(self, presented: str) -> str | None:
        """回傳對應 Discord user ID（管理員 key 可能為空字串=預設使用者）；無效回 None。"""
        resolved = self.resolve_presented_key(presented)
        if resolved is not None:
            return resolved[0]
        payload = self.verify_signed_token(presented, expected_type="access")
        if payload is None:
            return None
        subject = str(payload.get("sub") or "")
        fingerprint = str(payload.get("kfp") or "")
        # 個人 key 重新產生後，舊 OAuth token 立即失效
        if subject and self._subject_validator is not None and fingerprint:
            admin_fp = hashlib.sha256(self._api_key.encode("utf-8")).hexdigest()[:16] if self._api_key else ""
            if fingerprint != admin_fp and not self._subject_validator(subject, fingerprint):
                return None
        return subject

    def _prune_codes(self) -> None:
        now = time.time()
        expired = [k for k, v in self._auth_codes.items() if v["exp"] < now]
        for k in expired:
            self._auth_codes.pop(k, None)

    async def handle_protected_resource_metadata(self, request: web.Request) -> web.Response:
        origin = _public_origin(request)
        return web.json_response(
            {
                "resource": f"{origin}/mcp",
                "authorization_servers": [origin],
                "bearer_methods_supported": ["header"],
                "scopes_supported": ["mcp:read"],
            }
        )

    async def handle_authorization_server_metadata(self, request: web.Request) -> web.Response:
        origin = _public_origin(request)
        return web.json_response(
            {
                "issuer": origin,
                "authorization_endpoint": f"{origin}/oauth/authorize",
                "token_endpoint": f"{origin}/oauth/token",
                "registration_endpoint": f"{origin}/oauth/register",
                "response_types_supported": ["code"],
                "response_modes_supported": ["query"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
                "code_challenge_methods_supported": ["S256"],
                "scopes_supported": ["mcp:read"],
            }
        )

    async def handle_register(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_client_metadata"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "invalid_client_metadata"}, status=400)

        redirect_uris = body.get("redirect_uris") or []
        if not isinstance(redirect_uris, list) or not redirect_uris or not all(
            isinstance(u, str) and _is_valid_redirect_uri(u) for u in redirect_uris
        ):
            return web.json_response(
                {"error": "invalid_redirect_uri", "error_description": "redirect_uris must be valid HTTPS URLs."},
                status=400,
            )

        if len(self._clients) >= MAX_REGISTERED_CLIENTS:
            oldest = next(iter(self._clients))
            self._clients.pop(oldest, None)

        client_id = f"cli_{secrets.token_urlsafe(16)}"
        client_name = str(body.get("client_name") or "MCP Client")[:80]
        auth_method = str(body.get("token_endpoint_auth_method") or "none")
        record: dict[str, Any] = {
            "client_id": client_id,
            "client_name": client_name,
            "redirect_uris": redirect_uris,
            "token_endpoint_auth_method": auth_method,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "client_id_issued_at": int(time.time()),
        }
        if auth_method != "none":
            record["client_secret"] = secrets.token_urlsafe(24)
            record["client_secret_expires_at"] = 0

        self._clients[client_id] = record
        return web.json_response(record, status=201)

    def _render_authorize_page(self, params: dict[str, str], *, error_msg: str = "") -> web.Response:
        client = self._clients.get(params.get("client_id", ""))
        client_label = html.escape(str((client or {}).get("client_name") or params.get("client_id") or "AI 用戶端"))
        hidden_fields = "\n".join(
            f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
            for k, v in params.items()
            if k in {"client_id", "redirect_uri", "state", "code_challenge", "code_challenge_method", "scope", "response_type"}
        )
        err_html = (
            f'<div class="err">{html.escape(error_msg)}</div>' if error_msg else ""
        )
        page = f"""<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>授權連接臺科大校園 MCP</title>
<style>
body{{margin:0;background:#0f172a;color:#f8fafc;font-family:system-ui,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;padding:16px}}
.card{{background:#1e293b;border:1px solid #334155;border-radius:16px;padding:24px;max-width:420px;width:100%;box-sizing:border-box}}
h2{{margin:0 0 8px;font-size:20px}}
p{{color:#94a3b8;font-size:14px;line-height:1.5;margin:0 0 16px}}
.tag{{display:inline-block;background:#1e3a5f;color:#93c5fd;padding:3px 10px;border-radius:999px;font-size:12px;margin-bottom:14px}}
label{{display:block;font-size:13px;color:#cbd5e1;margin-bottom:6px}}
input[type=password]{{width:100%;box-sizing:border-box;padding:11px 12px;border-radius:10px;border:1px solid #475569;background:#0f172a;color:#fff;font-size:15px}}
button{{width:100%;margin-top:14px;padding:11px;border:none;border-radius:10px;background:#3b82f6;color:#fff;font-size:15px;font-weight:600;cursor:pointer}}
.err{{background:#450a0a;border:1px solid #dc2626;color:#fca5a5;padding:10px 12px;border-radius:10px;font-size:13px;margin-bottom:14px}}
</style></head><body><div class="card">
<span class="tag">🔐 NTUST Campus MCP</span>
<h2>授權 {client_label}</h2>
<p>授權後，此 AI 用戶端可存取你的 Moodle 作業（含附件讀取與作業繳交）、成績、通知、查課與個人課表。</p>
{err_html}
<form method="POST" action="/oauth/authorize">
{hidden_fields}
<label for="api_key">請輸入你的個人存取金鑰（在 Discord 用 /mcp 領取）：</label>
<input id="api_key" name="api_key" type="password" autocomplete="current-password" required autofocus>
<button type="submit">確認授權連線</button>
</form></div></body></html>"""
        return web.Response(text=page, content_type="text/html", charset="utf-8")

    async def handle_authorize_get(self, request: web.Request) -> web.Response:
        params = {k: str(v) for k, v in request.query.items()}
        redirect_uri = params.get("redirect_uri", "")
        if not _is_valid_redirect_uri(redirect_uri):
            return web.json_response({"error": "invalid_request", "error_description": "Invalid redirect_uri"}, status=400)
        if params.get("response_type", "code") != "code":
            return web.json_response({"error": "unsupported_response_type"}, status=400)
        return self._render_authorize_page(params)

    async def handle_authorize_post(self, request: web.Request) -> web.Response:
        form = await request.post()
        params = {k: str(v) for k, v in form.items()}
        redirect_uri = params.get("redirect_uri", "")
        if not _is_valid_redirect_uri(redirect_uri):
            return web.json_response({"error": "invalid_request", "error_description": "Invalid redirect_uri"}, status=400)

        presented_key = (params.get("api_key") or "").strip()
        resolved = self.resolve_presented_key(presented_key)
        if resolved is None:
            return self._render_authorize_page(params, error_msg="存取金鑰錯誤。請在 Discord 用 /mcp 領取你的個人 KEY 後重新輸入。")
        subject, fingerprint = resolved

        self._prune_codes()
        if len(self._auth_codes) >= MAX_PENDING_CODES:
            oldest = next(iter(self._auth_codes))
            self._auth_codes.pop(oldest, None)

        code = secrets.token_urlsafe(32)
        self._auth_codes[code] = {
            "client_id": params.get("client_id", ""),
            "redirect_uri": redirect_uri,
            "code_challenge": params.get("code_challenge", ""),
            "code_challenge_method": params.get("code_challenge_method", "S256"),
            "scope": params.get("scope") or "mcp:read",
            "sub": subject,
            "kfp": fingerprint,
            "exp": time.time() + AUTH_CODE_TTL_SECONDS,
        }
        qs = {"code": code}
        if params.get("state"):
            qs["state"] = params["state"]
        raise web.HTTPFound(location=_append_query_params(redirect_uri, qs))

    async def handle_token(self, request: web.Request) -> web.Response:
        if request.content_type == "application/json":
            try:
                raw = await request.json()
                data = {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
            except Exception:
                data = {}
        else:
            form = await request.post()
            data = {str(k): str(v) for k, v in form.items()}

        grant_type = data.get("grant_type", "")
        if grant_type == "authorization_code":
            code = data.get("code", "")
            self._prune_codes()
            entry = self._auth_codes.pop(code, None)
            if not entry:
                return web.json_response({"error": "invalid_grant", "error_description": "Invalid or expired code"}, status=400)
            if data.get("redirect_uri") and data["redirect_uri"] != entry["redirect_uri"]:
                return web.json_response({"error": "invalid_grant", "error_description": "redirect_uri mismatch"}, status=400)
            if entry["code_challenge"]:
                verifier = data.get("code_verifier", "")
                if not verifier or _compute_s256_challenge(verifier) != entry["code_challenge"]:
                    return web.json_response({"error": "invalid_grant", "error_description": "PKCE verification failed"}, status=400)

            client_id = entry["client_id"] or data.get("client_id", "")
            scope = entry["scope"]
            return web.json_response(
                {
                    "access_token": self.issue_signed_token(
                        token_type="access", client_id=client_id, scope=scope, ttl=ACCESS_TOKEN_TTL_SECONDS,
                        subject=str(entry.get("sub") or ""), fingerprint=str(entry.get("kfp") or ""),
                    ),
                    "token_type": "Bearer",
                    "expires_in": ACCESS_TOKEN_TTL_SECONDS,
                    "refresh_token": self.issue_signed_token(
                        token_type="refresh", client_id=client_id, scope=scope, ttl=REFRESH_TOKEN_TTL_SECONDS,
                        subject=str(entry.get("sub") or ""), fingerprint=str(entry.get("kfp") or ""),
                    ),
                    "scope": scope,
                }
            )

        if grant_type == "refresh_token":
            refresh_token = data.get("refresh_token", "")
            payload = self.verify_signed_token(refresh_token, expected_type="refresh")
            if not payload:
                return web.json_response({"error": "invalid_grant", "error_description": "Invalid refresh_token"}, status=400)
            client_id = str(payload.get("cid") or "")
            scope = str(payload.get("scp") or "mcp:read")
            return web.json_response(
                {
                    "access_token": self.issue_signed_token(
                        token_type="access", client_id=client_id, scope=scope, ttl=ACCESS_TOKEN_TTL_SECONDS,
                        subject=str(payload.get("sub") or ""), fingerprint=str(payload.get("kfp") or ""),
                    ),
                    "token_type": "Bearer",
                    "expires_in": ACCESS_TOKEN_TTL_SECONDS,
                    "refresh_token": self.issue_signed_token(
                        token_type="refresh", client_id=client_id, scope=scope, ttl=REFRESH_TOKEN_TTL_SECONDS,
                        subject=str(payload.get("sub") or ""), fingerprint=str(payload.get("kfp") or ""),
                    ),
                    "scope": scope,
                }
            )

        return web.json_response({"error": "unsupported_grant_type"}, status=400)

    def register_routes(self, app: web.Application) -> None:
        app.router.add_get("/.well-known/oauth-protected-resource", self.handle_protected_resource_metadata)
        app.router.add_get("/.well-known/oauth-protected-resource/mcp", self.handle_protected_resource_metadata)
        app.router.add_get("/.well-known/oauth-authorization-server", self.handle_authorization_server_metadata)
        app.router.add_get("/.well-known/openid-configuration", self.handle_authorization_server_metadata)
        app.router.add_post("/oauth/register", self.handle_register)
        app.router.add_get("/oauth/authorize", self.handle_authorize_get)
        app.router.add_post("/oauth/authorize", self.handle_authorize_post)
        app.router.add_post("/oauth/token", self.handle_token)
