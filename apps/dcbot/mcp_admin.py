"""MCP 設定面板（/mcp）：產生 MCP_API_KEY、啟動 ngrok 固定網址 Tunnel 取得 URL。

僅管理員可用、回覆一律 ephemeral。KEY 只顯示給操作者本人，不寫入日誌明文。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import platform
import shutil
import tarfile
import tempfile
import threading
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import discord

from config import ROOT_DIR
from mcp_tutorial import send_mcp_tutorial_ephemeral

logger = logging.getLogger(__name__)

MCP_PORT = int(os.getenv("MCP_PORT", "8765") or "8765")

# Tunnel 網址狀態（上次網址／已通知網址）持久化，與 mcp_keys 同模式：
# Supabase 優先（需先建表）、不可用時退回本機 .cache/mcp_tunnel_state.json。
#     CREATE TABLE IF NOT EXISTS mcp_tunnel_state (
#         id int PRIMARY KEY,
#         url text NOT NULL DEFAULT '',
#         notified_url text NOT NULL DEFAULT '',
#         updated_at timestamptz NOT NULL DEFAULT now()
#     );
MCP_TUNNEL_STATE_TABLE = "mcp_tunnel_state"
DEFAULT_TUNNEL_STATE_PATH = ROOT_DIR / ".cache" / "mcp_tunnel_state.json"
# 短時間連續重啟只通知最新網址的等待秒數
TUNNEL_URL_NOTIFY_DEBOUNCE_SECONDS = 30.0

# ngrok 設定：網域存 .cache/mcp_tunnel_config.json（舊設定檔的 kind 欄位忽略），
# authtoken 主要讀環境變數 NGROK_AUTHTOKEN（主機 .env），.cache 檔案為備援，
# 網域可用環境變數 NGROK_DOMAIN 覆寫。token 不進版控、不寫 log、不回顯完整。
TUNNEL_KIND_NGROK = "ngrok"
DEFAULT_TUNNEL_CONFIG_PATH = ROOT_DIR / ".cache" / "mcp_tunnel_config.json"
DEFAULT_NGROK_TOKEN_PATH = ROOT_DIR / ".cache" / "ngrok_authtoken"
DEFAULT_NGROK_BIN_PATH = ROOT_DIR / ".cache" / "bin" / "ngrok"
_NGROK_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", re.IGNORECASE)
# ngrok 官方下載（equinox）：Termux 無 ngrok 套件，官方 linux arm64 binary 可直接跑
_NGROK_DOWNLOADS = {
    "aarch64": "https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-arm64.tgz",
    "arm64": "https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-arm64.tgz",
    "armv7l": "https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-arm.tgz",
    "x86_64": "https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-amd64.tgz",
    "amd64": "https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-amd64.tgz",
}


def normalize_ngrok_domain(raw: str) -> str:
    """接受 domain 或 https://domain[/path]，回純 domain；不合法回空字串。"""
    text = (raw or "").strip().lower()
    text = re.sub(r"^https?://", "", text).split("/")[0].split(":")[0].strip()
    return text if _NGROK_DOMAIN_RE.match(text) else ""


