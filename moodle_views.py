"""Moodle 綁定、/待辦 互動面板與修課同步預覽確認 UI（全部採用 Modal + Ephemeral）。"""
from __future__ import annotations

from datetime import datetime
import logging
from typing import Any

import discord

from config import COURSE_SEMESTER, MOODLE_BASE_URL
from moodle_client import (
    TAIPEI_TZ,
    parse_sso_launch_token,
    fetch_ics_events,
    fetch_token_courses,
    fetch_token_site_info,
)
from moodle_security import (
    MoodleAuthError,
    MoodleError,
    MoodleKeyError,
    MoodleNetworkError,
    MoodleParseError,
    MoodleSSRFError,
    validate_moodle_url,
)
from moodle_service import (
    apply_moodle_course_sync,
    build_course_sync_preview_embed,
    build_todo_embed,
    match_moodle_courses_to_catalog,
)
from moodle_store import MoodleBinding, MoodleStore, default_moodle_store

logger = logging.getLogger(__name__)

MOODLE_ICS_EXPORT_URL = f"{MOODLE_BASE_URL}/calendar/export.php"
MOODLE_CALENDAR_URL = f"{MOODLE_BASE_URL}/calendar/view.php"
MOODLE_SECURITY_KEYS_URL = f"{MOODLE_BASE_URL}/user/managetoken.php"
# 官方 Moodle App 的 SSO 登入流程：瀏覽器開啟後以學校 SSO 登入，
# confirmed=1 會顯示可複製的 moodlemobile://token=... 連結。
MOODLE_SSO_LAUNCH_URL = (
    f"{MOODLE_BASE_URL}/admin/tool/mobile/launch.php"
    "?service=moodle_mobile_app&passport=dcbot&urlscheme=dcbot&confirmed=1"
)


def format_moodle_error_message(exc: Exception) -> str:
    """依錯誤類型產出清楚、可行動的提示訊息（絕不輸出 token 或完整 ICS URL）。"""
    if isinstance(exc, MoodleSSRFError):
        return (
            f"🚫 **網址安全檢查未通過**\n{exc}\n"
            f"👉 請確認複製的是 `{MOODLE_BASE_URL}` 開頭的 `https://` 網址。"
        )
    if isinstance(exc, MoodleAuthError):
        return (
            f"🔑 **Moodle 憑證驗證失敗**\n{exc}\n"
            "👉 若為 Token 模式請重新核對「安全金鑰」；若為 ICS 模式請到 Moodle 重新匯出行事曆網址。"
        )
    if isinstance(exc, MoodleParseError):
        return (
            f"📄 **行事曆內容解析失敗**\n{exc}\n"
            "👉 請確認在 Moodle「匯出行事曆」選擇事件與時間範圍後，點擊的是「取得行事曆網址」。"
        )
    if isinstance(exc, MoodleNetworkError):
        return (
            f"🌐 **目前無法連線到 Moodle**\n{exc}\n"
            "👉 可能是學校站台維護或網路忙碌，請稍後再試。"
        )
    if isinstance(exc, MoodleKeyError):
        return (
            f"🔐 **加密金鑰設定異常**\n{exc}\n"
            "👉 請聯繫管理員確認 `.env` 中的 `MOODLE_CREDENTIAL_KEY` 設定。"
        )
    return f"⚠️ **Moodle 操作失敗**：{exc.__class__.__name__}，請稍後再試。"


