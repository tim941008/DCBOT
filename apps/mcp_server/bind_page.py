"""手機綁定網頁 /bind：讓一般使用者用手機瀏覽器完成 Moodle SSO 綁定。

流程：Discord /moodle 產生一次性代碼連結 → 手機點開本頁 → 開學校 SSO
登入頁（launch.php）→ 登入後把 token 連結送回本頁完成綁定。

自動接 token 是漸進增強：本頁嘗試 navigator.registerProtocolHandler
註冊 web+dcbot scheme，launch.php 用 urlscheme=web+dcbot，支援的瀏覽器
（主要為桌面 Chrome；Android Chrome 支援有限、iOS Safari 不支援）
點 Moodle 頁上的連結會自動跳回本頁並送出。不支援時走備援：長按連結
複製、回本頁貼上（貼上自動送出）。
"""
from __future__ import annotations

import html
import logging
from pathlib import Path
import sys
from typing import Any, Awaitable, Callable

from aiohttp import web

_THIS_DIR = Path(__file__).resolve().parent
for _bot_dir in (_THIS_DIR.parent / "dcbot", _THIS_DIR.parent):
    if (_bot_dir / "config.py").exists() and str(_bot_dir) not in sys.path:
        sys.path.insert(0, str(_bot_dir))
        break

logger = logging.getLogger(__name__)

# binder(user_id, link) -> {"account": str, "course_count": int}，失敗 raise
Binder = Callable[[str, str], Awaitable[dict[str, Any]]]


def _launch_url(scheme: str) -> str:
    from config import MOODLE_BASE_URL

    return (
        f"{MOODLE_BASE_URL}/admin/tool/mobile/launch.php"
        f"?service=moodle_mobile_app&passport=dcbot&urlscheme={scheme}&confirmed=1"
    )


