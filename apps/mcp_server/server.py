#!/usr/bin/env python3
"""NTUST Campus 對話 MCP Server（Streamable HTTP + OAuth / Bearer API Key 驗證）。

可部署於與 Discord Bot 相同的手機 Termux 主機上，搭配 Tunnel 對外提供 HTTPS 端點，
讓 ChatGPT 自訂連接器、Claude、Gemini 等 LLM 以自然語言查詢與操作使用者本人的
校園資料（唯讀工具直接執行，寫入工具採兩段式確認）。
"""
from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import sys
from typing import Any
import uuid

from aiohttp import web

# 確保能同時以 `python server.py` 或 `python -m apps.mcp_server.server` 執行
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from bind_page import register_bind_routes  # noqa: E402
from oauth import OAuthProvider, _public_origin  # noqa: E402
from tools import (  # noqa: E402
    ASSISTANT_GUIDE,
    CampusToolRuntime,
    GUIDE_RESOURCE_URI,
    MoodleError,
    PROMPT_DEFINITIONS,
    RESOURCE_DEFINITIONS,
    SERVER_INSTRUCTIONS,
    TOOL_DEFINITIONS,
)

logger = logging.getLogger("ntust_mcp_server")

SERVER_NAME = "ntust-campus-mcp"
SERVER_VERSION = "1.1.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"


def _cors_headers() -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": (
            "Authorization, Content-Type, Accept, X-API-Key, "
            "Mcp-Session-Id, MCP-Protocol-Version"
        ),
        "Access-Control-Expose-Headers": "Mcp-Session-Id",
    }


def _extract_presented_key(request: web.Request, *, allow_query_key: bool = False) -> str:
    auth_header = (request.headers.get("Authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    x_api_key = (request.headers.get("X-API-Key") or "").strip()
    if x_api_key:
        return x_api_key
    if allow_query_key:
        return (request.query.get("api_key") or "").strip()
    return ""


def _is_authorized(request: web.Request, expected_key: str, *, allow_query_key: bool = False) -> bool:
    if not expected_key:
        return False
    presented = _extract_presented_key(request, allow_query_key=allow_query_key)
    if not presented:
        return False
    return hmac.compare_digest(presented.encode("utf-8"), expected_key.encode("utf-8"))


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _redact_text(text: str, api_key: str) -> str:
    out = str(text or "")
    if api_key and api_key in out:
        out = out.replace(api_key, "[REDACTED]")
    return out


async def _handle_jsonrpc_message(
    payload: dict[str, Any],
    runtime: CampusToolRuntime,
    *,
    api_key: str,
    user_id: str = "",
) -> tuple[dict[str, Any] | None, str | None]:
    """處理單筆 JSON-RPC 2.0 訊息，回傳 (response_obj_or_None, optional_new_session_id)。"""
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        return _jsonrpc_error(None, -32600, "Invalid Request: expected JSON-RPC 2.0 object"), None

    method = payload.get("method")
    req_id = payload.get("id")
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

    if not isinstance(method, str) or not method:
        return _jsonrpc_error(req_id, -32600, "Invalid Request: missing method"), None

    # Notification（無 id）不需回傳 body
    if req_id is None and method.startswith("notifications/"):
        return None, None

    if method == "initialize":
        client_ver = str(params.get("protocolVersion") or "").strip()
        negotiated = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        session_id = uuid.uuid4().hex
        return (
            _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "prompts": {"listChanged": False},
                        "resources": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": SERVER_VERSION,
                    },
                    "instructions": SERVER_INSTRUCTIONS,
                },
            ),
            session_id,
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {}), None

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": TOOL_DEFINITIONS}), None

    if method == "prompts/list":
        return _jsonrpc_result(req_id, {"prompts": PROMPT_DEFINITIONS}), None

    if method == "prompts/get":
        prompt_name = str(params.get("name") or "").strip()
        if prompt_name != "campus_assistant":
            return _jsonrpc_error(req_id, -32602, f"Unknown prompt: {prompt_name}"), None
        return (
            _jsonrpc_result(
                req_id,
                {
                    "description": "臺科大校園助理使用說明",
                    "messages": [
                        {
                            "role": "user",
                            "content": {"type": "text", "text": ASSISTANT_GUIDE},
                        }
                    ],
                },
            ),
            None,
        )

    if method == "resources/list":
        return _jsonrpc_result(req_id, {"resources": RESOURCE_DEFINITIONS}), None

    if method == "resources/read":
        uri = str(params.get("uri") or "").strip()
        if uri != GUIDE_RESOURCE_URI:
            return _jsonrpc_error(req_id, -32602, f"Unknown resource: {uri}"), None
        return (
            _jsonrpc_result(
                req_id,
                {
                    "contents": [
                        {
                            "uri": GUIDE_RESOURCE_URI,
                            "mimeType": "text/markdown",
                            "text": ASSISTANT_GUIDE,
                        }
                    ]
                },
            ),
            None,
        )

    if method == "tools/call":
        tool_name = str(params.get("name") or "").strip()
        arguments = params.get("arguments")
        if arguments is not None and not isinstance(arguments, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: arguments must be an object"), None
        if not tool_name:
            return _jsonrpc_error(req_id, -32602, "Invalid params: missing tool name"), None

        try:
            data = await runtime.call_tool(tool_name, arguments or {}, user_id=user_id)
        except KeyError as exc:
            return _jsonrpc_error(req_id, -32602, str(exc)), None
        except (MoodleError, ValueError) as exc:
            safe_msg = _redact_text(str(exc), api_key)
            return (
                _jsonrpc_result(
                    req_id,
                    {
                        "content": [{"type": "text", "text": safe_msg}],
                        "isError": True,
                    },
                ),
                None,
            )
        except Exception as exc:
            logger.exception("MCP tool %s execution failed", tool_name)
            safe_msg = _redact_text(f"工具執行失敗：{type(exc).__name__}", api_key)
            return (
                _jsonrpc_result(
                    req_id,
                    {
                        "content": [{"type": "text", "text": safe_msg}],
                        "isError": True,
                    },
                ),
                None,
            )

        text_payload = _redact_text(json.dumps(data, ensure_ascii=False, indent=2), api_key)
        return (
            _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": text_payload}],
                    "structuredContent": data,
                    "isError": False,
                },
            ),
            None,
        )

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}"), None