def build_moodle_settings_embed(binding: MoodleBinding | None) -> discord.Embed:
    """建構 Moodle 綁定與狀態面板 Embed（清楚標示 ICS vs Token 模式差異）。"""
    if binding is None:
        embed = discord.Embed(
            title="🔗 綁定 Moodle（30 秒開啟作業死線雷達）",
            description=(
                "綁定後可使用 `/待辦`、早安推播 48 小時死線整合，以及到期前 24h／3h 私訊提醒。\n"
                "所有憑證皆採 **Fernet 加密儲存**，絕不保存你的帳號密碼。"
            ),
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="📅 推薦預設：ICS 行事曆網址（最通用）",
            value=(
                "1. 點下方「🌐 開啟 Moodle 行事曆匯出」\n"
                "2. 匯出項目選 **「全部事件」**，時間範圍選 **最寬（如自訂範圍／這一年）**\n"
                "3. 點 **「取得行事曆網址」** 複製連結\n"
                "4. 回來點 **「📅 綁定 ICS 網址（推薦）」** 貼上即可\n"
                "ℹ️ *限制：無法判斷作業是否已繳交；匯出時間範圍過期後需重綁。*"
            ),
            inline=False,
        )
        embed.add_field(
            name="🎓 SSO 登入綁定（推薦，支援修課同步）",
            value=(
                "1. 點 **「🎓 開啟 SSO 登入頁」**，用學校帳號登入（已登入會直接跳到下一步）\n"
                "2. 頁面出現「若應用程式沒有自動開啟，請點選這裡」時**不要點**，對它**右鍵／長按 → 複製連結**（dcbot://token=...）\n"
                "3. 回來點 **「📋 貼上 SSO Token 連結」** 貼上即可\n"
                "🔒 密碼只在學校 SSO 頁面輸入，機器人只保存加密後的 Token。\n"
                "✨ *額外支援：自動判斷作業繳交狀態、一鍵預覽同步修課清單到個人課表。*"
            ),
            inline=False,
        )
    else:
        mode_label = (
            "🔑 Token 模式（支援繳交狀態＋修課同步）"
            if binding.mode == "token"
            else "📅 ICS 模式（無法判斷繳交狀態；時間範圍依匯出設定）"
        )
        reminder_label = "🔔 開啟（24h／3h 到期私訊，凌晨靜音合併）" if binding.reminders_enabled else "🔕 關閉"
        embed = discord.Embed(
            title="🔗 Moodle 綁定管理",
            description="你的 Moodle 憑證已加密保存，隨時可更新模式或解除綁定。",
            color=discord.Color.green(),
        )
        embed.add_field(name="📌 目前模式", value=mode_label, inline=False)
        if binding.moodle_fullname:
            embed.add_field(name="👤 Moodle 帳號", value=binding.moodle_fullname, inline=True)
        embed.add_field(name="⏰ 死線提醒", value=reminder_label, inline=False)
        embed.add_field(name="🌐 站台", value=f"`{binding.base_url}`", inline=True)

    embed.set_footer(text="憑證皆經 Fernet 加密保存｜僅你本人可見")
    return embed


class MoodleIcsModal(discord.ui.Modal, title="📅 綁定 Moodle ICS 行事曆網址"):
    """預設綁定路徑：讓使用者貼上 Moodle 匯出的 ICS 行事曆訂閱網址。"""

    ics_url_input = discord.ui.TextInput(
        label="Moodle 行事曆網址（ICS）",
        placeholder="https://moodle2.ntust.edu.tw/calendar/export_execute.php?...",
        required=True,
        max_length=500,
    )

    def __init__(
        self,
        *,
        store: MoodleStore = default_moodle_store,
        parent_view: MoodleSettingsView | None = None,
    ) -> None:
        super().__init__()
        self.store = store
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        raw_url = str(self.ics_url_input.value or "").strip()
        try:
            validated_url = validate_moodle_url(raw_url)
            events = await fetch_ics_events(validated_url)
            binding = self.store.save_binding(
                str(interaction.user.id),
                mode="ics",
                secret=validated_url,
                base_url=MOODLE_BASE_URL,
            )
        except Exception as exc:
            await interaction.followup.send(format_moodle_error_message(exc), ephemeral=True)
            return

        if len(events) > 0:
            msg = (
                f"✅ **綁定成功（ICS 模式）！** 已讀取到 **{len(events)}** 個行事曆事件。\n"
                "👉 現在可以輸入 `/待辦` 查看截止清單。\n"
                "ℹ️ *提醒：ICS 模式無法判斷作業是否已繳交，時間範圍過期後再重新匯出貼上即可。*"
            )
        else:
            msg = (
                "✅ **綁定成功（ICS 模式）！** 目前讀到 **0** 個事件（可能暫無待辦，或匯出時間範圍選得較短）。\n"
                "👉 隨時可輸入 `/待辦` 查看更新。"
            )
        await interaction.followup.send(msg, ephemeral=True)
        if self.parent_view is not None:
            await self.parent_view.refresh_panel(binding)