class TunnelConfigStore:
    """ngrok 網域（非秘密）＋ authtoken（秘密，0600 檔案）。舊設定檔 kind 欄位忽略。"""

    def __init__(self, *, config_path: Path | None = None, token_path: Path | None = None) -> None:
        self.config_path = Path(config_path) if config_path else DEFAULT_TUNNEL_CONFIG_PATH
        self.token_path = Path(token_path) if token_path else DEFAULT_NGROK_TOKEN_PATH
        self._lock = threading.RLock()

    def _load(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def _save(self, data: dict[str, Any]) -> None:
        with self._lock:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.config_path)

    def ngrok_missing_reason(self) -> str:
        """ngrok 無法啟動的原因（缺 token／網域）；齊全回空字串。"""
        missing = []
        if not self.ngrok_token():
            missing.append("NGROK_AUTHTOKEN")
        if not self.ngrok_domain:
            missing.append("NGROK_DOMAIN")
        return "、".join(missing)

    @property
    def ngrok_domain(self) -> str:
        return normalize_ngrok_domain(os.getenv("NGROK_DOMAIN", "")) or normalize_ngrok_domain(
            str(self._load().get("ngrok_domain") or ""))

    def set_ngrok_domain(self, domain: str) -> str:
        normalized = normalize_ngrok_domain(domain)
        if not normalized:
            raise ValueError("ngrok 網域格式不正確（例：xxx.ngrok-free.dev）")
        data = self._load(); data["ngrok_domain"] = normalized; self._save(data)
        return normalized

    def ngrok_token(self) -> str:
        env = (os.getenv("NGROK_AUTHTOKEN") or "").strip()
        if env:
            return env
        try:
            return self.token_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def save_ngrok_token(self, token: str) -> None:
        token = (token or "").strip()
        if len(token) < 10 or any(c.isspace() for c in token):
            raise ValueError("authtoken 格式看起來不正確，請從 ngrok dashboard 複製完整 token。")
        with self._lock:
            self.token_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self.token_path.parent), prefix=".ngrok.", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(token + "\n")
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
                os.replace(tmp, self.token_path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise


default_tunnel_config = TunnelConfigStore()


# ---------- 純邏輯（可單元測試） ----------

def generate_mcp_key() -> str:
    """與 apps/mcp_server/server.py --generate-key 相同格式。"""
    return secrets.token_urlsafe(32)


def is_mcp_admin(user_id: int | str, admin_notify_user_id: str, *, guild_administrator: bool = False, is_bot_owner: bool = False) -> bool:
    if is_bot_owner or guild_administrator:
        return True
    admin_id = (admin_notify_user_id or "").strip()
    return bool(admin_id) and str(user_id) == admin_id


def candidate_env_paths() -> list[Path]:
    here = Path(__file__).resolve().parent          # apps/dcbot（手機上為 ~/DCBot）
    paths = [Path.cwd() / ".env", here / ".env", here.parent.parent / ".env"]
    seen: list[Path] = []
    for p in paths:
        rp = p.resolve() if p.parent.exists() else p
        if rp not in seen:
            seen.append(rp)
    return seen


def read_env_value(env_path: Path, key: str) -> str:
    if not env_path.exists():
        return ""
    try:
        for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def find_env_path() -> Path:
    """優先用已含 MCP_API_KEY 的 .env，其次既有檔案，都沒有則建在 cwd。"""
    candidates = candidate_env_paths()
    for p in candidates:
        if p.exists() and read_env_value(p, "MCP_API_KEY"):
            return p
    for p in candidates:
        if p.exists():
            return p
    return candidates[0]


def upsert_env_values(env_path: Path, values: dict[str, str]) -> None:
    """更新/新增指定 key，保留其他行與註解；原子寫入。"""
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    remaining = dict(values)
    out: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        replaced = False
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in remaining:
                out.append(f"{k}={remaining.pop(k)}")
                replaced = True
        if not replaced:
            out.append(raw)
    for k, v in remaining.items():
        out.append(f"{k}={v}")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(env_path.parent), prefix=".env.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(out).rstrip("\n") + "\n")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, env_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def mask_key(key: str) -> str:
    return f"••••{key[-4:]}" if len(key) >= 4 else "••••"


def check_mcp_health(port: int = MCP_PORT, timeout: float = 2.0) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/health", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


# ---------- Tunnel 網址變更通知 ----------

class TunnelUrlStateStore:
    """記錄上次 tunnel 網址與已通知網址，避免重複通知／重啟洗版。"""

    def __init__(self, *, path: Path | None = DEFAULT_TUNNEL_STATE_PATH, supabase=None) -> None:
        self.path = Path(path) if path is not None else None
        self._supabase = supabase
        self._lock = threading.RLock()

    def set_supabase(self, supabase) -> None:
        with self._lock:
            self._supabase = supabase

    def _load_file(self) -> dict[str, str]:
        if self.path is None or not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def _save_file(self, data: dict[str, str]) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def load(self) -> dict[str, str]:
        """回 {"url": 上次網址, "notified_url": 已通知網址}，無紀錄回空字串。"""
        if self._supabase is not None:
            try:
                resp = (
                    self._supabase.table(MCP_TUNNEL_STATE_TABLE)
                    .select("*").eq("id", 1).limit(1).execute()
                )
                rows = getattr(resp, "data", None) or []
                if rows:
                    return {
                        "url": str(rows[0].get("url") or ""),
                        "notified_url": str(rows[0].get("notified_url") or ""),
                    }
            except Exception as exc:
                logger.warning("Tunnel 網址狀態讀取 Supabase 失敗（改讀本機）：%s", type(exc).__name__)
        with self._lock:
            data = self._load_file()
        return {
            "url": str(data.get("url") or ""),
            "notified_url": str(data.get("notified_url") or ""),
        }

    def save(self, *, url: str, notified_url: str) -> None:
        record = {
            "id": 1,
            "url": url or "",
            "notified_url": notified_url or "",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self._save_file({"url": record["url"], "notified_url": record["notified_url"]})
            if self._supabase is not None:
                try:
                    self._supabase.table(MCP_TUNNEL_STATE_TABLE).upsert(record).execute()
                except Exception as exc:
                    logger.warning("Tunnel 網址狀態寫入 Supabase 失敗（已存本機）：%s", type(exc).__name__)


def format_tunnel_url_change_dm(new_url: str) -> str:
    return (
        "🔌 MCP 網址已更新\n"
        "Tunnel 網址已變更，舊網址已失效。\n\n"
        f"新 MCP URL：\n```\n{new_url.rstrip('/')}/mcp\n```\n"
        "請把 ChatGPT／Gemini／Claude 連接器裡的舊網址換成上面這個；"
        "你的 KEY 不用換，授權時輸入原本那組即可。"
    )


class TunnelUrlNotifier:
    """網址變更時私訊所有領過 MCP KEY 的使用者。

    - 首次啟動（無舊紀錄）不通知：沒有舊連接器要更新，管理員在面板就看得到，
      只記錄網址並標記已通知，避免一上線就洗版。
    - 同一網址只通知一次（notified_url 記錄）。
    - debounce：短時間連續重啟取消前一個待發，只發最新網址；
      發送前若該網址已不是目前 tunnel 網址（又重啟／已停止）直接跳過。
    - 私訊失敗（關閉私訊等）逐人跳過不中斷，最後 log 成功／失敗人數，
      並照樣標記已通知，避免每次重啟重發給同一批人。
    """

    def __init__(
        self,
        bot: Any,
        *,
        state_store: TunnelUrlStateStore | None = None,
        key_store: Any = None,
        debounce_seconds: float = TUNNEL_URL_NOTIFY_DEBOUNCE_SECONDS,
        is_current: Callable[[str], bool] | None = None,
    ) -> None:
        self.bot = bot
        self.state_store = state_store if state_store is not None else TunnelUrlStateStore()
        self._key_store = key_store
        self.debounce_seconds = max(0.0, float(debounce_seconds))
        self.is_current = is_current
        self._pending_task: asyncio.Task | None = None

    @property
    def key_store(self):
        if self._key_store is None:
            from mcp_keys import default_mcp_key_store

            self._key_store = default_mcp_key_store
        return self._key_store

    def schedule(self, url: str) -> None:
        """tunnel 取得新網址時呼叫（同步、非阻塞）；debounce 後才真的通知。"""
        url = (url or "").rstrip("/")
        if not url:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("Tunnel 網址變更通知無事件迴圈，略過")
            return
        if self._pending_task is not None and not self._pending_task.done():
            self._pending_task.cancel()
        self._pending_task = loop.create_task(self._debounced(url))

    async def _debounced(self, url: str) -> None:
        try:
            if self.debounce_seconds > 0:
                await asyncio.sleep(self.debounce_seconds)
        except asyncio.CancelledError:
            return  # 有更新的網址接手
        try:
            await self.notify_now(url)
        except Exception:
            logger.exception("Tunnel 網址變更通知失敗")

    async def notify_now(self, url: str) -> dict[str, Any]:
        """立即檢查並通知；回統計 dict（skipped 時 sent/failed 為 0）。"""
        url = (url or "").rstrip("/")
        result: dict[str, Any] = {"url": url, "skipped": "", "sent": 0, "failed": 0}
        if not url:
            result["skipped"] = "empty_url"
            return result
        if self.is_current is not None and not self.is_current(url):
            result["skipped"] = "not_current"
            logger.info("Tunnel 網址已非目前網址，略過變更通知")
            return result
        state = await asyncio.to_thread(self.state_store.load)
        if url == state["notified_url"]:
            result["skipped"] = "already_notified"
            return result
        if not state["url"] and not state["notified_url"]:
            # 首次啟動：只記錄不通知
            await asyncio.to_thread(self.state_store.save, url=url, notified_url=url)
            result["skipped"] = "first_run"
            logger.info("Tunnel 首次記錄網址，不發變更通知")
            return result

        user_ids = await asyncio.to_thread(self.key_store.list_user_ids)
        text = format_tunnel_url_change_dm(url)
        sent = failed = 0
        for uid in user_ids:
            try:
                user = self.bot.get_user(int(uid)) or await self.bot.fetch_user(int(uid))
                await user.send(text)
                sent += 1
            except Exception as exc:
                failed += 1
                logger.info(
                    "MCP 網址變更私訊失敗（user_id=%s）：%s", uid, type(exc).__name__
                )
        await asyncio.to_thread(self.state_store.save, url=url, notified_url=url)
        result.update(sent=sent, failed=failed)
        logger.info(
            "MCP 網址變更通知完成：成功 %d 人、失敗 %d 人（共 %d 位 KEY 使用者）",
            sent, failed, len(user_ids),
        )
        return result


def ensure_ngrok_binary(bin_path: Path | None = None) -> Path:
    """找 ngrok binary：PATH → .cache/bin/ngrok → 自動下載官方版（Termux 無套件）。"""
    found = shutil.which("ngrok")
    if found:
        return Path(found)
    target = Path(bin_path) if bin_path else DEFAULT_NGROK_BIN_PATH
    if target.exists() and os.access(target, os.X_OK):
        return target
    url = _NGROK_DOWNLOADS.get(platform.machine().lower())
    if not url:
        raise RuntimeError(f"不支援的 CPU 架構 {platform.machine()}，請手動安裝 ngrok 後再試。")
    target.parent.mkdir(parents=True, exist_ok=True)
    archive = target.parent / "ngrok.tgz"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "dcbot-ngrok-setup"})
        with urllib.request.urlopen(req, timeout=60) as resp, open(archive, "wb") as fh:
            shutil.copyfileobj(resp, fh)
        with tarfile.open(archive, "r:gz") as tar:
            member = next((m for m in tar.getmembers() if Path(m.name).name == "ngrok" and m.isfile()), None)
            if member is None:
                raise RuntimeError("ngrok 下載檔內容異常，未找到 binary。")
            src = tar.extractfile(member)
            if src is None:
                raise RuntimeError("ngrok 下載檔內容異常，無法解壓。")
            with open(target, "wb") as fh:
                shutil.copyfileobj(src, fh)
        os.chmod(target, 0o755)
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"ngrok 自動下載失敗（{type(exc).__name__}），請檢查主機網路後再試。") from exc
    finally:
        try:
            archive.unlink()
        except OSError:
            pass
    logger.info("ngrok binary 已就緒（自動下載官方版）")
    return target