def _page(body: str) -> web.Response:
    doc = f"""<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Moodle SSO 綁定</title>
<style>
body{{font-family:-apple-system,"Noto Sans TC",sans-serif;background:#101218;color:#f2f3f5;
margin:0;padding:20px;line-height:1.6}}
.card{{max-width:520px;margin:0 auto;background:#1b1e28;border-radius:20px;padding:22px}}
h1{{font-size:22px;margin:0 0 6px}} .sub{{color:#9aa0b4;font-size:14px;margin-bottom:16px}}
.step{{margin:18px 0}} .step b{{color:#8b9dff}}
a.btn,button{{display:block;width:100%;box-sizing:border-box;text-align:center;
background:#5865f2;color:#fff;border:0;border-radius:14px;padding:14px;
font-size:16px;font-weight:700;text-decoration:none;cursor:pointer}}
a.btn.secondary{{background:#2b3042;color:#a5b4ff;font-weight:600;margin-top:10px}}
textarea{{width:100%;box-sizing:border-box;min-height:88px;border-radius:12px;border:1px solid #333a4d;
background:#0b0d12;color:#f2f3f5;padding:12px;font-size:14px}}
#status{{margin-top:14px;padding:12px;border-radius:12px;display:none;white-space:pre-wrap}}
#status.ok{{display:block;background:#123524;color:#7ee2a8}}
#status.err{{display:block;background:#3a1620;color:#ff9aa5}}
#status.info{{display:block;background:#222633;color:#c9cede}}
.note{{color:#9aa0b4;font-size:13px}} li{{margin:4px 0}}
</style></head><body><div class="card">{body}</div></body></html>"""
    return web.Response(
        text=doc,
        content_type="text/html",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


def _error_page(message: str) -> web.Response:
    return _page(
        "<h1>🔗 Moodle SSO 綁定</h1>"
        f'<div id="status" class="err">{html.escape(message)}</div>'
        '<p class="note">請回 Discord 用 /moodle 重新產生綁定連結（10 分鐘內有效）。</p>'
    )


def _bind_page(code: str) -> web.Response:
    auto_url = html.escape(_launch_url("web+dcbot"), quote=True)
    manual_url = html.escape(_launch_url("dcbot"), quote=True)
    body = f"""
<h1>🎓 Moodle SSO 綁定</h1>
<div class="sub">用學校帳號登入一次，之後機器人就能幫你看作業死線與成績。密碼只在學校頁面輸入。</div>

<div class="step"><b>步驟 1</b>　點下方按鈕，在新分頁用學校 SSO 登入
<a class="btn" href="{auto_url}" target="_blank" rel="noopener">🎓 開啟學校 SSO 登入頁</a>
<a class="btn secondary" href="{manual_url}" target="_blank" rel="noopener">登入頁打不開？改用一般版連結</a></div>

<div class="step"><b>步驟 2</b>　登入後頁面會出現「若應用程式沒有自動開啟，請點選這裡」
<ul>
<li>先直接<b>點那個連結</b>：支援的瀏覽器會自動跳回本頁完成綁定（瀏覽器若問是否允許開啟連結，請選允許）。</li>
<li>沒跳回來就<b>長按那個連結 → 複製連結</b>，切回本頁貼到下面輸入框，會自動送出。
（iPhone Safari：長按後選「拷貝」；Android Chrome：長按後選「複製連結網址」。）</li>
</ul>
<textarea id="link" placeholder="把複製的 token 連結貼到這裡（貼上自動送出）"></textarea>
<button id="submit" style="margin-top:10px">✅ 完成綁定</button></div>

<div id="status"></div>
<p class="note">綁定連結 10 分鐘內有效、只能用一次。Token 會加密保存，隨時可在 Discord 解除綁定。</p>
<script>
const code = {code!r};
const statusEl = document.getElementById('status');
const linkEl = document.getElementById('link');
function show(kind, text) {{ statusEl.className = kind; statusEl.textContent = text; }}
async function submit(link) {{
  link = (link || '').trim();
  if (!link) {{ show('err', '還沒有貼上連結喔，先完成步驟 1 登入再複製連結。'); return; }}
  show('info', '驗證中，請稍候…');
  try {{
    const resp = await fetch('/bind/submit', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{code: code, link: link}}),
    }});
    const data = await resp.json();
    if (data.ok) {{
      show('ok', '✅ 綁定成功！\\nMoodle 帳號：' + data.account + '\\n讀取到 ' + data.course_count + ' 門課\\n可以關掉這頁，回 Discord 用 /moodle 了。');
      linkEl.value = '';
    }} else {{
      show('err', '❌ ' + (data.message || '綁定失敗，請重新登入再試一次。'));
    }}
  }} catch (e) {{
    show('err', '❌ 連不上主機，請確認網路後再按一次「完成綁定」。');
  }}
}}
document.getElementById('submit').addEventListener('click', () => submit(linkEl.value));
linkEl.addEventListener('paste', () => setTimeout(() => submit(linkEl.value), 50));
// 漸進增強：註冊 web+dcbot scheme，支援的瀏覽器點 Moodle 連結會自動跳回本頁
try {{
  if (navigator.registerProtocolHandler) {{
    navigator.registerProtocolHandler(
      'web+dcbot',
      location.origin + '/bind?code=' + encodeURIComponent(code) + '&tokenlink=%s'
    );
  }}
}} catch (e) {{ /* 不支援就走貼上流程 */ }}
// 自動跳回時 token 連結在網址參數裡：送出後立刻從網址列移除
const params = new URLSearchParams(location.search);
const tokenlink = params.get('tokenlink');
if (tokenlink) {{
  history.replaceState(null, '', location.pathname + '?code=' + encodeURIComponent(code));
  submit(tokenlink);
}}
</script>"""
    return _page(body)


async def _default_binder(runtime, user_id: str, link: str) -> dict[str, Any]:
    """沿用 bot 的解析/驗證/加密保存邏輯完成綁定（token 不寫日誌）。"""
    from config import MOODLE_BASE_URL
    from moodle_client import (
        fetch_token_courses,
        fetch_token_site_info,
        parse_sso_launch_token,
    )

    token = parse_sso_launch_token(link)
    info = await fetch_token_site_info(token, base_url=MOODLE_BASE_URL)
    moodle_uid = int(info["userid"])
    fullname = str(info.get("fullname") or info.get("username") or "").strip()
    courses = await fetch_token_courses(token, moodle_uid, base_url=MOODLE_BASE_URL)
    runtime.moodle_store.save_binding(
        user_id,
        secret=token,
        base_url=MOODLE_BASE_URL,
        moodle_userid=moodle_uid,
        moodle_fullname=fullname,
    )
    return {"account": fullname or str(moodle_uid), "course_count": len(courses)}


def register_bind_routes(app: web.Application, *, runtime, code_store, binder: Binder | None = None) -> None:
    async def handle_bind_page(request: web.Request) -> web.Response:
        code = (request.query.get("code") or "").strip()
        if code_store.peek(code) is None:
            return _error_page("這個綁定連結已過期或已被使用。")
        return _bind_page(code)

    async def handle_bind_submit(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        code = str(body.get("code") or "").strip()
        link = str(body.get("link") or "").strip()
        user_id = code_store.peek(code)
        if user_id is None:
            return web.json_response(
                {"ok": False, "message": "綁定連結已過期或已被使用，請回 Discord 重新產生。"},
                status=400,
            )
        if not link:
            return web.json_response(
                {"ok": False, "message": "沒有收到登入連結，請先完成 SSO 登入再貼上。"},
                status=400,
            )
        try:
            if binder is not None:
                result = await binder(user_id, link)
            else:
                result = await _default_binder(runtime, user_id, link)
        except Exception as exc:
            # 錯誤訊息不得夾帶 token / 連結明文；代碼不消耗，可在有效期內重試
            msg = str(exc).replace(link, "***")
            token_part = link.split("token=", 1)[-1].split("&", 1)[0]
            if token_part:
                msg = msg.replace(token_part, "***")
            logger.info("手機綁定網頁綁定失敗（Discord %s）：%s", user_id, type(exc).__name__)
            return web.json_response(
                {"ok": False, "message": msg or "綁定失敗，請重新 SSO 登入再試一次。"},
                status=400,
            )
        # 驗證成功才消耗代碼（單次使用、防重放）
        if code_store.consume(code) is None:
            return web.json_response(
                {"ok": False, "message": "綁定連結已過期或已被使用，請回 Discord 重新產生。"},
                status=400,
            )
        logger.info("✅ 手機綁定網頁綁定成功（Discord %s）", user_id)
        return web.json_response(
            {
                "ok": True,
                "account": result.get("account", ""),
                "course_count": result.get("course_count", 0),
            }
        )

    app.router.add_get("/bind", handle_bind_page)
    app.router.add_post("/bind/submit", handle_bind_submit)
