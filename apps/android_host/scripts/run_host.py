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
tunnel_proc = None
want_running = True
started_at = None
mcp_started_at = None
tunnel_started_at = None
restart_count = 0
mcp_restart_count = 0
tunnel_restart_count = 0
public_tunnel_url = ""
tunnel_mode = "off"
busy_task: str | None = None
auto_deploy_enabled = True
deployed_sha = ""
# run_host.py 自我更新後、新版程序尚未重新拉取前為 True（持久化）。
# 舊版程序拉到新版 run_host.py 時只會把檔案寫到磁碟、記憶體仍是舊邏輯
# （例如不會抽 assets/），若同時把 deployed_sha 標成最新，之後自動部署
# 因 SHA 相同永遠跳過，缺的檔案永遠補不回來。
repull_pending = False
# SHA 相同但教學影片缺失時，每個 supervisor 程序最多主動重拉一次，避免迴圈。
_asset_repull_attempted = False
TUTORIAL_ASSET_REL = Path("assets") / "gemini-mcp-tutorial.mp4"
last_github_check = ""
_battery_cache: tuple[float, dict] = (0.0, {})


def load_host_config() -> None:
    global auto_deploy_enabled, deployed_sha, repull_pending
    if not CONFIG_PATH.exists():
        return
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        auto_deploy_enabled = bool(data.get("auto_deploy", True))
        deployed_sha = str(data.get("deployed_sha") or "")
        repull_pending = bool(data.get("repull_pending", False))
    except Exception:
        pass