class NgrokTunnelManager:
    """ngrok 固定網域 tunnel：網址永遠 https://<NGROK_DOMAIN>，重開不變。"""

    kind = TUNNEL_KIND_NGROK

    def __init__(self, port: int = MCP_PORT, *, config: TunnelConfigStore | None = None) -> None:
        self.port = port
        self.config = config or default_tunnel_config
        self.proc: asyncio.subprocess.Process | None = None
        self.url: str | None = None
        self._drain_task: asyncio.Task | None = None
        self.on_url: Callable[[str], None] | None = None
        self.last_error: str = ""

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    @property
    def fixed_url(self) -> str | None:
        domain = self.config.ngrok_domain
        return f"https://{domain}" if domain else None

    async def start(self, timeout: float = 60.0) -> str:
        if self.running and self.url:
            return self.url
        token = self.config.ngrok_token()
        domain = self.config.ngrok_domain
        if not token:
            raise RuntimeError("尚未設定 ngrok authtoken：請在主機 .env 加 NGROK_AUTHTOKEN=<token> 後重啟機器人。")
        if not domain:
            raise RuntimeError("尚未設定 ngrok 固定網域：請在主機 .env 加 NGROK_DOMAIN=<固定網域> 後重啟機器人。")
        exe = await asyncio.to_thread(ensure_ngrok_binary)
        env = {**os.environ, "NGROK_AUTHTOKEN": token}  # token 走 env，不進 argv/ps
        self.proc = await asyncio.create_subprocess_exec(
            str(exe), "http", f"--url=https://{domain}", str(self.port),
            "--log=stdout", "--log-format=logfmt",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env,
        )
        assert self.proc.stdout is not None
        found: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        errors: list[str] = []

        async def drain() -> None:
            assert self.proc is not None and self.proc.stdout is not None
            async for raw in self.proc.stdout:
                line = raw.decode("utf-8", "replace")
                if token in line:  # 保險：任何輸出都不留 token
                    line = line.replace(token, "••••")
                if not found.done() and ("started tunnel" in line or domain in line and "url=" in line):
                    found.set_result(f"https://{domain}")
                elif "ERR_NGROK" in line or "error" in line.lower():
                    errors.append(line.strip()[:200])
            if not found.done():
                detail = errors[-1] if errors else "ngrok 已結束，未建立 tunnel，請看主機日誌。"
                found.set_exception(RuntimeError(f"ngrok 啟動失敗：{detail}"))
            self.url = None

        self._drain_task = asyncio.create_task(drain())
        try:
            self.url = await asyncio.wait_for(found, timeout=timeout)
        except BaseException as exc:
            self.last_error = str(exc)
            await self.stop()
            raise
        self.last_error = ""
        logger.info("MCP ngrok 固定網址 tunnel 已啟動")
        if self.on_url is not None:
            try:
                self.on_url(self.url)
            except Exception:
                logger.exception("Tunnel 網址變更通知排程失敗（不影響 tunnel）")
        return self.url

    async def stop(self) -> None:
        if self.proc is not None and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                self.proc.kill()
        self.proc = None
        self.url = None