def _is_public_path(path: str, method: str) -> bool:
    if path == "/health" and method == "GET":
        return True
    if path.startswith("/.well-known/") and method == "GET":
        return True
    if path.startswith("/oauth/") and method in {"GET", "POST"}:
        return True
    if path == "/bind" and method == "GET":
        return True
    if path == "/bind/submit" and method == "POST":
        return True
    return False


def create_app(
    *,
    api_key: str,
    runtime: CampusToolRuntime | None = None,
    allow_query_key: bool = False,
    key_store=None,
    bind_code_store=None,
    bind_binder=None,
) -> web.Application:
    """建立 aiohttp MCP Web Application（支援標準 OAuth 2.1 + Bearer API Key）。"""
    clean_key = (api_key or "").strip()
    if not clean_key:
        raise ValueError("MCP_API_KEY 不可為空，請設定存取金鑰以確保安全。")

    tool_runtime = runtime if runtime is not None else CampusToolRuntime()
    if key_store is None:
        key_store = getattr(tool_runtime, "key_store", None)
    if key_store is None:
        try:
            from mcp_keys import default_mcp_key_store

            key_store = default_mcp_key_store
        except Exception:
            key_store = None
    tool_runtime.key_store = key_store
    oauth_provider = OAuthProvider(
        clean_key,
        key_resolver=key_store.resolve_key if key_store is not None else None,
        subject_validator=key_store.validate_subject if key_store is not None else None,
        default_user_id=os.getenv("MCP_DEFAULT_USER_ID", "").strip() or os.getenv("ADMIN_NOTIFY_USER_ID", "").strip(),
    )

    @web.middleware
    async def auth_and_cors_middleware(request: web.Request, handler):
        if request.method == "OPTIONS":
            return web.Response(status=204, headers=_cors_headers())

        if _is_public_path(request.path, request.method):
            resp = await handler(request)
            resp.headers.update(_cors_headers())
            return resp

        presented = _extract_presented_key(request, allow_query_key=allow_query_key)
        resolved_user_id = oauth_provider.verify_bearer(presented)
        if resolved_user_id is None:
            origin = _public_origin(request)
            headers = {
                **_cors_headers(),
                "WWW-Authenticate": (
                    f'Bearer realm="{SERVER_NAME}", '
                    f'resource_metadata="{origin}/.well-known/oauth-protected-resource"'
                ),
            }
            return web.json_response(
                {"error": "Unauthorized: valid OAuth Bearer token or MCP_API_KEY is required."},
                status=401,
                headers=headers,
            )

        request["mcp_user_id"] = resolved_user_id
        resp = await handler(request)
        resp.headers.update(_cors_headers())
        return resp

    app = web.Application(middlewares=[auth_and_cors_middleware])
    oauth_provider.register_routes(app)
    if bind_code_store is None:
        try:
            from bind_codes import default_bind_code_store

            bind_code_store = default_bind_code_store
        except Exception:
            bind_code_store = None
    if bind_code_store is not None:
        register_bind_routes(
            app, runtime=tool_runtime, code_store=bind_code_store, binder=bind_binder
        )

    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": "ok",
                "service": SERVER_NAME,
                "version": SERVER_VERSION,
                "write_tools_enabled": True,
                "tools": [t["name"] for t in TOOL_DEFINITIONS],
            }
        )

    async def handle_mcp_post(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response(
                _jsonrpc_error(None, -32700, "Parse error: invalid JSON"),
                status=400,
            )

        if isinstance(body, list):
            if not body:
                return web.json_response(
                    _jsonrpc_error(None, -32600, "Invalid Request: empty batch"),
                    status=400,
                )
            responses: list[dict[str, Any]] = []
            new_session_id: str | None = None
            for item in body:
                resp_obj, sid = await _handle_jsonrpc_message(item, tool_runtime, api_key=clean_key, user_id=request.get("mcp_user_id", ""))
                if sid:
                    new_session_id = sid
                if resp_obj is not None:
                    responses.append(resp_obj)
            if not responses:
                return web.Response(status=202)
            headers = {"Mcp-Session-Id": new_session_id} if new_session_id else {}
            return web.json_response(responses, headers=headers)

        resp_obj, new_session_id = await _handle_jsonrpc_message(body, tool_runtime, api_key=clean_key, user_id=request.get("mcp_user_id", ""))
        if resp_obj is None:
            return web.Response(status=202)
        headers = {"Mcp-Session-Id": new_session_id} if new_session_id else {}
        return web.json_response(resp_obj, headers=headers)

    async def handle_mcp_get(_request: web.Request) -> web.Response:
        # 無狀態 Streamable HTTP server 不主動開啟長連線 SSE，依 MCP 規格回傳 405
        return web.Response(
            status=405,
            headers={"Allow": "POST, DELETE, OPTIONS"},
            text="Method Not Allowed: use POST /mcp for JSON-RPC requests.",
        )

    async def handle_mcp_delete(_request: web.Request) -> web.Response:
        return web.Response(status=204)

    app.router.add_get("/health", handle_health)
    app.router.add_post("/mcp", handle_mcp_post)
    app.router.add_get("/mcp", handle_mcp_get)
    app.router.add_delete("/mcp", handle_mcp_delete)
    return app


def _attach_optional_supabase(runtime: CampusToolRuntime) -> None:
    """若 .env 有設定 Supabase，自動掛載到 store 與 runtime（失敗時退回本機快取）。"""
    if not (os.getenv("SUPABASE_URL") and os.getenv("SUPABASE_KEY")):
        return
    try:
        from database import create_supabase_client

        sb = create_supabase_client()
        if sb is not None:
            runtime.supabase = sb
            runtime.moodle_store.set_supabase(sb)
            runtime.timetable_store.set_supabase(sb)
            key_store = getattr(runtime, "key_store", None)
            if key_store is None:
                from mcp_keys import default_mcp_key_store

                key_store = default_mcp_key_store
                runtime.key_store = key_store
            key_store.set_supabase(sb)
            logger.info("已連線 Supabase 資料來源。")
    except Exception as exc:
        logger.warning("Supabase 連線略過，將使用本機快取資料：%s", exc)


def main() -> None:
    parser = argparse.ArgumentParser(description="NTUST Campus 對話 MCP Server")
    parser.add_argument("--host", default=os.getenv("MCP_HOST", "127.0.0.1"), help="監聽位址（預設 127.0.0.1）")
    parser.add_argument("--port", type=int, default=int(os.getenv("MCP_PORT", "8765")), help="監聽埠號（預設 8765）")
    parser.add_argument("--generate-key", action="store_true", help="產生一組安全的隨機 MCP_API_KEY 並結束")
    args = parser.parse_args()

    if args.generate_key:
        print(secrets.token_urlsafe(32))
        return

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    api_key = os.getenv("MCP_API_KEY", "").strip()
    if not api_key:
        logger.error(
            "未設定 MCP_API_KEY！為確保安全，伺服器拒絕啟動。\n"
            "請執行 `python server.py --generate-key` 產生金鑰後，寫入 .env 的 MCP_API_KEY=..."
        )
        sys.exit(2)

    allow_query_key = os.getenv("MCP_ALLOW_QUERY_KEY", "false").strip().lower() in {"1", "true", "yes"}
    runtime = CampusToolRuntime()
    _attach_optional_supabase(runtime)

    app = create_app(api_key=api_key, runtime=runtime, allow_query_key=allow_query_key)
    logger.info("🚀 NTUST Campus 對話 MCP Server 啟動於 http://%s:%s/mcp", args.host, args.port)
    web.run_app(app, host=args.host, port=args.port, print=None, access_log=None)


if __name__ == "__main__":
    main()
