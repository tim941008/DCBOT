#!/usr/bin/env python3
"""輕量 DC 機器人守護進程 + 網頁控制台 + GitHub 自動部署（零額外依賴，專為 Termux 設計）"""
import asyncio
import collections
import glob
import http.server
import importlib.util
import io
import json
import os
import shutil
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
SYNC_SRC_DIR = Path("/sdcard/DCBot")
CONFIG_PATH = ROOT_DIR / ".host_config.json"
PORT = int(os.getenv("PANEL_PORT", "8080"))
ENTRY_SCRIPT = os.getenv("BOT_ENTRY", "main.py")
GITHUB_REPO = os.getenv("GITHUB_REPO", "tim941008/DCBOT")
GITHUB_BRANCH = os.getenv("GITHUB_BRANCH", "main")
AUTO_DEPLOY_INTERVAL_SEC = int(os.getenv("AUTO_DEPLOY_INTERVAL", "300"))
AUTO_RESTART = True

logs = collections.deque(maxlen=400)
log_lock = threading.Lock()
proc_lock = threading.Lock()
task_lock = threading.Lock()
bot_proc = None
mcp_proc = None
want_running = True
started_at = None
restart_count = 0
busy_task: str | None = None
auto_deploy_enabled = True
deployed_sha = ""
last_github_check = ""


def load_host_config() -> None:
    global auto_deploy_enabled, deployed_sha
    if not CONFIG_PATH.exists():
        return
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        auto_deploy_enabled = bool(data.get("auto_deploy", True))
        deployed_sha = str(data.get("deployed_sha") or "")
    except Exception:
        pass