def probe_public_tunnel_health(base_url: str, timeout: float = 3.0) -> bool:
    """探測公開 tunnel 是否已通（host supervisor 可能已開好同一條）。

    ngrok 免費版警告頁需帶 ngrok-skip-browser-warning header，否則拿到警告頁而非 /health。
    """
    if not base_url:
        return False
    try:
        req = urllib.request.Request(
            f"{base_url.rstrip('/')}/health",
            headers={"ngrok-skip-browser-warning": "true", "User-Agent": "dcbot-tunnel-probe"},
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


class TunnelManager:
    """ngrok 固定網址 tunnel 統一介面（running/url/start/stop/on_url）。

    防雙開：host supervisor（run_host.py）會自動守護同一條 tunnel。
    bot 啟動前先探測固定網址 /health，已通就沿用外部 tunnel（external），
    不再自己 spawn 第二個 ngrok（同網域會衝突失敗）；反之 host 端也會探測。
    缺 NGROK_AUTHTOKEN／NGROK_DOMAIN 時不開 tunnel，start() 明確報錯。
    """

    kind = TUNNEL_KIND_NGROK
    effective_kind = TUNNEL_KIND_NGROK

    def __init__(self, port: int = MCP_PORT, *, config: TunnelConfigStore | None = None) -> None:
        self.config = config or default_tunnel_config
        self.ngrok = NgrokTunnelManager(port, config=self.config)
        self._on_url: Callable[[str], None] | None = None
        self.external_url: str | None = None  # host supervisor 已開好、bot 沿用的網址

    @property
    def active(self):
        return self.ngrok

    @property
    def missing_config(self) -> str:
        """缺的 ngrok 設定（NGROK_AUTHTOKEN／NGROK_DOMAIN）；齊全回空字串。"""
        return self.config.ngrok_missing_reason()

    @property
    def fixed_url(self) -> str | None:
        """ngrok 固定網址（不論是否運行中，網址本身不變）。"""
        return self.ngrok.fixed_url

    @property
    def running(self) -> bool:
        return bool(self.external_url) or self.ngrok.running

    @property
    def url(self) -> str | None:
        if self.ngrok.running and self.ngrok.url:
            return self.ngrok.url
        return self.external_url

    @property
    def display_url(self) -> str | None:
        """面板／狀態顯示用：運行中網址優先，否則 ngrok 固定網址。"""
        return self.url or self.fixed_url

    @property
    def on_url(self) -> Callable[[str], None] | None:
        return self._on_url

    @on_url.setter
    def on_url(self, callback: Callable[[str], None] | None) -> None:
        self._on_url = callback
        self.ngrok.on_url = callback

    def _fire_on_url(self, url: str) -> None:
        if self._on_url is not None:
            try:
                self._on_url(url)
            except Exception:
                logger.exception("Tunnel 網址變更通知排程失敗（不影響 tunnel）")

    async def start(self, timeout: float = 60.0) -> str:
        if self.running and self.url:
            return self.url
        missing = self.missing_config
        if missing:
            raise RuntimeError(
                f"未設定 {missing}，無法啟動 ngrok 固定網址 tunnel；"
                "請在主機 .env 補上後重啟機器人。"
            )
        fixed = self.ngrok.fixed_url
        if fixed and await asyncio.to_thread(probe_public_tunnel_health, fixed):
            # host supervisor 已開好同一條固定網址 tunnel，沿用不雙開
            self.external_url = fixed
            logger.info("偵測到 host supervisor 已開啟 ngrok 固定網址 tunnel，沿用不重複啟動")
            self._fire_on_url(fixed)
            return fixed
        try:
            return await self.ngrok.start(timeout=timeout)
        except RuntimeError:
            # 競態：host supervisor 同時啟動佔了網域，再探測一次，能通就沿用
            if fixed and await asyncio.to_thread(probe_public_tunnel_health, fixed):
                self.external_url = fixed
                logger.info("ngrok 網域已被 host supervisor 啟動，沿用外部 tunnel")
                self._fire_on_url(fixed)
                return fixed
            raise

    async def stop(self) -> None:
        # external tunnel 由 host supervisor 守護，bot 端停不掉（也會被自動重啟），
        # 只解除沿用狀態；面板文案會說明。
        self.external_url = None
        await self.ngrok.stop()



tunnel_manager = TunnelManager()

_default_tunnel_notifier: TunnelUrlNotifier | None = None


def configure_tunnel_url_notifier(bot: Any, supabase=None) -> TunnelUrlNotifier:
    """bot 啟動時註冊：之後 tunnel 每次取得新網址，自動私訊 KEY 使用者。"""
    global _default_tunnel_notifier
    state_store = TunnelUrlStateStore(supabase=supabase)
    notifier = TunnelUrlNotifier(
        bot,
        state_store=state_store,
        is_current=lambda url: tunnel_manager.running and tunnel_manager.url == url,
    )
    _default_tunnel_notifier = notifier
    tunnel_manager.on_url = notifier.schedule
    return notifier


# ---------- Discord 面板 ----------

def format_mcp_url(tunnel_url: str | None) -> str:
    """固定 MCP 網址（https://<NGROK_DOMAIN>/mcp）；無網域回空字串，不編假網址。"""
    base = (tunnel_url or "").strip().rstrip("/")
    if not base:
        return ""
    return base if base.endswith("/mcp") else f"{base}/mcp"


def build_mcp_key_issued_message(key: str, tunnel_url: str | None, missing_config: str = "") -> str:
    """領 KEY 成功訊息：KEY 與固定網址一起給，複製去連接器；缺設定明說不給假網址。"""
    lines = [
        "🔑 你的個人 MCP KEY（只顯示這次，請複製保存；OAuth 授權頁要輸入這組）：",
        f"```\n{key}\n```",
    ]
    url = format_mcp_url(tunnel_url)
    if url:
        lines.append(f"🌐 MCP 固定網址（連接器填這個，重開不變）：\n```\n{url}\n```")
    if missing_config:
        lines.append(
            f"⚠️ 主機尚未設定 {missing_config}，tunnel 無法啟動；"
            "請管理員在主機 .env 補上後重啟機器人，再到 `/mcp` 面板看固定網址。"
        )
    elif not url:
        lines.append("⚠️ 主機尚未設定 NGROK_DOMAIN，目前沒有固定網址；請管理員補上後到 `/mcp` 面板查看。")
    return "\n".join(lines)


def build_mcp_panel_embed(*, key_set: bool, key_hint: str, moodle_bound: bool, healthy: bool, tunnel_url: str | None, is_admin: bool, ngrok_token_hint: str = "", ngrok_domain: str = "", missing_config: str = "") -> discord.Embed:
    embed = discord.Embed(
        title="🔌 MCP 設定",
        description="領個人 KEY，把 Moodle／課表／查課接到 ChatGPT、Gemini、Claude。",
        color=discord.Color.blurple(),
    )
    embed.add_field(name="你的 KEY", value=f"✅ 已領取（••••{key_hint}）" if key_set else "❌ 未領取", inline=True)
    embed.add_field(name="Moodle", value="✅ 已綁定" if moodle_bound else "❌ 未綁定（用 `/moodle`）", inline=True)
    embed.add_field(name="Server", value="🟢 運行中" if healthy else "🔴 未運行", inline=True)
    if is_admin:
        token_label = f"已設定（{ngrok_token_hint}）" if ngrok_token_hint else "未設定"
        value = f"ngrok 固定網址\nngrok token：{token_label}" + (f"\n固定網域：`{ngrok_domain}`" if ngrok_domain else "")
        if missing_config:
            value += f"\n⚠️ 未設定 {missing_config}，tunnel 無法啟動；請在主機 .env 補上後重啟機器人。"
        embed.add_field(name="Tunnel（管理員）", value=value, inline=False)
    mcp_url = format_mcp_url(tunnel_url)
    if mcp_url:
        url_value = f"🌐 ngrok 固定網址（點程式碼區塊複製，連接器填這個）：\n```\n{mcp_url}\n```"
        if missing_config:
            url_value += f"\n⚠️ 未設定 {missing_config}，tunnel 目前無法啟動；請管理員在主機 .env 補上後重啟機器人。"
    elif missing_config:
        url_value = (
            f"⚠️ 主機尚未設定 {missing_config}，目前沒有固定網址、tunnel 無法啟動；"
            "請管理員在主機 .env 補上 NGROK_AUTHTOKEN／NGROK_DOMAIN 後重啟機器人。"
        )
    else:
        url_value = "⚠️ 主機尚未設定 NGROK_DOMAIN，目前沒有固定網址；請管理員補上後重啟機器人。"
    embed.add_field(name="MCP URL（固定網址）", value=url_value, inline=False)
    embed.add_field(
        name="連接步驟",
        value=(
            "1️⃣ 點「🔑 領取 KEY」並保存（只顯示一次）\n"
            "2️⃣ 在外部 AI 新增自訂 MCP，填上方 URL\n"
            "3️⃣ OAuth 授權頁輸入你的 KEY\n"
            "🎬 不會設定就點下方「教學影片」"
        ),
        inline=False,
    )
    footer = "KEY 勿分享；重新產生後舊 KEY 立即失效。網址固定不變；ngrok 免費版有瀏覽器警告頁，部分連接器可能被擋。"
    embed.set_footer(text=footer)
    return embed




class McpAdminView(discord.ui.View):
    """多人面板：所有人可領自己的 key；tunnel 開/停僅管理員（按鈕不顯示給一般使用者）。"""

    def __init__(self, owner_id: int, *, is_admin: bool = False) -> None:
        super().__init__(timeout=600)
        self.owner_id = owner_id
        self.is_admin = is_admin
        self._confirm_regen = False
        if not is_admin:
            self.remove_item(self.start_tunnel_btn)
            self.remove_item(self.stop_tunnel_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("這是你的個人 MCP 面板，僅本人可用。", ephemeral=True)
            return False
        return True

    async def _refresh(self, interaction: discord.Interaction) -> None:
        from mcp_keys import default_mcp_key_store
        from moodle_store import default_moodle_store

        healthy = await asyncio.to_thread(check_mcp_health)
        embed = build_mcp_panel_embed(
            key_set=default_mcp_key_store.has_key(self.owner_id),
            key_hint=default_mcp_key_store.key_hint(self.owner_id),
            moodle_bound=default_moodle_store.get_binding(str(self.owner_id)) is not None,
            healthy=healthy,
            tunnel_url=tunnel_manager.display_url,
            is_admin=self.is_admin,
            missing_config=tunnel_manager.missing_config,
            ngrok_token_hint=mask_key(default_tunnel_config.ngrok_token()) if default_tunnel_config.ngrok_token() else "",
            ngrok_domain=default_tunnel_config.ngrok_domain,
        )
        await interaction.edit_original_response(embed=embed, view=self)

    @discord.ui.button(label="🔑 領取 KEY", style=discord.ButtonStyle.primary, row=0)
    async def generate_key_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from mcp_keys import default_mcp_key_store

        existing = default_mcp_key_store.has_key(self.owner_id)
        if existing and not self._confirm_regen:
            self._confirm_regen = True
            button.label = "⚠️ 確認重新產生（舊 KEY 立即失效）"
            button.style = discord.ButtonStyle.danger
            await interaction.response.edit_message(view=self)
            await interaction.followup.send("你已有一組 KEY。再按一次紅色按鈕確認重新產生，舊 KEY 與已連接的 AI 會立即失效。", ephemeral=True)
            return
        self._confirm_regen = False
        button.label = "🔑 領取 KEY"
        button.style = discord.ButtonStyle.primary
        key = await asyncio.to_thread(default_mcp_key_store.issue_key, self.owner_id)
        logger.info("使用者已%s個人 MCP key（值已遮罩）", "重新產生" if existing else "領取")
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(
            build_mcp_key_issued_message(
                key,
                tunnel_manager.display_url,
                missing_config=tunnel_manager.missing_config,
            ),
            ephemeral=True,
        )
        await self._refresh(interaction)

    @discord.ui.button(label="🚀 產生 URL（管理員）", style=discord.ButtonStyle.success, row=0)
    async def start_tunnel_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self.is_admin:
            await interaction.response.send_message("🔒 只有管理員能開啟 tunnel。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            url = await tunnel_manager.start()
        except Exception as exc:
            await interaction.followup.send(f"❌ Tunnel 啟動失敗：{exc}", ephemeral=True)
            return
        note = "✅ ngrok 固定網址，重開不變。免費版有瀏覽器警告頁，部分連接器可能被擋。"
        await interaction.followup.send(
            f"🌐 MCP URL：\n```\n{url}/mcp\n```\n{note}",
            ephemeral=True,
        )
        await self._refresh(interaction)

    @discord.ui.button(label="🛑 停止 Tunnel（管理員）", style=discord.ButtonStyle.secondary, row=0)
    async def stop_tunnel_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self.is_admin:
            await interaction.response.send_message("🔒 只有管理員能停止 tunnel。", ephemeral=True)
            return
        was_external = bool(tunnel_manager.external_url)
        await tunnel_manager.stop()
        await interaction.response.defer(ephemeral=True)
        if was_external:
            await interaction.followup.send(
                "ℹ️ 目前 tunnel 由主機 supervisor 守護（固定網址），bot 端停不掉、停了也會自動重啟；"
                "要真的關閉請在主機控制台停 Tunnel 或設 TUNNEL_ENABLED=off。", ephemeral=True)
        else:
            await interaction.followup.send("🛑 Tunnel 已停止，外部 AI 已無法連入。", ephemeral=True)
        await self._refresh(interaction)

    @discord.ui.button(label="🎬 教學影片", style=discord.ButtonStyle.secondary, row=1)
    async def tutorial_video_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await send_mcp_tutorial_ephemeral(
            interaction,
            fixed_url=format_mcp_url(tunnel_manager.display_url),
        )

    @discord.ui.button(label="🔄 重新整理", style=discord.ButtonStyle.secondary, row=0)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        await self._refresh(interaction)
