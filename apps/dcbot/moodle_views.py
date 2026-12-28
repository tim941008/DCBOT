"""Moodle 綁定、/待辦 互動面板與修課同步預覽確認 UI（全部採用 Modal + Ephemeral）。"""
from __future__ import annotations

from datetime import datetime
import logging
from typing import Any

import discord

from config import COURSE_SEMESTER, MOODLE_BASE_URL
from moodle_client import (
    MoodleCourse,
    TAIPEI_TZ,
    MAX_ATTACHMENT_BYTES,
    download_moodle_file,
    parse_sso_launch_token,
    fetch_token_assignment_detail,
    fetch_token_assignments,
    fetch_token_course_contents,
    fetch_token_courses,
    fetch_token_grades,
    fetch_token_notifications,
    fetch_token_site_info,
)
from moodle_security import (
    MoodleAuthError,
    MoodleError,
    MoodleKeyError,
    MoodleNetworkError,
    MoodleParseError,
    MoodleSSRFError,
)
from moodle_service import (
    apply_moodle_course_sync,
    build_course_sync_preview_embed,
    build_todo_embed,
    match_moodle_courses_to_catalog,
)
from moodle_store import MoodleBinding, MoodleStore, default_moodle_store

logger = logging.getLogger(__name__)

# 官方 Moodle App 的 SSO 登入流程：瀏覽器開啟後以學校 SSO 登入，
# confirmed=1 會顯示可複製的 moodlemobile://token=... 連結。
MOODLE_SSO_LAUNCH_URL = (
    f"{MOODLE_BASE_URL}/admin/tool/mobile/launch.php"
    "?service=moodle_mobile_app&passport=dcbot&urlscheme=dcbot&confirmed=1"
)