def save_host_config() -> None:
    try:
        CONFIG_PATH.write_text(
            json.dumps(
                {
                    "auto_deploy": auto_deploy_enabled,
                    "deployed_sha": deployed_sha,
                    "repo": GITHUB_REPO,
                    "branch": GITHUB_BRANCH,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except Exception:
        pass


def add_log(line: str) -> None:
    ts = time.strftime("%H:%M:%S")
    msg = f"[{ts}] {line.rstrip()}"
    with log_lock:
        logs.append(msg)
    print(msg, flush=True)


def is_voice_ready() -> bool:
    try:
        return importlib.util.find_spec("davey") is not None
    except Exception:
        return False


def get_local_ips():
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.append(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    return ips


def _read_env_value(key: str) -> str:
    val = os.getenv(key, "").strip()
    if val:
        return val
    env_path = ROOT_DIR / ".env"
    if not env_path.exists():
        return ""
    try:
        for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


def _stop_mcp_proc():
    global mcp_proc
    with proc_lock:
        p = mcp_proc
        if p and p.poll() is None:
            add_log("正在停止 MCP Server...")
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


def stop_bot_proc():
    global bot_proc, want_running
    want_running = False
    _stop_mcp_proc()
    with proc_lock:
        p = bot_proc
        if p and p.poll() is None:
            add_log("正在停止 DC 機器人...")
            p.terminate()
            try:
                p.wait(timeout=8)
            except subprocess.TimeoutExpired:
                p.kill()
            add_log("DC 機器人已停止。")


def start_bot_request():
    global want_running
    want_running = True


def restart_bot_request():
    global want_running
    with proc_lock:
        p = bot_proc
        mp = mcp_proc
        want_running = True
        if p and p.poll() is None:
            add_log("正在重啟 DC 機器人...")
            p.terminate()
        if mp and mp.poll() is None:
            add_log("正在重啟 MCP Server...")
            mp.terminate()


def _run_maintenance(task_name: str, fn) -> tuple[bool, str]:
    global busy_task
    with task_lock:
        if busy_task is not None:
            return False, f"目前正在執行：{busy_task}"
        busy_task = task_name

    def runner():
        global busy_task
        try:
            add_log(f"=== 開始任務：{task_name} ===")
            fn()
            add_log(f"=== 任務完成：{task_name} ===")
        except Exception as exc:
            add_log(f"❌ 任務失敗（{task_name}）：{exc}")
        finally:
            with task_lock:
                busy_task = None

    threading.Thread(target=runner, daemon=True).start()
    return True, f"已開始：{task_name}"


def _fetch_latest_github_sha() -> tuple[str, str]:
    url = f"https://api.github.com/repos/{GITHUB_REPO}/commits/{GITHUB_BRANCH}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "DCBot-Android-Host/3.3", "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    sha = str(data.get("sha") or "")
    msg = str(((data.get("commit") or {}).get("message") or "")).splitlines()[0][:60]
    return sha, msg


def _pull_from_github(force: bool = True) -> bool:
    global deployed_sha, last_github_check
    last_github_check = time.strftime("%H:%M:%S")
    latest_sha, commit_msg = _fetch_latest_github_sha()
    if not latest_sha:
        add_log("⚠️ 無法取得 GitHub 最新 commit 資訊")
        return False

    short_latest = latest_sha[:7]
    if not force and deployed_sha == latest_sha:
        return False

    add_log(f"正在從 GitHub ({GITHUB_REPO}@{GITHUB_BRANCH}) 下載 {short_latest}：{commit_msg}")
    zip_url = f"https://github.com/{GITHUB_REPO}/archive/refs/heads/{GITHUB_BRANCH}.zip"
    req = urllib.request.Request(zip_url, headers={"User-Agent": "DCBot-Android-Host/3.3"})
    with urllib.request.urlopen(req, timeout=45) as resp:
        raw_zip = resp.read()

    updated = 0
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        entries = []
        has_monorepo_bot = False
        for info in zf.infolist():
            if info.is_dir():
                continue
            parts = info.filename.split("/", 1)
            if len(parts) < 2:
                continue
            rel = parts[1]
            if rel.startswith("apps/dcbot/") and rel.endswith(".py"):
                sub = rel[len("apps/dcbot/"):]
                if "/" not in sub:
                    has_monorepo_bot = True
            entries.append((info, rel))

        for info, rel in entries:
            # 更新 DC Bot 主程式（不動 .env / data/）以及 run_host.py 本身
            if has_monorepo_bot and rel.startswith("apps/dcbot/") and rel.endswith(".py"):
                sub = rel[len("apps/dcbot/"):]
                if "/" not in sub:
                    dst = ROOT_DIR / sub
                    dst.write_bytes(zf.read(info))
                    updated += 1
            elif not has_monorepo_bot and "/" not in rel and rel.endswith(".py"):
                dst = ROOT_DIR / rel
                dst.write_bytes(zf.read(info))
                updated += 1
            elif rel.startswith("apps/mcp_server/") and rel.endswith(".py"):
                sub = rel[len("apps/mcp_server/"):]
                if "/" not in sub:
                    mcp_dir = ROOT_DIR / "mcp_server"
                    mcp_dir.mkdir(parents=True, exist_ok=True)
                    (mcp_dir / sub).write_bytes(zf.read(info))
                    updated += 1
            elif rel in ("apps/android_host/scripts/run_host.py", "android_host/scripts/run_host.py"):
                dst = ROOT_DIR / "run_host.py"
                dst.write_bytes(zf.read(info))
                updated += 1

    deployed_sha = latest_sha
    save_host_config()
    add_log(f"✅ 已從 GitHub 更新 {updated} 個檔案至 {short_latest}，正在重啟機器人...")
    restart_bot_request()
    return True


def auto_deploy_loop():
    global last_github_check
    time.sleep(20)
    while True:
        try:
            if auto_deploy_enabled and busy_task is None:
                last_github_check = time.strftime("%H:%M:%S")
                latest_sha, commit_msg = _fetch_latest_github_sha()
                if latest_sha and deployed_sha and latest_sha != deployed_sha:
                    add_log(f"🔔 偵測到 GitHub 新版本 {latest_sha[:7]}（{commit_msg}），啟動自動部署...")
                    _run_maintenance(
                        f"GitHub 自動部署 ({latest_sha[:7]})",
                        lambda: _pull_from_github(force=True),
                    )
                elif latest_sha and not deployed_sha:
                    # 首次記錄目前基準 SHA，避免一開機就無故重啟
                    globals()["deployed_sha"] = latest_sha
                    save_host_config()
        except Exception as exc:
            add_log(f"自動部署檢查略過：{exc}")
        time.sleep(AUTO_DEPLOY_INTERVAL_SEC)


def _sync_py_files() -> int:
    if not SYNC_SRC_DIR.exists():
        add_log(f"⚠️ 找不到中繼目錄：{SYNC_SRC_DIR}")
        return 0
    copied = 0
    for src in sorted(glob.glob(str(SYNC_SRC_DIR / "*.py"))):
        name = Path(src).name
        dst = ROOT_DIR / name
        shutil.copy2(src, dst)
        copied += 1
        add_log(f"已同步：{name}")
    add_log(f"共同步 {copied} 個 Python 檔案。")
    return copied


def _install_davey() -> bool:
    env = os.environ.copy()
    env["ANDROID_API_LEVEL"] = "30"
    env["CARGO_BUILD_TARGET"] = "aarch64-linux-android"
    env["PYTHONUNBUFFERED"] = "1"
    add_log("正在執行 pip install 'davey>=0.1.6,<0.2'（首次編譯可能需要 1~3 分鐘，請稍候）...")
    p = subprocess.Popen(
        [sys.executable, "-m", "pip", "install", "--force-reinstall", "davey>=0.1.6,<0.2"],
        cwd=str(ROOT_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    assert p.stdout is not None
    for line in p.stdout:
        add_log(line)
    code = p.wait()
    if code == 0:
        add_log("✅ davey 安裝成功！")
        return True
    add_log(f"❌ davey 安裝失敗（exit code={code}）")
    return False


def _task_sync():
    _sync_py_files()
    restart_bot_request()


def _task_fix_voice():
    ok = _install_davey()
    if ok:
        restart_bot_request()


def _task_fix_all():
    _sync_py_files()
    _install_davey()
    restart_bot_request()


def supervisor_loop():
    global bot_proc, started_at, restart_count
    while True:
        if not want_running:
            time.sleep(0.5)
            continue

        add_log(f"啟動 DC 機器人：python {ENTRY_SCRIPT}")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        try:
            p = subprocess.Popen(
                [sys.executable, "-u", str(ROOT_DIR / ENTRY_SCRIPT)],
                cwd=str(ROOT_DIR),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
        except Exception as e:
            add_log(f"啟動失敗：{e}")
            time.sleep(5)
            continue

        with proc_lock:
            bot_proc = p
            started_at = time.time()

        assert p.stdout is not None
        for line in p.stdout:
            add_log(line)

        code = p.wait()
        add_log(f"機器人已結束（exit code={code}）")

        if want_running and AUTO_RESTART:
            restart_count += 1
            add_log(f"5 秒後自動重啟（第 {restart_count} 次）...")
            for _ in range(10):
                if not want_running:
                    break
                time.sleep(0.5)


HTML = """<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>vivo V30 DC 機器人控制台</title>
<style>
body{margin:0;background:#0f172a;color:#f8fafc;font-family:system-ui,sans-serif;padding:18px}
.wrap{max-width:960px;margin:0 auto}.card{background:#1e293b;border:1px solid #334155;border-radius:14px;padding:16px;margin-bottom:14px}
.row{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px}
button{border:none;border-radius:9px;padding:9px 15px;font-weight:600;cursor:pointer;color:#fff;background:#5865f2}
button.ok{background:#16a34a}button.danger{background:#dc2626}button.sec{background:#334155}button.warn{background:#d97706}
.badge{padding:5px 12px;border-radius:999px;font-size:13px;background:#334155}
.badge.on{background:#15803d}
pre{background:#020617;color:#86efac;padding:12px;border-radius:10px;border:1px solid #334155;height:56vh;overflow:auto;font-size:12px;white-space:pre-wrap;word-break:break-word}
</style></head><body><div class="wrap">
<div class="card"><div class="row">
  <div><h2 style="margin:0">🤖 vivo V30 DC 機器人主機</h2><div id="info" style="color:#94a3b8;font-size:13px;margin-top:4px">載入中...</div></div>
  <span id="badge" class="badge">讀取中</span>
</div><div style="margin-top:14px;display:flex;gap:8px;flex-wrap:wrap">
  <button class="ok" onclick="act('start')">▶️ 啟動</button>
  <button onclick="act('restart')">🔄 重啟</button>
  <button class="danger" onclick="act('stop')">⏹️ 停止</button>
  <button onclick="act('github-update')">☁️ 從 GitHub 更新</button>
  <button class="sec" onclick="act('sync')">📥 本機同步</button>
  <button class="warn" onclick="act('fix-voice')">🎙️ 補裝語音(davey)</button>
  <button class="sec" onclick="act('clear')">🧹 清除日誌</button>
</div></div>
<div class="card"><pre id="log">等待日誌...</pre></div>
</div><script>
async function poll(){
  const r=await fetch('/api/status');const d=await r.json();
  const b=document.getElementById('badge');
  b.textContent=d.running?'🟢 運行中':'⚪ 已停止';b.className='badge'+(d.running?' on':'');
  const voice=d.voice_ready?'語音就緒':'語音未裝davey';
  const sha=d.deployed_sha?` · GitHub:${d.deployed_sha}`:'';
  const ad=d.auto_deploy?' · 自動部署:開':' · 自動部署:關';
  const busy=d.busy_task?` · 執行中:${d.busy_task}`:'';
  document.getElementById('info').textContent=`腳本:${d.entry} · 運行:${d.uptime}s · ${voice}${sha}${ad}${busy}`;
  const el=document.getElementById('log');
  const atBot=el.scrollHeight-el.scrollTop-el.clientHeight<50;
  el.textContent=d.logs.join('\\n')||'尚無日誌';
  if(atBot)el.scrollTop=el.scrollHeight;
}
async function act(a){await fetch('/api/'+a,{method:'POST'});setTimeout(poll,400);}
poll();setInterval(poll,2000);
</script></body></html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send(self, code, ctype, data: bytes):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, code: int, obj: dict):
        self._send(code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else "{}"
        try:
            return json.loads(raw) if raw.strip() else {}
        except Exception:
            return {}

    def do_GET(self):
        if self.path == "/" or self.path == "/index.html":
            self._send(200, "text/html; charset=utf-8", HTML.encode("utf-8"))
        elif self.path == "/api/status":
            with proc_lock:
                running = bot_proc is not None and bot_proc.poll() is None
                mcp_running = mcp_proc is not None and mcp_proc.poll() is None
                up = int(time.time() - started_at) if (running and started_at) else 0
            with log_lock:
                cur_logs = list(logs)
            with task_lock:
                cur_task = busy_task
            self._send_json(200, {
                "running": running,
                "mcp_running": mcp_running,
                "entry": ENTRY_SCRIPT,
                "uptime": up,
                "restarts": restart_count,
                "voice_ready": is_voice_ready(),
                "busy_task": cur_task,
                "auto_deploy": auto_deploy_enabled,
                "deployed_sha": deployed_sha[:7] if deployed_sha else "",
                "last_check": last_github_check,
                "api_version": 4,
                "logs": cur_logs,
            })
        else:
            self._send(404, "text/plain", b"Not Found")

    def do_POST(self):
        global ENTRY_SCRIPT, auto_deploy_enabled
        if self.path == "/api/start":
            start_bot_request()
            self._send_json(200, {"ok": True})
        elif self.path == "/api/stop":
            stop_bot_proc()
            self._send_json(200, {"ok": True})
        elif self.path == "/api/restart":
            restart_bot_request()
            self._send_json(200, {"ok": True})
        elif self.path == "/api/clear":
            with log_lock:
                logs.clear()
            self._send_json(200, {"ok": True})
        elif self.path == "/api/sync":
            ok, msg = _run_maintenance("同步最新程式碼與課表字型", _task_sync)
            self._send_json(200 if ok else 409, {"ok": ok, "message": msg})
        elif self.path == "/api/fix-voice":
            ok, msg = _run_maintenance("安裝語音套件 davey", _task_fix_voice)
            self._send_json(200 if ok else 409, {"ok": ok, "message": msg})
        elif self.path == "/api/fix-all":
            ok, msg = _run_maintenance("一鍵全部修補（同步＋語音）", _task_fix_all)
            self._send_json(200 if ok else 409, {"ok": ok, "message": msg})
        elif self.path == "/api/github-update":
            ok, msg = _run_maintenance("從 GitHub 拉取最新程式碼並重啟", lambda: _pull_from_github(force=True))
            self._send_json(200 if ok else 409, {"ok": ok, "message": msg})
        elif self.path == "/api/auto-deploy":
            body = self._read_json_body()
            auto_deploy_enabled = bool(body.get("enabled", True))
            save_host_config()
            state_txt = "已開啟（每 5 分鐘自動檢查 GitHub）" if auto_deploy_enabled else "已關閉"
            add_log(f"GitHub 自動部署：{state_txt}")
            self._send_json(200, {"ok": True, "auto_deploy": auto_deploy_enabled, "message": f"自動部署{state_txt}"})
        elif self.path == "/api/moodle-bind":
            code, payload = handle_moodle_bind(self._read_json_body())
            self._send_json(code, payload)
        elif self.path == "/api/entry":
            body = self._read_json_body()
            new_entry = str(body.get("entry") or "").strip()
            if not new_entry or "/" in new_entry or "\\" in new_entry or not new_entry.endswith(".py"):
                self._send_json(400, {"ok": False, "message": "無效的 .py 腳本名稱"})
                return
            if not (ROOT_DIR / new_entry).exists():
                self._send_json(404, {"ok": False, "message": f"找不到檔案：{new_entry}"})
                return
            ENTRY_SCRIPT = new_entry
            add_log(f"已切換啟動腳本為：{ENTRY_SCRIPT}")
            restart_bot_request()
            self._send_json(200, {"ok": True, "entry": ENTRY_SCRIPT})
        else:
            self._send_json(404, {"ok": False, "message": "Not Found"})


def _bot_module_dir() -> Path:
    """Bot 模組位置：手機部署時與 run_host.py 同目錄，monorepo 開發時在 apps/dcbot。"""
    if (ROOT_DIR / "moodle_client.py").exists():
        return ROOT_DIR
    candidate = ROOT_DIR.parent.parent / "dcbot"
    if (candidate / "moodle_client.py").exists():
        return candidate
    return ROOT_DIR


def _bind_moodle_token_sync(discord_user_id: str, link: str) -> dict:
    """解析 SSO token 連結、驗證並加密保存綁定（沿用 bot 的 moodle 模組）。

    token 只在記憶體中處理，不寫入日誌。
    """
    module_dir = _bot_module_dir()
    if str(module_dir) not in sys.path:
        sys.path.insert(0, str(module_dir))
    from config import MOODLE_BASE_URL
    from moodle_client import fetch_token_courses, fetch_token_site_info, parse_sso_launch_token
    from moodle_store import MoodleStore

    token = parse_sso_launch_token(link)

    async def _verify():
        info = await fetch_token_site_info(token, base_url=MOODLE_BASE_URL)
        moodle_uid = int(info["userid"])
        courses = await fetch_token_courses(token, moodle_uid, base_url=MOODLE_BASE_URL)
        return info, moodle_uid, courses

    info, moodle_uid, courses = asyncio.run(_verify())
    fullname = str(info.get("fullname") or info.get("username") or "").strip()
    store = MoodleStore()
    try:
        from database import create_supabase_client

        store.set_supabase(create_supabase_client())
    except Exception:
        pass  # Supabase 不可用時仍保存至本機加密檔
    store.save_binding(
        discord_user_id,
        secret=token,
        base_url=MOODLE_BASE_URL,
        moodle_userid=moodle_uid,
        moodle_fullname=fullname,
    )
    return {"account": fullname or str(moodle_uid), "course_count": len(courses)}


def handle_moodle_bind(body: dict, binder=None) -> tuple[int, dict]:
    """POST /api/moodle-bind：App 攔截到的 dcbot://token 連結在此完成綁定。"""
    discord_user_id = str(body.get("discord_user_id") or "").strip()
    link = str(body.get("link") or "").strip()
    if not re.fullmatch(r"\d{17,20}", discord_user_id):
        return 400, {"ok": False, "message": "Discord ID 格式不正確，請填 17~20 位數字 ID"}
    if not link:
        return 400, {"ok": False, "message": "沒有收到登入連結，請重新 SSO 登入"}
    bind = binder or _bind_moodle_token_sync
    try:
        result = bind(discord_user_id, link)
    except Exception as exc:
        # 錯誤訊息不得夾帶 token / 連結明文
        msg = str(exc).replace(link, "***")
        token_part = link.split("token=", 1)[-1].split("&", 1)[0]
        if token_part:
            msg = msg.replace(token_part, "***")
        add_log(f"Moodle SSO 綁定失敗（Discord {discord_user_id}）：{msg}")
        return 400, {"ok": False, "message": msg or "綁定失敗，請重新 SSO 登入"}
    add_log(f"✅ Moodle SSO 綁定成功（Discord {discord_user_id}，{result.get('course_count', 0)} 門課）")
    return 200, {
        "ok": True,
        "message": "SSO 綁定成功",
        "account": result.get("account", ""),
        "course_count": result.get("course_count", 0),
    }


def mcp_supervisor_loop():
    """若 .env 已設定 MCP_API_KEY 且 mcp_server/server.py 存在，自動隨主機常駐唯讀 MCP Server。"""
    global mcp_proc
    mcp_entry = ROOT_DIR / "mcp_server" / "server.py"
    while True:
        enabled = _read_env_value("MCP_ENABLED").lower() not in {"0", "false", "no", "off"}
        api_key = _read_env_value("MCP_API_KEY")
        if not want_running or not enabled or not api_key or not mcp_entry.exists():
            time.sleep(2)
            continue

        add_log("啟動唯讀 MCP Server：python mcp_server/server.py")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        try:
            p = subprocess.Popen(
                [sys.executable, "-u", str(mcp_entry)],
                cwd=str(ROOT_DIR),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
        except Exception as exc:
            add_log(f"MCP Server 啟動失敗：{exc}")
            time.sleep(5)
            continue

        with proc_lock:
            mcp_proc = p

        assert p.stdout is not None
        for line in p.stdout:
            add_log(f"[MCP] {line}")

        code = p.wait()
        add_log(f"[MCP] MCP Server 已結束（exit code={code}）")
        if want_running and AUTO_RESTART:
            time.sleep(5)


def main():
    load_host_config()
    signal.signal(signal.SIGINT, lambda *_: (stop_bot_proc(), sys.exit(0)))
    threading.Thread(target=supervisor_loop, daemon=True).start()
    threading.Thread(target=mcp_supervisor_loop, daemon=True).start()
    threading.Thread(target=auto_deploy_loop, daemon=True).start()
    ips = get_local_ips()
    add_log(f"網頁控制台已啟動：http://{ips[0] if ips else '127.0.0.1'}:{PORT}（自動部署：{'開' if auto_deploy_enabled else '關'}）")
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.serve_forever()


if __name__ == "__main__":
    main()