class MoodleTokenModal(discord.ui.Modal, title="🔑 進階綁定：Moodle 安全金鑰（Token）"):
    """進階綁定路徑：讓使用者貼上個人 Moodle Web Services Security Key。"""

    token_input = discord.ui.TextInput(
        label="Moodle 安全金鑰（wstoken）",
        placeholder="請從 Moodle「個人偏好 → 安全金鑰」複製貼上",
        required=True,
        max_length=256,
    )

    def __init__(
        self,
        *,
        store: MoodleStore = default_moodle_store,
        parent_view: MoodleSettingsView | None = None,
    ) -> None:
        super().__init__()
        self.store = store
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        token = str(self.token_input.value or "").strip()
        try:
            info = await fetch_token_site_info(token, base_url=MOODLE_BASE_URL)
            moodle_uid = int(info["userid"])
            fullname = str(info.get("fullname") or info.get("username") or "").strip()
            courses = await fetch_token_courses(token, moodle_uid, base_url=MOODLE_BASE_URL)
            binding = self.store.save_binding(
                str(interaction.user.id),
                mode="token",
                secret=token,
                base_url=MOODLE_BASE_URL,
                moodle_userid=moodle_uid,
                moodle_fullname=fullname,
            )
        except Exception as exc:
            await interaction.followup.send(format_moodle_error_message(exc), ephemeral=True)
            return

        msg = (
            f"✅ **綁定成功（Token 模式）！**\n"
            f"• Moodle 帳號：**{fullname or moodle_uid}**\n"
            f"• 讀取到修課數：**{len(courses)}** 門\n"
            "👉 現在可輸入 `/待辦`（含作業繳交狀態），或點擊「📥 同步修課到課表」預覽匯入課表！"
        )
        await interaction.followup.send(msg, ephemeral=True)
        if self.parent_view is not None:
            await self.parent_view.refresh_panel(binding)


class MoodleSsoModal(discord.ui.Modal, title="🎓 SSO 登入綁定 Moodle"):
    """貼上 SSO 登入後複製的 moodlemobile://token=... 連結，解出 token 綁定。

    台科 Moodle 走 OIDC 單一登入、帳密直登關閉；官方 App 的
    launch.php 流程是唯一能拿到 wstoken 的路徑，全程不用輸入密碼給機器人。
    """

    link_input = discord.ui.TextInput(
        label="貼上 dcbot://token=... 連結",
        placeholder="在瀏覽器 SSO 登入後，複製頁面上的連結貼到這裡",
        required=True,
        max_length=512,
    )

    def __init__(
        self,
        *,
        store: MoodleStore = default_moodle_store,
        parent_view: MoodleSettingsView | None = None,
    ) -> None:
        super().__init__()
        self.store = store
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            token = parse_sso_launch_token(self.link_input.value)
            info = await fetch_token_site_info(token, base_url=MOODLE_BASE_URL)
            moodle_uid = int(info["userid"])
            fullname = str(info.get("fullname") or info.get("username") or "").strip()
            courses = await fetch_token_courses(token, moodle_uid, base_url=MOODLE_BASE_URL)
            binding = self.store.save_binding(
                str(interaction.user.id),
                mode="token",
                secret=token,
                base_url=MOODLE_BASE_URL,
                moodle_userid=moodle_uid,
                moodle_fullname=fullname,
            )
        except Exception as exc:
            await interaction.followup.send(format_moodle_error_message(exc), ephemeral=True)
            return

        msg = (
            "✅ **SSO 綁定成功（Token 模式）！**\n"
            f"• Moodle 帳號：**{fullname or moodle_uid}**\n"
            f"• 讀取到修課數：**{len(courses)}** 門\n"
            "🔒 只保存加密後的 Token，密碼全程只在學校 SSO 頁面輸入。\n"
            "👉 現在可輸入 `/待辦`（含作業繳交狀態），或點擊「📥 同步修課到課表」預覽匯入課表！"
        )
        await interaction.followup.send(msg, ephemeral=True)
        if self.parent_view is not None:
            await self.parent_view.refresh_panel(binding)