def save_host_config() -> None:
    try:
        CONFIG_PATH.write_text(
            json.dumps(
                {
                    "auto_deploy": auto_deploy_enabled,
                    "deployed_sha": deployed_sha,
                    "repull_pending": repull_pending,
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


def _compute_backoff(consecutive_failures: int, base: int = 5, cap: int = 60) -> int:
    """指數退避秒數（5 -> 10 -> 20 -> 40 -> 60），避免設定錯誤時瘋狂重啟耗電。"""
    exp = max(0, int(consecutive_failures) - 1)
    return min(cap, base * (2 ** min(exp, 4)))


def _read_battery_cached() -> dict:
    global _battery_cache
    now = time.time()
    ts, cached = _battery_cache
    if now - ts < 60 and cached:
        return cached
    if not shutil.which("termux-battery-status"):
        return {}
    try:
        res = subprocess.run(
            ["termux-battery-status"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            out = {
                "battery_pct": data.get("percentage"),
                "battery_temp": data.get("temperature"),
                "battery_status": data.get("status"),
            }
            _battery_cache = (now, out)
            return out
    except Exception:
        pass
    _battery_cache = (now, {})
    return {}


def get_system_metrics() -> dict:
    """零依賴讀取手機主機 RAM、磁碟、負載與電池狀態。"""
    metrics: dict = {}
    # 1. Disk usage
    try:
        du = shutil.disk_usage(ROOT_DIR)
        metrics["disk_free_gb"] = round(du.free / (1024 ** 3), 2)
        metrics["disk_total_gb"] = round(du.total / (1024 ** 3), 2)
        metrics["disk_percent"] = round((du.used / du.total) * 100, 1) if du.total else 0.0
    except Exception:
        pass

    # 2. Memory (/proc/meminfo on Linux/Android)
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        try:
            vals = {}
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    parts = v.strip().split()
                    if parts and parts[0].isdigit():
                        vals[k.strip()] = int(parts[0])  # kB
            total_kb = vals.get("MemTotal", 0)
            avail_kb = vals.get("MemAvailable", vals.get("MemFree", 0))
            if total_kb > 0:
                used_kb = max(0, total_kb - avail_kb)
                metrics["mem_total_mb"] = round(total_kb / 1024)
                metrics["mem_used_mb"] = round(used_kb / 1024)
                metrics["mem_percent"] = round((used_kb / total_kb) * 100, 1)
        except Exception:
            pass

    # 3. Load average
    if hasattr(os, "getloadavg"):
        try:
            l1, l5, _ = os.getloadavg()
            metrics["load_1m"] = round(l1, 2)
            metrics["load_5m"] = round(l5, 2)
        except Exception:
            pass

    # 4. Battery (cached 60s)
    metrics.update(_read_battery_cached())
    return metrics


def _stop_mcp_proc():
    global mcp_proc
    with proc_lock:
        p = mcp_proc
        if p and p.poll() is None:
            add_log("[MCP] 正在停止 MCP Server...")
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


def _stop_tunnel_proc():
    global tunnel_proc
    with proc_lock:
        p = tunnel_proc
        if p and p.poll() is None:
            add_log("[TUNNEL] 正在停止 HTTPS Tunnel...")
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


def stop_bot_proc():
    global bot_proc, want_running
    want_running = False
    _stop_mcp_proc()
    _stop_tunnel_proc()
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


def restart_mcp_request():
    with proc_lock:
        mp = mcp_proc
        if mp and mp.poll() is None:
            add_log("[MCP] 正在重啟 MCP Server...")
            mp.terminate()


def restart_tunnel_request():
    with proc_lock:
        tp = tunnel_proc
        if tp and tp.poll() is None:
            add_log("[TUNNEL] 正在重啟 HTTPS Tunnel...")
            tp.terminate()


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
            add_log("[MCP] 正在重啟 MCP Server...")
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


def _self_restart() -> None:
    """以磁碟上的新版 run_host.py 取代目前程序（exec，不回傳；失敗才回傳）。"""
    add_log("♻️ run_host.py 已更新，正在自我重啟套用新版...")
    stop_bot_proc()
    os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve())])


def _pull_from_github(force: bool = True) -> bool:
    global deployed_sha, repull_pending, last_github_check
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

    # 自我更新偵測：拉取前先記住磁碟上 run_host.py 內容，拉完比對。
    self_path = ROOT_DIR / "run_host.py"
    try:
        self_before = self_path.read_bytes() if self_path.exists() else b""
    except OSError:
        self_before = b""
    self_after = b""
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
            elif has_monorepo_bot and rel.startswith("apps/dcbot/assets/"):
                # 教學影片等 assets 資產也要部署，否則 mcp_tutorial
                # 在主機上找不到 assets 只會 fallback 文字教學
                sub = rel[len("apps/dcbot/assets/"):]
                if sub and "/" not in sub:
                    assets_dir = ROOT_DIR / "assets"
                    assets_dir.mkdir(parents=True, exist_ok=True)
                    (assets_dir / sub).write_bytes(zf.read(info))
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
                self_after = zf.read(info)
                self_path.write_bytes(self_after)
                updated += 1
            elif rel == "apps/android_host/scripts/setup_mcp_tunnel.sh":
                dst = ROOT_DIR / "setup_mcp_tunnel.sh"
                dst.write_bytes(zf.read(info).replace(b"\r\n", b"\n"))
                try:
                    dst.chmod(0o755)
                except Exception:
                    pass
                updated += 1

    if self_after and self_after != self_before:
        # 雞生蛋防護：本次拉取用的是舊版程序邏輯，新版才有的部署行為
        # （如抽 assets/）這次沒執行。不要把 deployed_sha 標成最新，
        # 標記 repull_pending 並自我重啟，讓新版程序啟動後重新拉一次補齊。
        repull_pending = True
        save_host_config()
        add_log(
            f"✅ 已從 GitHub 更新 {updated} 個檔案至 {short_latest}，"
            "含新版 run_host.py；自我重啟後將重新拉取補齊部署..."
        )
        try:
            _self_restart()
        except Exception as exc:
            add_log(f"⚠️ 自我重啟失敗（{exc}），請手動重啟主機後按 GitHub 熱更新")
        restart_bot_request()
        return True

    deployed_sha = latest_sha
    repull_pending = False
    save_host_config()
    add_log(f"✅ 已從 GitHub 更新 {updated} 個檔案至 {short_latest}，正在重啟機器人...")
    restart_bot_request()
    return True


def _tutorial_asset_missing() -> bool:
    asset = ROOT_DIR / TUTORIAL_ASSET_REL
    try:
        return not asset.is_file() or asset.stat().st_size == 0
    except OSError:
        return True


def _auto_deploy_action(latest_sha: str) -> str:
    """回傳 pull / baseline / none。

    repull_pending（自我更新後待補拉）或教學影片缺失時，即使 SHA 相同
    也要拉，否則舊版程序漏抽的 assets 永遠補不回來。
    """
    if not latest_sha:
        return "none"
    if repull_pending:
        return "pull"
    if deployed_sha and latest_sha != deployed_sha:
        return "pull"
    if _tutorial_asset_missing() and not _asset_repull_attempted:
        return "pull"
    if not deployed_sha:
        return "baseline"
    return "none"


def auto_deploy_loop():
    global last_github_check, _asset_repull_attempted
    time.sleep(20)
    while True:
        try:
            if auto_deploy_enabled and busy_task is None:
                last_github_check = time.strftime("%H:%M:%S")
                latest_sha, commit_msg = _fetch_latest_github_sha()
                action = _auto_deploy_action(latest_sha)
                if action == "pull":
                    if latest_sha == deployed_sha and not repull_pending:
                        # SHA 相同純粹補 assets：本程序只試一次，避免迴圈重拉
                        _asset_repull_attempted = True
                        add_log("🔔 教學影片 assets 缺失，重新拉取補齊...")
                    else:
                        add_log(f"🔔 偵測到 GitHub 新版本 {latest_sha[:7]}（{commit_msg}），啟動自動部署...")
                    _run_maintenance(
                        f"GitHub 自動部署 ({latest_sha[:7]})",
                        lambda: _pull_from_github(force=True),
                    )
                elif action == "baseline":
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
    consecutive_failures = 0
    while True:
        if not want_running:
            consecutive_failures = 0
            time.sleep(0.5)
            continue

        add_log(f"啟動 DC 機器人：python {ENTRY_SCRIPT}")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        launch_ts = time.time()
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
            consecutive_failures += 1
            time.sleep(_compute_backoff(consecutive_failures))
            continue

        with proc_lock:
            bot_proc = p
            started_at = launch_ts

        assert p.stdout is not None
        for line in p.stdout:
            add_log(line)

        code = p.wait()
        ran_for = time.time() - launch_ts
        add_log(f"機器人已結束（exit code={code}，運行 {int(ran_for)}s）")

        if ran_for >= 60:
            consecutive_failures = 0
        else:
            consecutive_failures += 1

        if want_running and AUTO_RESTART:
            restart_count += 1
            delay = _compute_backoff(consecutive_failures)
            add_log(f"{delay} 秒後自動重啟（第 {restart_count} 次）...")
            for _ in range(delay * 2):
                if not want_running:
                    break
                time.sleep(0.5)


HTML = """<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>vivo V30 手機雲端主機控制台</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#0b1120;color:#f1f5f9;font-family:system-ui,-apple-system,sans-serif;padding:16px}
.wrap{max-width:1040px;margin:0 auto}
.card{background:#111c33;border:1px solid #1e293b;border-radius:14px;padding:16px;margin-bottom:14px}
.row{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px;margin-bottom:14px}
.svc{background:#111c33;border:1px solid #1e293b;border-radius:14px;padding:14px}
.svc h3{margin:0 0 6px;font-size:15px;display:flex;justify-content:space-between;align-items:center}
.meta{color:#94a3b8;font-size:12px;line-height:1.5;min-height:36px}
.metrics{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:#cbd5e1;margin-top:8px}
.pill{background:#1e293b;padding:4px 10px;border-radius:999px}
.badge{padding:3px 10px;border-radius:999px;font-size:12px;background:#334155;color:#cbd5e1}
.badge.on{background:#15803d;color:#fff}
button{border:none;border-radius:8px;padding:8px 13px;font-size:13px;font-weight:600;cursor:pointer;color:#fff;background:#5865f2}
button.sm{padding:5px 10px;font-size:12px}
button.ok{background:#16a34a}button.danger{background:#dc2626}button.sec{background:#334155}button.warn{background:#d97706}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px;align-items:center}
.tab{background:#1e293b;color:#cbd5e1;padding:5px 11px;border-radius:999px;font-size:12px;cursor:pointer;border:none}
.tab.active{background:#3b82f6;color:#fff}
input.search{margin-left:auto;background:#020617;border:1px solid #334155;color:#f8fafc;border-radius:8px;padding:5px 10px;font-size:12px;min-width:160px}
pre{background:#020617;color:#86efac;padding:12px;border-radius:10px;border:1px solid #1e293b;height:50vh;overflow:auto;font-size:12px;white-space:pre-wrap;word-break:break-word;margin:0}
.urlbox{background:#020617;border:1px solid #1e293b;border-radius:8px;padding:6px 10px;font-size:12px;color:#38bdf8;word-break:break-all;margin-top:6px}
</style></head><body><div class="wrap">
<div class="card">
  <div class="row">
    <div>
      <h2 style="margin:0;font-size:19px">☁️ vivo V30 手機雲端主機</h2>
      <div id="info" style="color:#94a3b8;font-size:12px;margin-top:4px">載入中...</div>
    </div>
    <div style="display:flex;gap:6px;flex-wrap:wrap">
      <button class="ok" onclick="act('start')">▶️ 全部啟動</button>
      <button onclick="act('restart')">🔄 全部重啟</button>
      <button class="danger" onclick="act('stop')">⏹️ 全部停止</button>
      <button onclick="act('github-update')">☁️ GitHub 熱更新</button>
      <button class="sec" onclick="act('self-restart')">♻️ 重啟主機</button>
      <button class="sec" onclick="act('clear')">🧹 清日誌</button>
    </div>
  </div>
  <div id="metrics" class="metrics"></div>
</div>

<div class="grid">
  <div class="svc">
    <h3>🤖 Discord Bot <span id="b-bot" class="badge">讀取中</span></h3>
    <div id="m-bot" class="meta">載入中...</div>
    <div style="margin-top:8px;display:flex;gap:6px">
      <button class="sm" onclick="act('restart')">重啟 Bot</button>
      <button class="sm warn" onclick="act('fix-voice')">補裝語音</button>
    </div>
  </div>
  <div class="svc">
    <h3>🔌 MCP Server <span id="b-mcp" class="badge">讀取中</span></h3>
    <div id="m-mcp" class="meta">載入中...</div>
    <div style="margin-top:8px;display:flex;gap:6px">
      <button class="sm" onclick="act('restart-mcp')">單獨重啟 MCP</button>
    </div>
  </div>
  <div class="svc">
    <h3>🌐 HTTPS Tunnel <span id="b-tun" class="badge">讀取中</span></h3>
    <div id="m-tun" class="meta">載入中...</div>
    <div id="tun-url" class="urlbox" style="display:none"></div>
    <div style="margin-top:8px;display:flex;gap:6px">
      <button class="sm" onclick="act('restart-tunnel')">重啟 Tunnel</button>
      <button class="sm sec" id="btn-copy-mcp" style="display:none" onclick="copyMcp()">複製 MCP 網址</button>
    </div>
  </div>
</div>

<div class="card">
  <div class="tabs">
    <button class="tab active" onclick="setTab('all',this)">全部</button>
    <button class="tab" onclick="setTab('bot',this)">Bot</button>
    <button class="tab" onclick="setTab('mcp',this)">MCP</button>
    <button class="tab" onclick="setTab('tunnel',this)">Tunnel</button>
    <input id="q" class="search" placeholder="篩選日誌關鍵字..." oninput="renderLogs()">
  </div>
  <pre id="log">等待日誌...</pre>
</div>
</div><script>
let curTab='all', lastLogs=[], curMcpUrl='';
function fmtUp(s){if(!s)return'0s';const h=Math.floor(s/3600),m=Math.floor((s%3600)/60),r=s%60;return h?`${h}h ${m}m`:m?`${m}m ${r}s`:`${r}s`;}
function setBadge(id,on,txt){const el=document.getElementById(id);el.textContent=txt||(on?'🟢 運行中':'⚪ 已停止');el.className='badge'+(on?' on':'');}
function setTab(t,btn){curTab=t;document.querySelectorAll('.tab').forEach(b=>b.classList.remove('active'));btn.classList.add('active');renderLogs();}
function renderLogs(){
  const q=(document.getElementById('q').value||'').toLowerCase();
  const filtered=lastLogs.filter(l=>{
    if(curTab==='mcp'&&!l.includes('[MCP]'))return false;
    if(curTab==='tunnel'&&!l.includes('[TUNNEL]'))return false;
    if(curTab==='bot'&&(l.includes('[MCP]')||l.includes('[TUNNEL]')))return false;
    if(q&&!l.toLowerCase().includes(q))return false;
    return true;
  });
  const el=document.getElementById('log');
  const atBot=el.scrollHeight-el.scrollTop-el.clientHeight<50;
  el.textContent=filtered.join('\\n')||'尚無符合日誌';
  if(atBot)el.scrollTop=el.scrollHeight;
}
function copyMcp(){if(!curMcpUrl)return;navigator.clipboard?.writeText(curMcpUrl);alert('已複製：'+curMcpUrl);}
async function poll(){
  try{
    const r=await fetch('/api/status');const d=await r.json();
    const sha=d.deployed_sha?`GitHub: ${d.deployed_sha}`:'本機版本';
    const ad=d.auto_deploy?'自動部署: 開':'自動部署: 關';
    const busy=d.busy_task?` · 執行中: ${d.busy_task}`:'';
    document.getElementById('info').textContent=`${sha} · ${ad} · API v${d.api_version}${busy}`;
    const s=d.system||{};
    const pills=[];
    if(s.mem_total_mb)pills.push(`🧠 RAM ${s.mem_used_mb}/${s.mem_total_mb} MB (${s.mem_percent}%)`);
    if(s.disk_total_gb)pills.push(`💾 磁碟剩餘 ${s.disk_free_gb} GB`);
    if(s.load_1m!==undefined)pills.push(`⚡ 負載 ${s.load_1m}`);
    if(s.battery_pct!==undefined)pills.push(`🔋 電量 ${s.battery_pct}%${s.battery_temp?` (${s.battery_temp}°C)`:''}`);
    document.getElementById('metrics').innerHTML=pills.map(p=>`<span class="pill">${p}</span>`).join('');

    setBadge('b-bot',d.running);
    document.getElementById('m-bot').textContent=`腳本: ${d.entry} · 運行: ${fmtUp(d.uptime)} · 重啟: ${d.restarts} 次 · ${d.voice_ready?'語音就緒':'未裝davey'}`;

    setBadge('b-mcp',d.mcp_running);
    document.getElementById('m-mcp').textContent=`埠號: 127.0.0.1:8765 · 運行: ${fmtUp(d.mcp_uptime)} · 重啟: ${d.mcp_restarts||0} 次`;

    setBadge('b-tun',d.tunnel_running,d.tunnel_running?`🟢 ${d.tunnel_mode}`:'⚪ 未啟動');
    document.getElementById('m-tun').textContent=`模式: ${d.tunnel_mode||'off'} · 運行: ${fmtUp(d.tunnel_uptime)}`;
    curMcpUrl=d.mcp_url||'';
    const ubox=document.getElementById('tun-url');
    const cbtn=document.getElementById('btn-copy-mcp');
    if(curMcpUrl){ubox.style.display='block';ubox.textContent=curMcpUrl;cbtn.style.display='inline-block';}
    else{ubox.style.display='none';cbtn.style.display='none';}

    lastLogs=d.logs||[];
    renderLogs();
  }catch(e){}
}
async function act(a){await fetch('/api/'+a,{method:'POST'});setTimeout(poll,500);}
poll();setInterval(poll,2500);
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
            now = time.time()
            with proc_lock:
                running = bot_proc is not None and bot_proc.poll() is None
                mcp_running = mcp_proc is not None and mcp_proc.poll() is None
                tunnel_running = tunnel_proc is not None and tunnel_proc.poll() is None
                up = int(now - started_at) if (running and started_at) else 0
                mcp_up = int(now - mcp_started_at) if (mcp_running and mcp_started_at) else 0
                tun_up = int(now - tunnel_started_at) if (tunnel_running and tunnel_started_at) else 0
                cur_pub = public_tunnel_url
                cur_mode = tunnel_mode
            with log_lock:
                cur_logs = list(logs)
            with task_lock:
                cur_task = busy_task
            self._send_json(200, {
                "running": running,
                "mcp_running": mcp_running,
                "tunnel_running": tunnel_running,
                "tunnel_mode": cur_mode,
                "public_url": cur_pub,
                "mcp_url": f"{cur_pub.rstrip('/')}/mcp" if cur_pub else "",
                "entry": ENTRY_SCRIPT,
                "uptime": up,
                "mcp_uptime": mcp_up,
                "tunnel_uptime": tun_up,
                "restarts": restart_count,
                "mcp_restarts": mcp_restart_count,
                "tunnel_restarts": tunnel_restart_count,
                "voice_ready": is_voice_ready(),
                "busy_task": cur_task,
                "auto_deploy": auto_deploy_enabled,
                "deployed_sha": deployed_sha[:7] if deployed_sha else "",
                "last_check": last_github_check,
                "api_version": 5,
                "system": get_system_metrics(),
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
        elif self.path == "/api/restart-mcp":
            restart_mcp_request()
            self._send_json(200, {"ok": True, "message": "正在重啟 MCP Server"})
        elif self.path == "/api/restart-tunnel":
            restart_tunnel_request()
            self._send_json(200, {"ok": True, "message": "正在重啟 HTTPS Tunnel"})
        elif self.path == "/api/self-restart":
            self._send_json(200, {"ok": True, "message": "主機將在 1 秒後重啟"})
            def _do_exec():
                time.sleep(1.0)
                _self_restart()
            threading.Thread(target=_do_exec, daemon=True).start()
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
    """若 .env 已設定 MCP_API_KEY 且 mcp_server/server.py 存在，自動隨主機常駐 MCP Server。"""
    global mcp_proc, mcp_started_at, mcp_restart_count
    mcp_entry = ROOT_DIR / "mcp_server" / "server.py"
    consecutive_failures = 0
    while True:
        enabled = _read_env_value("MCP_ENABLED").lower() not in {"0", "false", "no", "off"}
        api_key = _read_env_value("MCP_API_KEY")
        if not want_running or not enabled or not api_key or not mcp_entry.exists():
            consecutive_failures = 0
            time.sleep(2)
            continue

        add_log("[MCP] 啟動 MCP Server：python mcp_server/server.py")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        launch_ts = time.time()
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
            add_log(f"[MCP] 啟動失敗：{exc}")
            consecutive_failures += 1
            time.sleep(_compute_backoff(consecutive_failures))
            continue

        with proc_lock:
            mcp_proc = p
            mcp_started_at = launch_ts

        assert p.stdout is not None
        for line in p.stdout:
            add_log(f"[MCP] {line}")

        code = p.wait()
        ran_for = time.time() - launch_ts
        add_log(f"[MCP] MCP Server 已結束（exit code={code}，運行 {int(ran_for)}s）")
        if ran_for >= 60:
            consecutive_failures = 0
        else:
            consecutive_failures += 1
        if want_running and AUTO_RESTART:
            mcp_restart_count += 1
            time.sleep(_compute_backoff(consecutive_failures))


_NGROK_RE = re.compile(r"https://[a-zA-Z0-9.-]+\.ngrok(?:-free)?\.(?:app|dev|io)")


def _ngrok_missing_reason() -> str:
    """ngrok 固定網址缺的 .env 變數；齊全回空字串。"""
    missing = []
    if not _read_env_value("NGROK_AUTHTOKEN"):
        missing.append("NGROK_AUTHTOKEN")
    if not _read_env_value("NGROK_DOMAIN"):
        missing.append("NGROK_DOMAIN")
    return "、".join(missing)


def _probe_fixed_tunnel(domain: str, timeout: float = 3.0) -> bool:
    """探測 ngrok 固定網址是否已通（bot 可能已先開同一條），通了就不雙開。"""
    if not domain:
        return False
    try:
        req = urllib.request.Request(
            f"https://{domain}/health",
            headers={"ngrok-skip-browser-warning": "true", "User-Agent": "dcbot-host-tunnel-probe"},
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _ensure_ngrok_runner_ready() -> tuple[str | None, str | None]:
    """確保 Termux 具備 ngrok 執行檔與 proot-distro (alpine)，避開 Android linker 報 e_type: 2。"""
    ngrok_path = Path(shutil.which("ngrok") or (Path.home() / ".local" / "bin" / "ngrok"))
    if not ngrok_path.exists():
        try:
            add_log("[TUNNEL] 正在下載 ngrok (linux-arm64)...")
            ngrok_path.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [
                    "bash",
                    "-lc",
                    f"curl -fsSL https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-arm64.tgz | tar -xz -C '{ngrok_path.parent}' && chmod +x '{ngrok_path}'",
                ],
                check=True,
                timeout=60,
            )
        except Exception as exc:
            add_log(f"[TUNNEL] ❌ 下載 ngrok 失敗：{exc}")
            return None, None

    pd = shutil.which("proot-distro")
    if pd is None and shutil.which("pkg") is not None:
        add_log("[TUNNEL] 正在安裝 proot-distro（輕量 Linux 容器執行 ngrok）...")
        try:
            subprocess.run(["pkg", "install", "-y", "proot-distro"], capture_output=True, text=True, timeout=120)
            pd = shutil.which("proot-distro")
        except Exception as exc:
            add_log(f"[TUNNEL] ❌ 安裝 proot-distro 失敗：{exc}")
            return str(ngrok_path), None

    if pd:
        probe = subprocess.run([pd, "login", "alpine", "--", "true"], capture_output=True, text=True, timeout=20)
        if probe.returncode != 0:
            add_log("[TUNNEL] 正在安裝 3MB Alpine 容器（一次性，約 10 秒）...")
            r = subprocess.run([pd, "install", "alpine"], capture_output=True, text=True, timeout=180)
            if r.returncode == 0:
                add_log("[TUNNEL] ✅ Alpine 容器安裝完成！")
            else:
                tail = (r.stderr or r.stdout or "").strip().splitlines()[-3:]
                add_log(f"[TUNNEL] ❌ Alpine 安裝失敗（rc={r.returncode}）：{' | '.join(tail)}")
                return str(ngrok_path), None
    return str(ngrok_path), pd


def _build_ngrok_cmd(
    ngrok_path: str,
    pd: str | None,
    ngrok_domain: str,
    mcp_port: str,
    ngrok_token: str = "",
) -> list[str]:
    if pd:
        home_dir = str(Path.home())
        # 透過 --bind 把 Termux $HOME 掛載到 Alpine /hosthome，共用網路直接轉發 127.0.0.1:<mcp_port>
        rel = ngrok_path.replace(home_dir, "/hosthome", 1) if ngrok_path.startswith(home_dir) else ngrok_path
        inner = [rel, "http", "--log=stdout", f"--url=https://{ngrok_domain}", mcp_port]
        if ngrok_token:
            inner = ["/usr/bin/env", f"NGROK_AUTHTOKEN={ngrok_token}"] + inner
        return [
            pd,
            "login",
            "alpine",
            "--bind",
            f"{home_dir}:/hosthome",
            "--",
            *inner,
        ]
    return [ngrok_path, "http", "--log=stdout", f"--url=https://{ngrok_domain}", mcp_port]


def _detect_tunnel_command() -> tuple[str, list[str], str]:
    """依 .env 決定 Tunnel：只用 ngrok 固定網址（需 NGROK_AUTHTOKEN+NGROK_DOMAIN），
    缺任一不開 tunnel。回傳 (mode, argv, known_public_url)。"""
    mcp_port = _read_env_value("MCP_PORT") or "8765"
    ngrok_token = _read_env_value("NGROK_AUTHTOKEN")
    ngrok_domain = _read_env_value("NGROK_DOMAIN")

    if ngrok_token and ngrok_domain:
        ngrok_bin = shutil.which("ngrok") or str(Path.home() / ".local" / "bin" / "ngrok")
        pd = shutil.which("proot-distro")
        cmd = _build_ngrok_cmd(ngrok_bin, pd, ngrok_domain, mcp_port)
        return "ngrok", cmd, f"https://{ngrok_domain}"

    return "off", [], ""


def tunnel_supervisor_loop():
    """自動守護公開 HTTPS Tunnel：只用 ngrok 固定網址，缺 token/網域不開 tunnel。

    防雙開：啟動前探測固定網址 /health，bot 已先開同一條就沿用監看、不再 spawn；
    bot 端同樣會探測 host 已開的 tunnel 後沿用，兩邊只會有一條 ngrok。
    """
    global tunnel_proc, tunnel_started_at, tunnel_restart_count, public_tunnel_url, tunnel_mode
    consecutive_failures = 0
    last_missing_logged = ""
    tunnel_log_path = SYNC_SRC_DIR / "tunnel.log"
    while True:
        enabled = _read_env_value("TUNNEL_ENABLED").lower() not in {"0", "false", "no", "off"}
        api_key = _read_env_value("MCP_API_KEY")
        if not want_running or not enabled or not api_key:
            tunnel_mode = "off"
            consecutive_failures = 0
            time.sleep(3)
            continue

        # 防雙開：固定網址已通（bot 先開的）就沿用監看，不 spawn 第二條
        ngrok_domain = _read_env_value("NGROK_DOMAIN")
        if not _ngrok_missing_reason() and _probe_fixed_tunnel(ngrok_domain):
            if tunnel_mode != "ngrok-external":
                add_log(f"[TUNNEL] ngrok 固定網址已由外部（bot）開啟，沿用不雙開：https://{ngrok_domain}/mcp")
            tunnel_mode = "ngrok-external"
            public_tunnel_url = f"https://{ngrok_domain}"
            consecutive_failures = 0
            time.sleep(15)
            continue

        mode, cmd, known_url = _detect_tunnel_command()
        if mode == "off" or not cmd:
            missing = _ngrok_missing_reason()
            if missing and missing != last_missing_logged:
                add_log(f"[TUNNEL] 未設定 {missing}，無法啟動 ngrok 固定網址 tunnel，不開 tunnel；請在 .env 補上。")
                last_missing_logged = missing
            tunnel_mode = "off"
            time.sleep(10)
            continue
        last_missing_logged = ""

        tunnel_mode = mode
        if known_url:
            public_tunnel_url = known_url
            try:
                if SYNC_SRC_DIR.exists():
                    tunnel_log_path.write_text(f"{known_url}\n", encoding="utf-8")
            except Exception:
                pass
        if mode == "ngrok":
            ngrok_path, pd = _ensure_ngrok_runner_ready()
            if not ngrok_path:
                consecutive_failures += 1
                time.sleep(_compute_backoff(consecutive_failures))
                continue
            mcp_port = _read_env_value("MCP_PORT") or "8765"
            ngrok_token_val = _read_env_value("NGROK_AUTHTOKEN")
            cmd = _build_ngrok_cmd(ngrok_path, pd, ngrok_domain, mcp_port, ngrok_token_val)
        add_log(f"[TUNNEL] 啟動 HTTPS Tunnel（模式：{mode}）...")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["MCP_PORT"] = _read_env_value("MCP_PORT") or "8765"
        ngrok_token = _read_env_value("NGROK_AUTHTOKEN")
        if ngrok_token:
            env["NGROK_AUTHTOKEN"] = ngrok_token
        if ngrok_domain:
            env["NGROK_DOMAIN"] = ngrok_domain
        launch_ts = time.time()
        try:
            p = subprocess.Popen(
                cmd,
                cwd=str(ROOT_DIR),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
        except Exception as exc:
            add_log(f"[TUNNEL] 啟動失敗：{exc}")
            consecutive_failures += 1
            time.sleep(_compute_backoff(consecutive_failures))
            continue

        with proc_lock:
            tunnel_proc = p
            tunnel_started_at = launch_ts

        assert p.stdout is not None
        for line in p.stdout:
            m_ng = _NGROK_RE.search(line)
            found = m_ng.group(0) if m_ng else ""
            if found and found != public_tunnel_url:
                public_tunnel_url = found
                add_log(f"[TUNNEL] 🌐 公開網址就緒：{found}/mcp")
                try:
                    if SYNC_SRC_DIR.exists():
                        tunnel_log_path.write_text(f"{found}\n", encoding="utf-8")
                except Exception:
                    pass
            elif "ERR" in line or "error" in line.lower() or "started tunnel" in line.lower():
                add_log(f"[TUNNEL] {line}")

        code = p.wait()
        ran_for = time.time() - launch_ts
        add_log(f"[TUNNEL] Tunnel 已結束（exit code={code}，運行 {int(ran_for)}s）")
        if ran_for >= 60:
            consecutive_failures = 0
        else:
            consecutive_failures += 1
        if want_running and AUTO_RESTART:
            tunnel_restart_count += 1
            time.sleep(_compute_backoff(consecutive_failures))


def main():
    load_host_config()
    signal.signal(signal.SIGINT, lambda *_: (stop_bot_proc(), sys.exit(0)))
    threading.Thread(target=supervisor_loop, daemon=True).start()
    threading.Thread(target=mcp_supervisor_loop, daemon=True).start()
    threading.Thread(target=tunnel_supervisor_loop, daemon=True).start()
    threading.Thread(target=auto_deploy_loop, daemon=True).start()
    ips = get_local_ips()
    add_log(f"☁️ 手機雲端主機控制台已啟動：http://{ips[0] if ips else '127.0.0.1'}:{PORT}（自動部署：{'開' if auto_deploy_enabled else '關'}）")
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.serve_forever()


if __name__ == "__main__":
    main()
