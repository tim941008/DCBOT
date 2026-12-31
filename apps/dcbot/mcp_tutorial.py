"""MCP 設定教學影片與文字 fallback（/聊、/mcp 面板、/help 共用）。

影片本體放在 ``assets/gemini-mcp-tutorial.mp4``（路徑以本模組
``__file__`` 為基準，主機扁平佈局與 repo 佈局都適用）。

主機自我修復：舊版 supervisor 部署時只抽 .py、不抽 assets/，且會把
deployed_sha 標成最新導致自動部署不再重拉，影片在主機上永遠缺失。
因此本機缺檔時直接從 GitHub raw 下載並快取回 assets/，不依賴
supervisor 版本；下載也失敗才回 None 改給文字教學。
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import urllib.request
from pathlib import Path

import discord

logger = logging.getLogger(__name__)

_MODULE_DIR = Path(__file__).resolve().parent
MCP_TUTORIAL_FILENAME = "gemini-mcp-tutorial.mp4"
MCP_TUTORIAL_VIDEO_PATH = _MODULE_DIR / "assets" / MCP_TUTORIAL_FILENAME
MCP_TUTORIAL_VIDEO_URL = os.getenv(
    "MCP_TUTORIAL_VIDEO_URL",
    "https://raw.githubusercontent.com/tim941008/DCBOT/main/"
    "apps/dcbot/assets/gemini-mcp-tutorial.mp4",
)
_MIN_VIDEO_BYTES = 100_000


def _download_tutorial_video(dest: Path) -> bytes | None:
    """從 GitHub raw 下載教學影片並快取到 dest；失敗回 None。"""
    try:
        req = urllib.request.Request(
            MCP_TUTORIAL_VIDEO_URL, headers={"User-Agent": "DCBot-MCP-Tutorial"}
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read()
    except Exception:
        logger.warning("MCP 教學影片下載失敗（%s）", MCP_TUTORIAL_VIDEO_URL, exc_info=True)
        return None
    # 基本驗證：大小合理且是 MP4（ftyp box），避免快取到錯誤頁面
    if len(data) < _MIN_VIDEO_BYTES or b"ftyp" not in data[:16]:
        logger.warning(
            "MCP 教學影片下載內容異常（%d bytes），不快取", len(data)
        )
        return None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".mp4.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, dest)
        logger.info("MCP 教學影片已下載並快取至 %s（%d bytes）", dest, len(data))
    except OSError:
        logger.warning("MCP 教學影片快取寫入失敗（%s），本次直接使用下載內容", dest, exc_info=True)
    return data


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
    """讀教學影片 bytes；不存在、為空或讀取失敗回 None，呼叫端改給文字教學。

    ``path`` 明確指定時讀該檔（測試／覆寫用）；未指定時讀
    ``assets/gemini-mcp-tutorial.mp4``（以 ``__file__`` 為基準）。
    """
    explicit = path is not None
    video_path = Path(path) if explicit else MCP_TUTORIAL_VIDEO_PATH
    try:
        if video_path.is_file() and video_path.stat().st_size > 0:
            return MCP_TUTORIAL_FILENAME, video_path.read_bytes()
    except OSError:
        logger.warning(
            "MCP 教學影片讀取失敗（%s）", video_path, exc_info=True
        )
    if explicit:
        # 明確指定路徑（測試／覆寫）不觸發下載
        logger.warning("MCP 教學影片不存在或為空（%s），改用文字教學", video_path)
        return None
    # 預設路徑缺檔：主機部署未同步 assets/，自行下載快取修復
    logger.warning(
        "MCP 教學影片不存在（%s），嘗試從 GitHub 下載修復", video_path
    )
    data = _download_tutorial_video(video_path)
    if data is None:
        logger.warning("MCP 教學影片下載修復失敗，改用文字教學")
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