class MoodleCourseSyncConfirmView(discord.ui.View):
    """Moodle 修課同步預覽確認面板：按確認後僅新增／更新 source='moodle' 課程。"""

    def __init__(
        self,
        author_id: int,
        matched_courses: list[dict[str, Any]],
        *,
        timetable_store=None,
        semester: str = COURSE_SEMESTER,
        timeout: float | None = 180.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.matched_courses = list(matched_courses)
        self.timetable_store = timetable_store
        self.semester = semester

        confirm_btn = discord.ui.Button(
            label=f"✅ 確認同步（{len(self.matched_courses)} 門）",
            style=discord.ButtonStyle.success,
            disabled=not bool(self.matched_courses),
        )
        cancel_btn = discord.ui.Button(
            label="取消",
            style=discord.ButtonStyle.secondary,
        )
        confirm_btn.callback = self._on_confirm
        cancel_btn.callback = self._on_cancel
        self.add_item(confirm_btn)
        self.add_item(cancel_btn)

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可確認同步。", ephemeral=True)
            return
        from timetable_service import default_store

        store = self.timetable_store if self.timetable_store is not None else default_store
        result = apply_moodle_course_sync(
            store,
            str(interaction.user.id),
            self.matched_courses,
            semester=self.semester,
        )
        added_cnt = len(result["added"])
        skipped_cnt = len(result["skipped"])
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        summary = (
            f"✅ **Moodle 修課同步完成！**\n"
            f"• 新增／更新 `moodle` 課程：**{added_cnt}** 門\n"
            f"• 略過（已存在於手動／必修課表）：**{skipped_cnt}** 門\n"
            "👉 輸入 `/課表` 即可查看更新後的個人課表。"
        )
        await interaction.response.edit_message(content=summary, embed=None, view=self)

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作。", ephemeral=True)
            return
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        await interaction.response.edit_message(content="已取消 Moodle 修課同步。", embed=None, view=self)


class MoodleSettingsView(discord.ui.View):
    """/設定 → 🔗 綁定 Moodle 互動面板（ICS 優先、Token 進階、修課同步、解除綁定）。"""

    def __init__(
        self,
        author_id: int,
        *,
        store: MoodleStore = default_moodle_store,
        timetable_store=None,
        semester: str = COURSE_SEMESTER,
        timeout: float | None = 300.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.store = store
        self.timetable_store = timetable_store
        self.semester = semester
        self.message: discord.Message | None = None
        self._rebuild_items(self.store.get_binding(str(author_id)))

    def _rebuild_items(self, binding: MoodleBinding | None) -> None:
        self.clear_items()
        # Row 0: 預設推薦 ICS 路徑 + 進階 Token 路徑
        ics_btn = discord.ui.Button(
            label="📅 綁定 ICS 網址（推薦）",
            style=discord.ButtonStyle.primary,
            row=0,
        )
        ics_btn.callback = self._on_bind_ics
        self.add_item(ics_btn)

        export_link = discord.ui.Button(
            label="🌐 開啟 Moodle 行事曆匯出",
            style=discord.ButtonStyle.link,
            url=MOODLE_ICS_EXPORT_URL,
            row=0,
        )
        self.add_item(export_link)

        sso_link = discord.ui.Button(
            label="🎓 開啟 SSO 登入頁",
            style=discord.ButtonStyle.link,
            url=MOODLE_SSO_LAUNCH_URL,
            row=1,
        )
        self.add_item(sso_link)

        sso_btn = discord.ui.Button(
            label="📋 貼上 SSO Token 連結",
            style=discord.ButtonStyle.success,
            row=1,
        )
        sso_btn.callback = self._on_bind_sso
        self.add_item(sso_btn)

        token_btn = discord.ui.Button(
            label="🔑 進階：綁定 Token",
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        token_btn.callback = self._on_bind_token
        self.add_item(token_btn)

        if binding is not None:
            if binding.mode == "token":
                sync_btn = discord.ui.Button(
                    label="📥 同步修課到課表",
                    style=discord.ButtonStyle.success,
                    row=1,
                )
                sync_btn.callback = self._on_sync_courses
                self.add_item(sync_btn)

            rem_label = "🔔 死線提醒：開" if binding.reminders_enabled else "🔕 死線提醒：關"
            rem_btn = discord.ui.Button(
                label=rem_label,
                style=discord.ButtonStyle.secondary,
                row=2,
            )
            rem_btn.callback = self._on_toggle_reminders
            self.add_item(rem_btn)

            unbind_btn = discord.ui.Button(
                label="🗑️ 解除綁定",
                style=discord.ButtonStyle.danger,
                row=2,
            )
            unbind_btn.callback = self._on_unbind
            self.add_item(unbind_btn)

    async def refresh_panel(self, binding: MoodleBinding | None) -> None:
        self._rebuild_items(binding)
        if self.message is not None:
            try:
                await self.message.edit(embed=build_moodle_settings_embed(binding), view=self)
            except Exception:
                logger.debug("更新 Moodle 設定面板失敗", exc_info=True)

    async def _ensure_author(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此面板。", ephemeral=True)
            return False
        return True

    async def _on_bind_ics(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        await interaction.response.send_modal(MoodleIcsModal(store=self.store, parent_view=self))

    async def _on_bind_sso(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        await interaction.response.send_modal(
            MoodleSsoModal(store=self.store, parent_view=self)
        )

    async def _on_bind_token(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        await interaction.response.send_modal(MoodleTokenModal(store=self.store, parent_view=self))

    async def _on_toggle_reminders(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        uid = str(interaction.user.id)
        current = self.store.get_binding(uid)
        if current is None:
            await interaction.response.send_message("你目前尚未綁定 Moodle。", ephemeral=True)
            return
        updated = self.store.set_reminders_enabled(uid, not current.reminders_enabled)
        self._rebuild_items(updated)
        await interaction.response.edit_message(embed=build_moodle_settings_embed(updated), view=self)

    async def _on_unbind(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        self.store.unbind_user(str(interaction.user.id))
        self._rebuild_items(None)
        await interaction.response.edit_message(
            content="🗑️ 已解除 Moodle 綁定，並刪除加密憑證與提醒去重紀錄。",
            embed=build_moodle_settings_embed(None),
            view=self,
        )

    async def _on_sync_courses(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        binding = self.store.get_binding(uid)
        if binding is None or binding.mode != "token" or not binding.moodle_userid:
            await interaction.followup.send(
                "⚠️ 修課同步僅支援 **Token 模式**，請先透過「🔑 進階：綁定 Token」完成綁定。",
                ephemeral=True,
            )
            return

        try:
            token = self.store.get_decrypted_secret(uid)
            moodle_courses = await fetch_token_courses(
                token,
                binding.moodle_userid,
                base_url=binding.base_url,
            )
        except Exception as exc:
            await interaction.followup.send(format_moodle_error_message(exc), ephemeral=True)
            return

        from course_search import catalog

        catalog_courses = list(getattr(catalog, "courses", None) or [])
        if not catalog_courses:
            try:
                await catalog.refresh()
                catalog_courses = list(getattr(catalog, "courses", None) or [])
            except Exception:
                catalog_courses = []

        matched, unmatched = match_moodle_courses_to_catalog(moodle_courses, catalog_courses)
        preview_embed = build_course_sync_preview_embed(matched, unmatched)
        confirm_view = MoodleCourseSyncConfirmView(
            interaction.user.id,
            matched,
            timetable_store=self.timetable_store,
            semester=self.semester,
        )
        await interaction.followup.send(embed=preview_embed, view=confirm_view, ephemeral=True)


class TodoDashboardView(discord.ui.View):
    """/待辦 互動面板：支援切換天數、強制重新整理、開啟 Moodle 與管理綁定。"""

    def __init__(
        self,
        author_id: int,
        *,
        days: int = 7,
        base_url: str = MOODLE_BASE_URL,
        store: MoodleStore = default_moodle_store,
        timetable_store=None,
        semester: str = COURSE_SEMESTER,
        timeout: float | None = 300.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.days = days
        self.base_url = base_url.rstrip("/")
        self.store = store
        self.timetable_store = timetable_store
        self.semester = semester

        select = discord.ui.Select(
            placeholder=f"顯示範圍：未來 {days} 天",
            options=[
                discord.SelectOption(label="未來 3 天", value="3", default=(days == 3)),
                discord.SelectOption(label="未來 7 天（預設）", value="7", default=(days == 7)),
                discord.SelectOption(label="未來 14 天", value="14", default=(days == 14)),
                discord.SelectOption(label="未來 30 天", value="30", default=(days == 30)),
            ],
            row=0,
        )
        select.callback = self._on_days_change
        self.add_item(select)

        refresh_btn = discord.ui.Button(
            label="🔄 重新整理",
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        refresh_btn.callback = self._on_refresh
        self.add_item(refresh_btn)

        manage_btn = discord.ui.Button(
            label="🔗 管理 Moodle 綁定",
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        manage_btn.callback = self._on_manage
        self.add_item(manage_btn)

        open_btn = discord.ui.Button(
            label="🌐 開啟 Moodle 行事曆",
            style=discord.ButtonStyle.link,
            url=f"{self.base_url}/calendar/view.php",
            row=1,
        )
        self.add_item(open_btn)

    async def _ensure_author(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此清單。", ephemeral=True)
            return False
        return True

    async def _reload(self, interaction: discord.Interaction, *, force_refresh: bool) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            binding, events = await self.store.get_user_events(
                str(interaction.user.id),
                force_refresh=force_refresh,
            )
        except Exception as exc:
            await interaction.followup.send(format_moodle_error_message(exc), ephemeral=True)
            return

        if binding is None:
            view = MoodleSettingsView(
                interaction.user.id,
                store=self.store,
                timetable_store=self.timetable_store,
                semester=self.semester,
            )
            await interaction.edit_original_response(
                embed=build_moodle_settings_embed(None),
                view=view,
            )
            return

        now = datetime.now(TAIPEI_TZ)
        embed = build_todo_embed(events, now=now, mode=binding.mode, days=self.days)
        await interaction.edit_original_response(embed=embed, view=self)

    async def _on_days_change(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        values = interaction.data.get("values") if isinstance(interaction.data, dict) else []
        if values:
            try:
                self.days = int(values[0])
            except ValueError:
                self.days = 7
        for child in self.children:
            if isinstance(child, discord.ui.Select):
                child.placeholder = f"顯示範圍：未來 {self.days} 天"
                for opt in child.options:
                    opt.default = (opt.value == str(self.days))
        await self._reload(interaction, force_refresh=False)

    async def _on_refresh(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        await self._reload(interaction, force_refresh=True)

    async def _on_manage(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        binding = self.store.get_binding(str(interaction.user.id))
        view = MoodleSettingsView(
            interaction.user.id,
            store=self.store,
            timetable_store=self.timetable_store,
            semester=self.semester,
        )
        await interaction.response.send_message(
            embed=build_moodle_settings_embed(binding),
            view=view,
            ephemeral=True,
        )
