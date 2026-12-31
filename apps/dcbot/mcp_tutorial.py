"""MCP 設定教學影片與文字 fallback（/聊、/mcp 面板、/help 共用）。

影片本體不直接進 repo（push 管道只接受 UTF-8 文字）：720x1280 壓縮版
（約 2.3MB）以 base64 切成 ``assets/gemini-mcp-tutorial.b64.001`` 等
文字檔存放，首次使用時解碼組裝到 ``.cache/gemini-mcp-tutorial.mp4``
並以大小＋SHA-256 驗證，之後直接用快取；組裝失敗回 None，
呼叫端改給文字教學。換影片時要同步更新下方大小與雜湊常數。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import io
import logging
import os
import tempfile
from pathlib import Path

import discord

logger = logging.getLogger(__name__)

_MODULE_DIR = Path(__file__).resolve().parent
MCP_TUTORIAL_ASSETS_DIR = _MODULE_DIR / "assets"
MCP_TUTORIAL_B64_GLOB = "gemini-mcp-tutorial.b64.*"
MCP_TUTORIAL_CACHE_PATH = _MODULE_DIR / ".cache" / "gemini-mcp-tutorial.mp4"
# 組裝後影片的預期大小與 SHA-256（驗證快取與解碼結果，防截斷／損壞）
MCP_TUTORIAL_VIDEO_SIZE = 2327340
MCP_TUTORIAL_VIDEO_SHA256 = (
    "b15cad5375a710f0d24d20da13dfdee68424c90c17fa8ed9ca6736d46339abf9"
)
MCP_TUTORIAL_FILENAME = "gemini-mcp-tutorial.mp4"


def mcp_setup_steps_text(fixed_url: str = "") -> str:
    """影片不存在或附檔失敗時仍可照做的文字教學。"""
    url = (fixed_url or "").strip()
    url_line = (
        f"固定網址：`{url}`"
        if url
        else "固定網址請看 `/mcp` 面板的「MCP URL（固定網址）」欄位。"
    )
    return (
        "🎬 **MCP 設定步驟**\n"
        "1️⃣ 先在 Discord 輸入 `/mcp` 領個人 KEY（只顯示一次，先存好），"
        "並複製面板上的固定網址。\n"
        f"2️⃣ {url_line}\n"
        "3️⃣ 用瀏覽器開 gemini.google.com（手機 Gemini App 不能新增，"
        "要用網頁版）。\n"
        "4️⃣ 左側 **Customize（自訂）→ Connectors（連接器）→ + Custom（自訂）**。\n"
        "5️⃣ 貼上固定網址，按 **Next**；勾選理解安全與隱私風險後按 **Connect**。\n"
        "6️⃣ 依畫面完成 KEY／OAuth 授權並儲存連接器。\n"
        "7️⃣ 回聊天輸入 `@` 選這個連接器，問「我作業交了沒」測試。\n"
        "KEY 不要分享給別人；連不上先確認 `/mcp` 面板 tunnel 已啟動。"
    )


def _is_valid_video(data: bytes) -> bool:
    return (
        len(data) == MCP_TUTORIAL_VIDEO_SIZE
        and hashlib.sha256(data).hexdigest() == MCP_TUTORIAL_VIDEO_SHA256
    )


def _assemble_tutorial_video(assets_dir: Path, cache_path: Path) -> bytes | None:
    """把 assets 的 base64 分割檔解碼組裝成快取 mp4；失敗回 None。"""
    parts = sorted(assets_dir.glob(MCP_TUTORIAL_B64_GLOB))
    # 分割檔編號必須從 001 連續，缺檔就不要組出壞影片
    expected = [
        f"gemini-mcp-tutorial.b64.{i:03d}" for i in range(1, len(parts) + 1)
    ]
    if not parts or [p.name for p in parts] != expected:
        logger.warning("MCP 教學影片 base64 分割檔缺失或不連續，改用文字教學")
        return None
    try:
        encoded = "".join(
            "".join(part.read_text(encoding="ascii").split()) for part in parts
        )
        data = base64.b64decode(encoded, validate=True)
    except (OSError, UnicodeDecodeError, binascii.Error, ValueError):
        logger.warning("MCP 教學影片 base64 解碼失敗，改用文字教學", exc_info=True)
        return None
    if not _is_valid_video(data):
        logger.warning("MCP 教學影片組裝後大小／雜湊不符，改用文字教學")
        return None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=cache_path.parent, prefix=cache_path.name + ".", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp_name, cache_path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except OSError:
        # 快取寫不進去不影響本次附檔，bytes 已經在手上
        logger.warning("MCP 教學影片快取寫入失敗，本次直接使用組裝結果", exc_info=True)
    return data


def load_mcp_tutorial_video(
    path: Path | str | None = None,
    *,
    assets_dir: Path | str | None = None,
    cache_path: Path | str | None = None,
) -> tuple[str, bytes] | None:
    """讀教學影片 bytes；不存在、為空或組裝失敗回 None，呼叫端改給文字教學。

    ``path`` 明確指定時直接讀該檔（測試／覆寫用）；未指定時優先用
    ``.cache`` 已組裝快取（驗證大小＋雜湊），快取缺失或損壞才從
    assets 的 base64 分割檔重新組裝。
    """
    if path is not None:
        try:
            video_path = Path(path)
            if not video_path.is_file():
                return None
            data = video_path.read_bytes()
        except OSError:
            logger.warning("MCP 教學影片讀取失敗，改用文字教學", exc_info=True)
            return None
        if not data:
            return None
        return MCP_TUTORIAL_FILENAME, data

    cache = Path(cache_path) if cache_path is not None else MCP_TUTORIAL_CACHE_PATH
    try:
        if cache.is_file():
            cached = cache.read_bytes()
            if _is_valid_video(cached):
                return MCP_TUTORIAL_FILENAME, cached
            logger.warning("MCP 教學影片快取損壞，重新組裝")
    except OSError:
        logger.warning("MCP 教學影片快取讀取失敗，重新組裝", exc_info=True)

    assets = Path(assets_dir) if assets_dir is not None else MCP_TUTORIAL_ASSETS_DIR
    data = _assemble_tutorial_video(assets, cache)
    if data is None:
        return None
    return MCP_TUTORIAL_FILENAME, data


async def send_mcp_tutorial_ephemeral(
    interaction: discord.Interaction,
    *,
    fixed_url: str = "",
    video_path: Path | str | None = None,
) -> None:
    """ephemeral 附教學影片；缺檔或上傳失敗只回文字步驟，不讓按鈕報錯。"""
    await interaction.response.defer(ephemeral=True)
    loaded = await asyncio.to_thread(load_mcp_tutorial_video, video_path)
    text = mcp_setup_steps_text(fixed_url)
    if loaded is None:
        await interaction.followup.send(
            "教學影片目前無法附上，先照下面文字步驟設定：\n\n" + text,
            ephemeral=True,
        )
        return
    filename, data = loaded
    try:
        await interaction.followup.send(
            "🎬 Gemini 設定 MCP 教學影片如下，文字步驟也一起附上：\n\n" + text,
            file=discord.File(io.BytesIO(data), filename=filename),
            ephemeral=True,
        )
    except Exception:
        logger.warning("MCP 教學影片附檔失敗，改送文字教學", exc_info=True)
        await interaction.followup.send(
            "教學影片附檔失敗，先照下面文字步驟設定：\n\n" + text,
            ephemeral=True,
        )