def format_moodle_error_message(exc: Exception) -> str:
    """依錯誤類型產出清楚、可行動的提示訊息（絕不輸出 token）。"""
    if isinstance(exc, MoodleSSRFError):
        return (
            f"🚫 **網址安全檢查未通過**\n{exc}\n"
            f"👉 請確認複製的是 `{MOODLE_BASE_URL}` 開頭的 `https://` 網址。"
        )
    if isinstance(exc, MoodleAuthError):
        return (
            f"🔑 **Moodle 憑證驗證失敗**\n{exc}\n"
            "👉 請到 `/設定` → 綁定 Moodle 重新用 SSO 登入綁定。"
        )
    if isinstance(exc, MoodleParseError):
        return (
            f"📄 **Moodle 回應解析失敗**\n{exc}\n"
            "👉 請稍後再試；若持續發生，請到 `/設定` → 綁定 Moodle 重新 SSO 綁定。"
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
    """建構 Moodle 綁定與狀態面板 Embed（統一 SSO 登入）。"""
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
            name="🎓 SSO 登入綁定",
            value=(
                "1. 點 **「🎓 開啟 SSO 登入頁」**，用學校帳號登入（已登入會直接跳到下一步）\n"
                "2. 頁面出現「若應用程式沒有自動開啟，請點選這裡」時**不要點**，對它**右鍵／長按 → 複製連結**（dcbot://token=...）\n"
                "3. 回來點 **「📋 貼上 SSO Token 連結」** 貼上即可\n"
                "📱 **手機使用者**：點 **「🌐 手機綁定網頁」**，開專屬網頁登入完成綁定，不用複製連結。\n"
                "🔒 密碼只在學校 SSO 頁面輸入；Token 會自動加密保存，之後不用再登入。\n"
                "✨ *支援：/moodle 全功能、作業繳交狀態、修課同步、死線提醒。*"
            ),
            inline=False,
        )
    else:
        reminder_label = "🔔 開啟（24h／3h 到期私訊，凌晨靜音合併）" if binding.reminders_enabled else "🔕 關閉"
        embed = discord.Embed(
            title="🔗 Moodle 綁定管理",
            description="你的 Moodle Token 已加密保存，隨時可重新 SSO 綁定或解除綁定。",
            color=discord.Color.green(),
        )
        embed.add_field(name="📌 綁定方式", value="🎓 SSO 登入（Token 自動加密保存）", inline=False)
        if binding.moodle_fullname:
            embed.add_field(name="👤 Moodle 帳號", value=binding.moodle_fullname, inline=True)
        embed.add_field(name="⏰ 死線提醒", value=reminder_label, inline=False)
        embed.add_field(name="🌐 站台", value=f"`{binding.base_url}`", inline=True)

    embed.set_footer(text="憑證皆經 Fernet 加密保存｜僅你本人可見")
    return embed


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
                secret=token,
                base_url=MOODLE_BASE_URL,
                moodle_userid=moodle_uid,
                moodle_fullname=fullname,
            )
        except Exception as exc:
            await interaction.followup.send(format_moodle_error_message(exc), ephemeral=True)
            return

        msg = (
            "✅ **SSO 綁定成功！**\n"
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
    """/設定 → 🔗 綁定 Moodle 互動面板（SSO 登入、修課同步、解除綁定）。"""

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
        # 統一 SSO 登入：開啟登入頁 → 複製連結 → 貼上，Token 自動加密保存
        sso_link = discord.ui.Button(
            label="🎓 開啟 SSO 登入頁",
            style=discord.ButtonStyle.link,
            url=MOODLE_SSO_LAUNCH_URL,
            row=0,
        )
        self.add_item(sso_link)

        sso_btn = discord.ui.Button(
            label="📋 貼上 SSO Token 連結",
            style=discord.ButtonStyle.success,
            row=0,
        )
        sso_btn.callback = self._on_bind_sso
        self.add_item(sso_btn)

        web_btn = discord.ui.Button(
            label="🌐 手機綁定網頁",
            style=discord.ButtonStyle.primary,
            row=1,
        )
        web_btn.callback = self._on_bind_web
        self.add_item(web_btn)

        if binding is not None:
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

    async def _on_bind_sso(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        await interaction.response.send_modal(
            MoodleSsoModal(store=self.store, parent_view=self)
        )

    async def _on_bind_web(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        from bind_codes import default_bind_code_store
        from mcp_admin import tunnel_manager

        if not (tunnel_manager.running and tunnel_manager.url):
            await interaction.response.send_message(
                "🌐 手機綁定網頁需要主機 tunnel 先開啟。請管理員先用 `/mcp` →「🚀 產生 URL」開啟後再試，"
                "或先用上方「🎓 開啟 SSO 登入頁」＋「📋 貼上 SSO Token 連結」綁定。",
                ephemeral=True,
            )
            return
        code = default_bind_code_store.issue(interaction.user.id)
        bind_url = f"{tunnel_manager.url}/bind?code={code}"
        view = discord.ui.View(timeout=600)
        view.add_item(
            discord.ui.Button(
                label="🌐 開啟手機綁定網頁",
                style=discord.ButtonStyle.link,
                url=bind_url,
            )
        )
        await interaction.response.send_message(
            "📱 點下方按鈕用手機開啟綁定網頁，照步驟登入學校 SSO 即可完成綁定，不用複製連結。\n"
            "⚠️ 連結 **10 分鐘內有效、只能用一次**，請勿分享給別人。",
            view=view,
            ephemeral=True,
        )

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
        if binding is None or not binding.moodle_userid:
            await interaction.followup.send(
                "⚠️ 尚未完成 SSO 綁定，請先點「🎓 開啟 SSO 登入頁」綁定後再同步。",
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
        embed = build_todo_embed(events, now=now, days=self.days)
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


def _sort_courses_recent(courses: list[MoodleCourse]) -> list[MoodleCourse]:
    """選課排序：可見課程優先，再依結束／開始日期新到舊（最近學期在前）。"""
    return sorted(
        courses,
        key=lambda c: (c.visible, c.enddate, c.startdate),
        reverse=True,
    )


def _embed_lines(title: str, lines: list[str], *, footer: str = "") -> discord.Embed:
    """把長清單塞進 embed description，超過上限截斷並註明剩餘筆數。"""
    embed = discord.Embed(title=title, color=discord.Color.blurple())
    if not lines:
        embed.description = "目前沒有資料。"
    else:
        shown: list[str] = []
        total = 0
        for line in lines:
            if total + len(line) + 1 > 3800:
                break
            shown.append(line)
            total += len(line) + 1
        embed.description = "\n".join(shown)
        hidden = len(lines) - len(shown)
        if hidden > 0:
            embed.description += f"\n…（另有 {hidden} 筆未顯示）"
    embed.set_footer(text=footer or "僅你本人可見")
    return embed


def build_moodle_hub_embed(binding: MoodleBinding) -> discord.Embed:
    embed = discord.Embed(
        title="🎓 Moodle 中心",
        description=(
            "🎓 SSO 綁定"
            + (f"｜{binding.moodle_fullname}" if binding.moodle_fullname else "")
            + "\n點下方按鈕查看修課、成績、通知、作業與課程檔案。待辦死線請用 `/待辦`。"
        ),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="僅你本人可見")
    return embed


class MoodleCourseSelectView(discord.ui.View):
    """成績／課程檔案／作業分析選課下拉（最多 25 門，最近學期優先）。"""

    def __init__(
        self,
        author_id: int,
        courses: list[MoodleCourse],
        *,
        purpose: str,
        store: MoodleStore = default_moodle_store,
        timeout: float | None = 300.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.purpose = purpose
        self.store = store
        self.courses = {c.course_id: c for c in courses}
        label = {"grades": "成績", "files": "課程檔案", "analysis": "作業分析"}.get(purpose, "課程檔案")
        select = discord.ui.Select(
            placeholder=f"選擇要看{label}的課程（最近學期優先）",
            options=[
                discord.SelectOption(
                    label=(c.fullname or c.shortname or str(c.course_id))[:100],
                    value=str(c.course_id),
                    description=(c.shortname or "")[:100] or None,
                )
                for c in courses[:25]
            ],
            row=0,
        )
        select.callback = self._on_select
        self.add_item(select)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此面板。", ephemeral=True)
            return
        values = interaction.data.get("values") if isinstance(interaction.data, dict) else []
        if not values:
            return
        course_id = int(values[0])
        course = self.courses.get(course_id)
        course_name = (course.fullname or course.shortname) if course else str(course_id)
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        binding = self.store.get_binding(uid)
        if binding is None or not binding.moodle_userid:
            await interaction.followup.send(
                "⚠️ 尚未完成 SSO 綁定，請先到 `/設定` → 綁定 Moodle 完成 SSO 綁定。",
                ephemeral=True,
            )
            return
        try:
            token = self.store.get_decrypted_secret(uid)
            if self.purpose == "analysis":
                assignments = await fetch_token_assignments(
                    token, [course_id], base_url=binding.base_url
                )
                assignments = [a for a in assignments if a.get("id")]
                if not assignments:
                    await interaction.followup.send(
                        f"「{course_name}」目前沒有可分析的作業。", ephemeral=True
                    )
                    return
                view = MoodleAssignmentSelectView(
                    interaction.user.id,
                    course_id=course_id,
                    course_name=course_name,
                    assignments=assignments,
                    store=self.store,
                )
                note = (
                    f"「{course_name}」共 {len(assignments)} 份作業，"
                    f"下拉只列前 {min(len(assignments), 25)} 份，選一份開始分析："
                    if len(assignments) > 25
                    else f"「{course_name}」共 {len(assignments)} 份作業，選一份開始分析："
                )
                await interaction.followup.send(note, view=view, ephemeral=True)
                return
            if self.purpose == "grades":
                grades = await fetch_token_grades(
                    token, course_id, binding.moodle_userid, base_url=binding.base_url
                )
                lines = []
                for g in grades:
                    score = g["gradeformatted"] or "—"
                    pct = f"（{g['percentageformatted']}）" if g["percentageformatted"] else ""
                    line = f"• **{g['itemname']}**：{score}{pct}"
                    if g["feedback"]:
                        line += f"\n　💬 {g['feedback'][:200]}"
                    lines.append(line)
                embed = _embed_lines(f"📊 成績｜{course_name}"[:256], lines)
            else:
                sections = await fetch_token_course_contents(
                    token, course_id, base_url=binding.base_url
                )
                lines = []
                for section in sections:
                    if not section["modules"]:
                        continue
                    lines.append(f"**{section['name']}**")
                    for m in section["modules"]:
                        files = f"｜📎 {m['file_count']} 個檔案" if m["file_count"] else ""
                        name = f"[{m['name']}]({m['url']})" if m["url"] else m["name"]
                        lines.append(f"• {name}（{m['modname']}）{files}")
                        for fname in m["files"][:5]:
                            lines.append(f"　- {fname}")
                        if len(m["files"]) > 5:
                            lines.append(f"　- …另有 {len(m['files']) - 5} 個檔案")
                embed = _embed_lines(
                    f"📁 課程檔案｜{course_name}"[:256],
                    lines,
                    footer="點教材名稱開啟 Moodle 頁面下載｜僅你本人可見",
                )
        except Exception as exc:
            await interaction.followup.send(format_moodle_error_message(exc), ephemeral=True)
            return
        await interaction.followup.send(embed=embed, ephemeral=True)


class MoodleHubView(discord.ui.View):
    """/moodle 中心面板：修課清單、成績、通知、作業總覽、課程檔案、作業分析。"""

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

        buttons = [
            ("📚 修課清單", self._on_courses, 0),
            ("📊 成績", self._on_grades, 0),
            ("📢 通知", self._on_notifications, 0),
            ("📝 作業總覽", self._on_assignments, 1),
            ("📁 課程檔案", self._on_files, 1),
            ("🤖 作業分析", self._on_analysis, 1),
            ("🔗 管理綁定", self._on_manage, 2),
        ]
        for label, callback, row in buttons:
            btn = discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.secondary if "管理" in label else discord.ButtonStyle.primary,
                row=row,
            )
            btn.callback = callback
            self.add_item(btn)

    async def _ensure_author(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此面板。", ephemeral=True)
            return False
        return True

    async def _require_token(self, interaction: discord.Interaction):
        """回傳 (binding, token)；未綁定時提示並回傳 (None, None)。"""
        uid = str(interaction.user.id)
        binding = self.store.get_binding(uid)
        if binding is None or not binding.moodle_userid:
            await interaction.followup.send(
                "⚠️ 尚未完成 SSO 綁定，請點「🔗 管理綁定」完成 SSO 綁定。",
                ephemeral=True,
            )
            return None, None
        return binding, self.store.get_decrypted_secret(uid)

    async def _fetch_courses(self, binding, token: str) -> list[MoodleCourse]:
        courses = await fetch_token_courses(
            token, binding.moodle_userid, base_url=binding.base_url
        )
        return _sort_courses_recent(courses)

    async def _on_courses(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        binding, token = await self._require_token(interaction)
        if binding is None:
            return
        try:
            courses = await self._fetch_courses(binding, token)
        except Exception as exc:
            await interaction.followup.send(format_moodle_error_message(exc), ephemeral=True)
            return
        lines = [
            f"• **{c.fullname or c.shortname}**" + (f"（{c.shortname}）" if c.shortname else "")
            for c in courses
        ]
        embed = _embed_lines(f"📚 修課清單（共 {len(courses)} 門）", lines)
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def _on_grades(self, interaction: discord.Interaction) -> None:
        await self._course_picker(interaction, purpose="grades")

    async def _on_files(self, interaction: discord.Interaction) -> None:
        await self._course_picker(interaction, purpose="files")

    async def _on_analysis(self, interaction: discord.Interaction) -> None:
        await self._course_picker(interaction, purpose="analysis")

    async def _course_picker(self, interaction: discord.Interaction, *, purpose: str) -> None:
        if not await self._ensure_author(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        binding, token = await self._require_token(interaction)
        if binding is None:
            return
        try:
            courses = await self._fetch_courses(binding, token)
        except Exception as exc:
            await interaction.followup.send(format_moodle_error_message(exc), ephemeral=True)
            return
        if not courses:
            await interaction.followup.send("目前讀不到修課清單。", ephemeral=True)
            return
        view = MoodleCourseSelectView(
            interaction.user.id, courses, purpose=purpose, store=self.store
        )
        note = (
            f"共 {len(courses)} 門課，下拉只列最近 {min(len(courses), 25)} 門。"
            if len(courses) > 25
            else f"共 {len(courses)} 門課。"
        )
        await interaction.followup.send(note, view=view, ephemeral=True)

    async def _on_notifications(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        binding, token = await self._require_token(interaction)
        if binding is None:
            return
        try:
            notifications = await fetch_token_notifications(
                token, binding.moodle_userid, limit=10, base_url=binding.base_url
            )
        except Exception as exc:
            await interaction.followup.send(format_moodle_error_message(exc), ephemeral=True)
            return
        lines = []
        for n in notifications:
            when = n["timecreated"].strftime("%m/%d %H:%M") if n["timecreated"] else ""
            unread = "" if n["read"] else "🔴 "
            subject = f"[{n['subject']}]({n['contexturl']})" if n["contexturl"] else n["subject"]
            line = f"• {unread}**{subject}**" + (f"（{when}）" if when else "")
            if n["message"]:
                line += f"\n　{n['message'][:200]}"
            lines.append(line)
        embed = _embed_lines("📢 Moodle 通知（最新 10 則）", lines)
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def _on_assignments(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_author(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        binding, token = await self._require_token(interaction)
        if binding is None:
            return
        try:
            courses = await self._fetch_courses(binding, token)
            assignments = await fetch_token_assignments(
                token, [c.course_id for c in courses], base_url=binding.base_url
            )
        except Exception as exc:
            await interaction.followup.send(format_moodle_error_message(exc), ephemeral=True)
            return
        now = datetime.now(TAIPEI_TZ)
        upcoming = [a for a in assignments if a["duedate"] is None or a["duedate"] >= now]
        lines = []
        for a in upcoming[:20]:
            due = a["duedate"].strftime("%Y/%m/%d %H:%M") if a["duedate"] else "無截止時間"
            line = f"• **{a['name']}**｜{a['course_name']}\n　⏰ 截止 {due}"
            if a["cutoffdate"]:
                line += f"｜最後繳交 {a['cutoffdate'].strftime('%Y/%m/%d %H:%M')}"
            lines.append(line)
        embed = _embed_lines(
            f"📝 作業總覽（未到期 {len(upcoming)} 項）",
            lines,
            footer="只顯示未到期作業，最多 20 項｜僅你本人可見",
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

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


_ANALYZABLE_EXTS = {".pdf", ".txt", ".md", ".markdown", ".docx"}
_MAX_ANALYSIS_ATTACHMENTS = 3


def _build_assignment_analysis_prompt(
    detail: dict[str, Any],
    attachment_texts: list[tuple[str, str]],
    pdf_filenames: list[str],
) -> str:
    """組作業分析 prompt（只含作業內容，絕不含 token 或 fileurl）。"""
    due = detail["duedate"].strftime("%Y/%m/%d %H:%M") if detail.get("duedate") else "未說明"
    cutoff = (
        detail["cutoffdate"].strftime("%Y/%m/%d %H:%M") if detail.get("cutoffdate") else "未說明"
    )
    parts = [
        "你是一位大學課程助教，請分析以下 Moodle 作業，用繁體中文回答。",
        "只根據提供的作業說明與附件內容分析；資料沒提到的就寫「未說明」，不要臆測。",
        "請依序輸出四個段落（用 Markdown 標題）：",
        "## 📌 題目要求",
        "## 📤 繳交格式與截止",
        "## 🪜 解題步驟",
        "## ⚠️ 注意事項",
        "解題步驟請給方法與思路引導，不要直接寫出可直接繳交的完整答案。",
        "",
        f"課程：{detail.get('course_name') or '未命名課程'}",
        f"作業：{detail.get('name') or '未命名作業'}",
        f"截止時間：{due}（Asia/Taipei）",
        f"最後繳交時間：{cutoff}（Asia/Taipei）",
        "",
        "【作業說明】",
        detail.get("intro") or "（作業頁面沒有文字說明）",
    ]
    for filename, text in attachment_texts:
        parts.extend(["", f"【附件：{filename}】", text[:20000]])
    if pdf_filenames:
        parts.extend(
            ["", "另有 PDF 附件已一併附上供閱讀：" + "、".join(pdf_filenames)]
        )
    return "\n".join(parts)


def _split_analysis_embeds(title: str, text: str, *, footer: str) -> list[discord.Embed]:
    """把長分析切成多個 embed（description 上限內），最多 4 個。"""
    chunks: list[str] = []
    remaining = text.strip()
    while remaining and len(chunks) < 4:
        if len(remaining) <= 3800:
            chunks.append(remaining)
            break
        cut = remaining.rfind("\n", 0, 3800)
        if cut < 1000:
            cut = 3800
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining and chunks:
        chunks[-1] = chunks[-1][:3700] + "\n…（分析過長，已截斷）"
    embeds = []
    for idx, chunk in enumerate(chunks or ["（沒有分析結果）"]):
        embed = discord.Embed(
            title=title if idx == 0 else f"{title}（續 {idx + 1}）",
            description=chunk,
            color=discord.Color.blurple(),
        )
        embed.set_footer(text=footer)
        embeds.append(embed)
    return embeds


class MoodleAssignmentSelectView(discord.ui.View):
    """作業分析：選一份作業後抓說明與附件，交給 Gemini 分析。"""

    def __init__(
        self,
        author_id: int,
        *,
        course_id: int,
        course_name: str,
        assignments: list[dict[str, Any]],
        store: MoodleStore = default_moodle_store,
        timeout: float | None = 300.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.course_id = course_id
        self.course_name = course_name
        self.store = store
        self.assignments = {a["id"]: a for a in assignments}
        select = discord.ui.Select(
            placeholder="選擇要分析的作業",
            options=[
                discord.SelectOption(
                    label=a["name"][:100],
                    value=str(a["id"]),
                    description=(
                        f"截止 {a['duedate'].strftime('%Y/%m/%d %H:%M')}"
                        if a.get("duedate")
                        else "無截止時間"
                    )[:100],
                )
                for a in assignments[:25]
            ],
            row=0,
        )
        select.callback = self._on_select
        self.add_item(select)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("只有原始使用者可操作此面板。", ephemeral=True)
            return
        values = interaction.data.get("values") if isinstance(interaction.data, dict) else []
        if not values:
            return
        assignment_id = int(values[0])
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        binding = self.store.get_binding(uid)
        if binding is None or not binding.moodle_userid:
            await interaction.followup.send(
                "⚠️ 尚未完成 SSO 綁定，請先到 `/設定` → 綁定 Moodle 完成 SSO 綁定。",
                ephemeral=True,
            )
            return

        try:
            token = self.store.get_decrypted_secret(uid)
            detail = await fetch_token_assignment_detail(
                token, self.course_id, assignment_id, base_url=binding.base_url
            )
            if detail is None:
                await interaction.followup.send("找不到這份作業，可能已被老師移除。", ephemeral=True)
                return

            attachment_texts: list[tuple[str, str]] = []
            pdf_attachments: list[tuple[bytes, str]] = []
            pdf_filenames: list[str] = []
            used_names: list[str] = []
            skipped_names: list[str] = []
            for att in detail["attachments"][:_MAX_ANALYSIS_ATTACHMENTS]:
                filename = att["filename"]
                ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
                if ext not in _ANALYZABLE_EXTS or not att.get("fileurl"):
                    skipped_names.append(filename)
                    continue
                if att.get("filesize") and att["filesize"] > MAX_ATTACHMENT_BYTES:
                    skipped_names.append(filename)
                    continue
                try:
                    raw = await download_moodle_file(token, att["fileurl"])
                except Exception:
                    logger.debug("作業附件下載失敗（略過）：%s", filename)
                    skipped_names.append(filename)
                    continue
                try:
                    from file_reader import parse_uploaded_file

                    parsed = parse_uploaded_file(
                        filename, raw, content_type=att.get("mimetype") or None
                    )
                except Exception:
                    logger.debug("作業附件解析失敗（略過）：%s", filename)
                    skipped_names.append(filename)
                    continue
                if parsed.kind == "pdf" and parsed.raw_bytes:
                    pdf_attachments.append((parsed.raw_bytes, parsed.mime_type))
                    pdf_filenames.append(filename)
                elif parsed.kind == "text" and parsed.text_content:
                    attachment_texts.append((filename, parsed.text_content))
                else:
                    skipped_names.append(filename)
                    continue
                used_names.append(filename)
            for att in detail["attachments"][_MAX_ANALYSIS_ATTACHMENTS:]:
                skipped_names.append(att["filename"])

            prompt = _build_assignment_analysis_prompt(detail, attachment_texts, pdf_filenames)
            from gemini_client import generate_text

            reply = await generate_text(prompt, attachments=pdf_attachments or None)
        except Exception as exc:
            await interaction.followup.send(format_moodle_error_message(exc), ephemeral=True)
            return

        if not reply or not reply.strip():
            await interaction.followup.send(
                "⚠️ Gemini 暫時無法回覆（額度限流或模型忙碌），請稍後再試。", ephemeral=True
            )
            return

        footer_parts = ["🤖 Gemini 分析，僅供參考"]
        if used_names:
            footer_parts.append("已讀附件：" + "、".join(used_names))
        if skipped_names:
            footer_parts.append("未讀附件：" + "、".join(skipped_names[:5]))
        footer_parts.append("僅你本人可見")
        embeds = _split_analysis_embeds(
            f"🤖 作業分析｜{detail['name']}"[:256],
            reply,
            footer="｜".join(footer_parts)[:2048],
        )
        await interaction.followup.send(embeds=embeds, ephemeral=True)
