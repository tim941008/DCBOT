"""MCP 設定面板（/mcp）：產生 MCP_API_KEY、啟動 Cloudflare Quick Tunnel 取得 URL。

僅管理員可用、回覆一律 ephemeral。KEY 只顯示給操作者本人，不寫入日誌明文。
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import shutil
import tempfile
import urllib.request
from pathlib import Path

import discord

logger = logging.getLogger(__name__)

MCP_PORT = int(os.getenv("MCP_PORT", "8765") or "8765")
_TRYCLOUDFLARE_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)


# ---------- 純邏輯（可單元測試） ----------

def generate_mcp_key() -> str:
    """與 apps/mcp_server/server.py --generate-key 相同格式。"""
    return secrets.token_urlsafe(32)


def is_mcp_admin(user_id: int | str, admin_notify_user_id: str, *, guild_administrator: bool = False, is_bot_owner: bool = False) -> bool:
    if is_bot_owner or guild_administrator:
        return True
    admin_id = (admin_notify_user_id or "").strip()
    return bool(admin_id) and str(user_id) == admin_id


def parse_tunnel_url(text: str) -> str | None:
    m = _TRYCLOUDFLARE_RE.search(text or "")
    return m.group(0).rstrip("/") if m else None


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


# ---------- Quick Tunnel 管理 ----------

class QuickTunnelManager:
    def __init__(self, port: int = MCP_PORT) -> None:
        self.port = port
        self.proc: asyncio.subprocess.Process | None = None
        self.url: str | None = None
        self._drain_task: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def start(self, timeout: float = 40.0) -> str:
        if self.running and self.url:
            return self.url
        exe = shutil.which("cloudflared")
        if not exe:
            raise RuntimeError(
                "主機尚未安裝 cloudflared。Termux 請執行：`pkg install -y cloudflared`，"
                "或跑 `bash setup_mcp_tunnel.sh` 後再回來按啟動。"
            )
        self.proc = await asyncio.create_subprocess_exec(
            exe, "tunnel", "--url", f"http://127.0.0.1:{self.port}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        assert self.proc.stdout is not None
        found: asyncio.Future[str] = asyncio.get_running_loop().create_future()

        async def drain() -> None:
            assert self.proc is not None and self.proc.stdout is not None
            async for raw in self.proc.stdout:
                line = raw.decode("utf-8", "replace")
                if not found.done():
                    url = parse_tunnel_url(line)
                    if url:
                        found.set_result(url)
            if not found.done():
                found.set_exception(RuntimeError("cloudflared 已結束，未取得 tunnel 網址，請看主機日誌。"))
            self.url = None

        self._drain_task = asyncio.create_task(drain())
        try:
            self.url = await asyncio.wait_for(found, timeout=timeout)
        except BaseException:
            await self.stop()
            raise
        logger.info("MCP Quick Tunnel 已啟動（網址已遮罩）")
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


tunnel_manager = QuickTunnelManager()


# ---------- Discord 面板 ----------

def build_mcp_panel_embed(*, key_set: bool, key_hint: str, moodle_bound: bool, healthy: bool, tunnel_url: str | None, is_admin: bool) -> discord.Embed:
    embed = discord.Embed(
        title="🔌 MCP 設定",
        description="領你的個人 KEY，把你的 Moodle／課表／查課接到 ChatGPT、Gemini、Claude。",
        color=discord.Color.teal(),
    )
    embed.add_field(name="你的 KEY", value=f"✅ 已領取（••••{key_hint}）" if key_set else "❌ 尚未領取，按下方「🔑 領取 KEY」", inline=True)
    embed.add_field(name="Moodle 綁定", value="✅ 已綁定" if moodle_bound else "❌ 未綁定，先用 `/moodle` SSO 綁定", inline=True)
    embed.add_field(name="MCP Server", value=f"{'🟢 運行中' if healthy else '🔴 未運行'}", inline=True)
    embed.add_field(
        name="MCP URL",
        value=f"`{tunnel_url}/mcp`" if tunnel_url else "主機尚未開啟（等管理員開啟 tunnel）",
        inline=False,
    )
    embed.add_field(
        name="🚀 連接步驟",
        value=(
            "1️⃣ 按「🔑 領取 KEY」，複製保存（只顯示一次）\n"
            "2️⃣ 在 Gemini／ChatGPT（開發者模式連接器）／Claude 新增自訂 MCP，填入上方 URL\n"
            "3️⃣ 跳出 OAuth 授權頁時，輸入你的個人 KEY"
        ),
        inline=False,
    )
    embed.set_footer(text="KEY 只綁你的帳號、只顯示一次，請勿分享；重新產生後舊 KEY 與舊連接立即失效。Quick Tunnel 網址重開會變。")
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
            tunnel_url=tunnel_manager.url if tunnel_manager.running else None,
            is_admin=self.is_admin,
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
            "🔑 你的個人 MCP KEY（只顯示這次，請複製保存；OAuth 授權頁要輸入這組）：\n"
            f"```\n{key}\n```",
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
        await interaction.followup.send(
            f"🌐 MCP URL：\n```\n{url}/mcp\n```\n⚠️ Quick Tunnel 臨時網址，tunnel 重開後會變。",
            ephemeral=True,
        )
        await self._refresh(interaction)

    @discord.ui.button(label="🛑 停止 Tunnel（管理員）", style=discord.ButtonStyle.secondary, row=0)
    async def stop_tunnel_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self.is_admin:
            await interaction.response.send_message("🔒 只有管理員能停止 tunnel。", ephemeral=True)
            return
        await tunnel_manager.stop()
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send("🛑 Tunnel 已停止，外部 AI 已無法連入。", ephemeral=True)
        await self._refresh(interaction)

    @discord.ui.button(label="🔄 重新整理", style=discord.ButtonStyle.secondary, row=0)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        await self._refresh(interaction)
