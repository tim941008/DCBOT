"""MCP 設定教學影片與文字 fallback（/聊、/mcp 面板、/help 共用）。"""
from __future__ import annotations

import asyncio
import io
import logging
from pathlib import Path
from typing import Any

import discord

logger = logging.getLogger(__name__)

MCP_TUTORIAL_VIDEO_PATH = (
    Path(__file__).resolve().parent / "assets" / "gemini-mcp-tutorial.mp4"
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


def load_mcp_tutorial_video(
    path: Path | str | None = None,
) -> tuple[str, bytes] | None:
    """讀教學影片 bytes；不存在、為空或讀取失敗回 None，呼叫端改給文字教學。"""
    video_path = Path(path) if path is not None else MCP_TUTORIAL_VIDEO_PATH
    try:
        if not video_path.is_file():
            return None
        data = video_path.read_bytes()
    except OSError:
        logger.warning("MCP 教學影片讀取失敗，改用文字教學", exc_info=True)
        return None
    if not data:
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
