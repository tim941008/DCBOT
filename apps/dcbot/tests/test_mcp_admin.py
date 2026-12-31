"""MCP 設定面板測試：KEY 格式、.env 寫入、ngrok tunnel、權限判斷。"""
from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from mcp_admin import (
    generate_mcp_key,
    is_mcp_admin,
    mask_key,
    read_env_value,
    upsert_env_values,
)


class TestMcpAdmin(unittest.TestCase):
    def test_key_format_matches_server_generate_key(self):
        key = generate_mcp_key()
        # secrets.token_urlsafe(32)：43 字元 URL-safe
        self.assertRegex(key, r"^[A-Za-z0-9_-]{43}$")
        self.assertNotEqual(key, generate_mcp_key())

    def test_upsert_preserves_other_lines(self):
        with tempfile.TemporaryDirectory() as td:
            env = Path(td) / ".env"
            env.write_text("# comment\nDISCORD_TOKEN=abc\nMCP_API_KEY=old\nOTHER=1\n", encoding="utf-8")
            upsert_env_values(env, {"MCP_API_KEY": "newkey", "MCP_DEFAULT_USER_ID": "123"})
            text = env.read_text(encoding="utf-8")
            self.assertIn("# comment", text)
            self.assertIn("DISCORD_TOKEN=abc", text)
            self.assertIn("OTHER=1", text)
            self.assertEqual(read_env_value(env, "MCP_API_KEY"), "newkey")
            self.assertEqual(read_env_value(env, "MCP_DEFAULT_USER_ID"), "123")
            self.assertEqual(text.count("MCP_API_KEY="), 1)

    def test_upsert_creates_file(self):
        with tempfile.TemporaryDirectory() as td:
            env = Path(td) / "sub" / ".env"
            upsert_env_values(env, {"MCP_API_KEY": "k"})
            self.assertEqual(read_env_value(env, "MCP_API_KEY"), "k")

    def test_admin_permission(self):
        self.assertTrue(is_mcp_admin(111, "111"))
        self.assertFalse(is_mcp_admin(222, "111"))
        self.assertFalse(is_mcp_admin(111, ""))
        self.assertTrue(is_mcp_admin(222, "", guild_administrator=True))
        self.assertTrue(is_mcp_admin(222, "", is_bot_owner=True))

    def test_mask_key(self):
        self.assertEqual(mask_key("abcdefgh"), "••••efgh")
        self.assertNotIn("abcd", mask_key("abcdefgh"))


if __name__ == "__main__":
    unittest.main()


class TestMcpKeyStore(unittest.TestCase):
    def _store(self, td):
        from mcp_keys import McpKeyStore
        return McpKeyStore(path=Path(td) / "mcp_keys.json")

    def test_hash_only_storage_and_resolve(self):
        from mcp_keys import hash_mcp_key
        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            key = store.issue_key(111)
            raw = (Path(td) / "mcp_keys.json").read_text(encoding="utf-8")
            self.assertNotIn(key, raw)  # 明文不落地
            self.assertIn(hash_mcp_key(key), raw)
            self.assertEqual(store.resolve_key(key)[0], "111")
            self.assertIsNone(store.resolve_key("wrong-key"))

    def test_user_isolation_and_regen_invalidates_old(self):
        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            key_a = store.issue_key(111)
            key_b = store.issue_key(222)
            self.assertEqual(store.resolve_key(key_a)[0], "111")
            self.assertEqual(store.resolve_key(key_b)[0], "222")
            fp_a = store.resolve_key(key_a)[1]
            self.assertTrue(store.validate_subject("111", fp_a))
            new_a = store.issue_key(111)  # 重新產生
            self.assertIsNone(store.resolve_key(key_a))       # 舊 key 立即失效
            self.assertFalse(store.validate_subject("111", fp_a))  # 舊 OAuth token 失效
            self.assertEqual(store.resolve_key(new_a)[0], "111")
            self.assertEqual(store.resolve_key(key_b)[0], "222")  # B 不受影響


class _FakeUser:
    def __init__(self, uid, *, fail=False):
        self.id = uid
        self.fail = fail
        self.sent = []

    async def send(self, text):
        if self.fail:
            raise RuntimeError("Cannot send messages to this user")
        self.sent.append(text)


class _FakeBot:
    def __init__(self, users):
        self.users = users  # {int uid: _FakeUser}

    def get_user(self, uid):
        return self.users.get(uid)

    async def fetch_user(self, uid):
        return self.users[uid]


class TestTunnelUrlNotifier(unittest.IsolatedAsyncioTestCase):
    OLD = "https://old-words.ngrok-free.dev"
    NEW = "https://new-words.ngrok-free.dev"

    def _setup(self, td, users, *, seed=None, debounce=0.0):
        from mcp_admin import TunnelUrlNotifier, TunnelUrlStateStore
        from mcp_keys import McpKeyStore

        key_store = McpKeyStore(path=Path(td) / "mcp_keys.json")
        for uid in users:
            key_store.issue_key(uid)
        state = TunnelUrlStateStore(path=Path(td) / "mcp_tunnel_state.json")
        if seed:
            state.save(url=seed, notified_url=seed)
        bot = _FakeBot(users)
        notifier = TunnelUrlNotifier(
            bot, state_store=state, key_store=key_store, debounce_seconds=debounce
        )
        return notifier, state, key_store

    async def test_url_change_notifies_all_key_holders(self):
        with tempfile.TemporaryDirectory() as td:
            users = {111: _FakeUser(111), 222: _FakeUser(222)}
            notifier, state, _ = self._setup(td, users, seed=self.OLD)
            result = await notifier.notify_now(self.NEW)
            self.assertEqual((result["sent"], result["failed"]), (2, 0))
            for user in users.values():
                self.assertEqual(len(user.sent), 1)
                self.assertIn(f"{self.NEW}/mcp", user.sent[0])
                self.assertIn("KEY 不用換", user.sent[0])
                self.assertIn("ChatGPT", user.sent[0])
            self.assertEqual(state.load()["notified_url"], self.NEW)

    async def test_same_url_not_notified_again(self):
        with tempfile.TemporaryDirectory() as td:
            users = {111: _FakeUser(111)}
            notifier, _, _ = self._setup(td, users, seed=self.NEW)
            result = await notifier.notify_now(self.NEW)
            self.assertEqual(result["skipped"], "already_notified")
            self.assertEqual(users[111].sent, [])

    async def test_first_run_records_without_notifying(self):
        with tempfile.TemporaryDirectory() as td:
            users = {111: _FakeUser(111)}
            notifier, state, _ = self._setup(td, users)  # 無舊紀錄
            result = await notifier.notify_now(self.NEW)
            self.assertEqual(result["skipped"], "first_run")
            self.assertEqual(users[111].sent, [])
            self.assertEqual(state.load(), {"url": self.NEW, "notified_url": self.NEW})
            # 之後真的換網址就會通知
            newer = "https://even-newer.ngrok-free.dev"
            result2 = await notifier.notify_now(newer)
            self.assertEqual(result2["sent"], 1)
            self.assertIn(f"{newer}/mcp", users[111].sent[0])

    async def test_dm_failure_does_not_interrupt_others(self):
        with tempfile.TemporaryDirectory() as td:
            users = {111: _FakeUser(111, fail=True), 222: _FakeUser(222)}
            notifier, state, _ = self._setup(td, users, seed=self.OLD)
            result = await notifier.notify_now(self.NEW)
            self.assertEqual((result["sent"], result["failed"]), (1, 1))
            self.assertEqual(len(users[222].sent), 1)
            # 失敗者不造成重發：已標記通知
            self.assertEqual(state.load()["notified_url"], self.NEW)
            again = await notifier.notify_now(self.NEW)
            self.assertEqual(again["skipped"], "already_notified")

    async def test_debounce_only_latest_url_sent(self):
        import asyncio

        with tempfile.TemporaryDirectory() as td:
            users = {111: _FakeUser(111)}
            notifier, _, _ = self._setup(td, users, seed=self.OLD, debounce=0.05)
            notifier.schedule("https://first-new.ngrok-free.dev")
            notifier.schedule(self.NEW)  # 連續重啟，只發最新
            await asyncio.sleep(0.2)
            self.assertEqual(len(users[111].sent), 1)
            self.assertIn(f"{self.NEW}/mcp", users[111].sent[0])

    async def test_list_user_ids_and_state_persistence(self):
        with tempfile.TemporaryDirectory() as td:
            users = {111: _FakeUser(111), 222: _FakeUser(222)}
            _, state, key_store = self._setup(td, users, seed=self.OLD)
            self.assertEqual(key_store.list_user_ids(), ["111", "222"])
            self.assertEqual(state.load(), {"url": self.OLD, "notified_url": self.OLD})

    async def test_running_tunnel_start_does_not_refire_callback(self):
        from mcp_admin import NgrokTunnelManager

        manager = NgrokTunnelManager()
        fired = []
        manager.on_url = fired.append
        manager.url = self.NEW

        class _Proc:
            returncode = None

        manager.proc = _Proc()  # type: ignore[assignment]
        self.assertEqual(await manager.start(), self.NEW)
        self.assertEqual(fired, [])


class TestNgrokTunnel(unittest.IsolatedAsyncioTestCase):
    def _config(self, td):
        from mcp_admin import TunnelConfigStore
        return TunnelConfigStore(config_path=Path(td) / "cfg.json", token_path=Path(td) / "token")

    def test_legacy_kind_field_ignored(self):
        import json, os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NGROK_DOMAIN", None); os.environ.pop("NGROK_AUTHTOKEN", None)
            cfg = self._config(td)
            # 舊設定檔的 kind 欄位相容忽略，不報錯；只用 ngrok
            cfg.config_path.write_text(json.dumps({"kind": "cloudflare", "ngrok_domain": "abc.ngrok-free.dev"}), encoding="utf-8")
            self.assertEqual(cfg.ngrok_domain, "abc.ngrok-free.dev")
            cfg.set_ngrok_domain("xyz.ngrok-free.dev")
            self.assertEqual(self._config(td).ngrok_domain, "xyz.ngrok-free.dev")

    def test_domain_normalize_and_token_storage_masked(self):
        import os, stat
        from unittest.mock import patch
        from mcp_admin import mask_key, normalize_ngrok_domain
        self.assertEqual(normalize_ngrok_domain("https://abc-def.ngrok-free.dev/mcp"), "abc-def.ngrok-free.dev")
        self.assertEqual(normalize_ngrok_domain("not a domain"), "")
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NGROK_AUTHTOKEN", None); os.environ.pop("NGROK_DOMAIN", None)
            cfg = self._config(td)
            cfg.save_ngrok_token("secret-token-1234")
            cfg.set_ngrok_domain("abc.ngrok-free.dev")
            self.assertEqual(cfg.ngrok_token(), "secret-token-1234")
            self.assertEqual(mask_key(cfg.ngrok_token()), "••••1234")
            self.assertNotIn("secret", mask_key(cfg.ngrok_token()))
            self.assertEqual(stat.S_IMODE(cfg.token_path.stat().st_mode), 0o600)
            with self.assertRaises(ValueError):
                cfg.save_ngrok_token("short")

    async def test_facade_ngrok_only_url_assembly(self):
        import os
        from unittest.mock import patch
        from mcp_admin import TunnelManager
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NGROK_AUTHTOKEN", None); os.environ.pop("NGROK_DOMAIN", None)
            cfg = self._config(td)
            cfg.save_ngrok_token("secret-token-1234")
            cfg.set_ngrok_domain("abc.ngrok-free.dev")
            mgr = TunnelManager(config=cfg)
            self.assertEqual(mgr.kind, "ngrok")
            self.assertIs(mgr.active, mgr.ngrok)
            self.assertFalse(hasattr(mgr, "cloudflare"))
            self.assertEqual(mgr.ngrok.fixed_url, "https://abc.ngrok-free.dev")
            self.assertIsNone(mgr.url)
            self.assertEqual(mgr.display_url, "https://abc.ngrok-free.dev")
            self.assertEqual(f"{mgr.display_url}/mcp", "https://abc.ngrok-free.dev/mcp")
            self.assertEqual(mgr.missing_config, "")

    async def test_ngrok_start_requires_token_and_domain(self):
        import os
        from unittest.mock import patch
        from mcp_admin import NgrokTunnelManager
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NGROK_AUTHTOKEN", None); os.environ.pop("NGROK_DOMAIN", None)
            mgr = NgrokTunnelManager(config=self._config(td))
            with self.assertRaises(RuntimeError) as ctx:
                await mgr.start()
            self.assertIn("authtoken", str(ctx.exception))

    async def test_missing_ngrok_config_does_not_start_tunnel(self):
        import os
        from unittest.mock import AsyncMock, patch
        from mcp_admin import TunnelManager
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NGROK_AUTHTOKEN", None); os.environ.pop("NGROK_DOMAIN", None)
            mgr = TunnelManager(config=self._config(td))
            mgr.ngrok.start = AsyncMock(side_effect=AssertionError("缺設定不應啟動 tunnel"))
            self.assertIn("NGROK_AUTHTOKEN", mgr.missing_config)
            self.assertIn("NGROK_DOMAIN", mgr.missing_config)
            with self.assertRaises(RuntimeError) as ctx:
                await mgr.start()
            self.assertIn("NGROK_AUTHTOKEN", str(ctx.exception))
            self.assertIn("NGROK_DOMAIN", str(ctx.exception))
            self.assertFalse(mgr.running)

    async def test_external_ngrok_tunnel_adopted_not_double_started(self):
        import os
        from unittest.mock import AsyncMock, patch
        import mcp_admin
        from mcp_admin import TunnelManager
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NGROK_AUTHTOKEN", None); os.environ.pop("NGROK_DOMAIN", None)
            cfg = self._config(td)
            cfg.save_ngrok_token("secret-token-1234")
            cfg.set_ngrok_domain("abc.ngrok-free.dev")
            mgr = TunnelManager(config=cfg)
            mgr.ngrok.start = AsyncMock(side_effect=AssertionError("已通就不應雙開"))
            fired = []
            mgr.on_url = fired.append
            with patch.object(mcp_admin, "probe_public_tunnel_health", return_value=True):
                url = await mgr.start()
            self.assertEqual(url, "https://abc.ngrok-free.dev")
            self.assertTrue(mgr.running)
            self.assertEqual(mgr.effective_kind, "ngrok")
            self.assertEqual(fired, ["https://abc.ngrok-free.dev"])
            await mgr.stop()  # 只解除沿用，不假裝停掉 host supervisor 的 tunnel
            self.assertFalse(mgr.running)

    def test_panel_embed_defaults_ngrok_fixed_copy(self):
        from mcp_admin import build_mcp_panel_embed
        embed = build_mcp_panel_embed(
            key_set=True, key_hint="1234", moodle_bound=True, healthy=True,
            tunnel_url="https://captive-imperfect-unmarked.ngrok-free.dev",
            is_admin=True, ngrok_token_hint="••••1234",
            ngrok_domain="captive-imperfect-unmarked.ngrok-free.dev",
        )
        text = "\n".join(f"{f.name} {f.value}" for f in embed.fields) + (embed.footer.text or "")
        self.assertIn("ngrok 固定網址", text)
        self.assertNotIn("Cloudflare", text)
        self.assertIn("https://captive-imperfect-unmarked.ngrok-free.dev/mcp", text)
        self.assertIn("網址固定不變", text)

    def test_panel_embed_shows_fixed_url_to_general_user(self):
        from mcp_admin import build_mcp_panel_embed
        embed = build_mcp_panel_embed(
            key_set=False, key_hint="", moodle_bound=False, healthy=False,
            tunnel_url="https://captive-imperfect-unmarked.ngrok-free.dev",
            is_admin=False,
        )
        text = "\n".join(f"{f.name} {f.value}" for f in embed.fields)
        self.assertIn("MCP URL（固定網址）", text)
        self.assertIn("```\nhttps://captive-imperfect-unmarked.ngrok-free.dev/mcp\n```", text)

    def test_panel_embed_missing_config_warns_without_fake_url(self):
        from mcp_admin import build_mcp_panel_embed
        for is_admin in (False, True):
            embed = build_mcp_panel_embed(
                key_set=False, key_hint="", moodle_bound=False, healthy=False,
                tunnel_url=None, is_admin=is_admin,
                missing_config="NGROK_AUTHTOKEN、NGROK_DOMAIN",
            )
            text = "\n".join(f"{f.name} {f.value}" for f in embed.fields)
            self.assertIn("⚠️", text)
            self.assertIn("NGROK_DOMAIN", text)
            self.assertNotIn("ngrok-free.dev/mcp", text)

    def test_key_issued_message_includes_fixed_url(self):
        from mcp_admin import build_mcp_key_issued_message
        msg = build_mcp_key_issued_message(
            "test-key-1234", "https://captive-imperfect-unmarked.ngrok-free.dev")
        self.assertIn("```\ntest-key-1234\n```", msg)
        self.assertIn("```\nhttps://captive-imperfect-unmarked.ngrok-free.dev/mcp\n```", msg)
        missing = build_mcp_key_issued_message("test-key-1234", None, missing_config="NGROK_DOMAIN")
        self.assertIn("⚠️", missing)
        self.assertNotIn("ngrok-free.dev", missing)

    def test_help_mcp_embed_shows_fixed_url_field(self):
        import os
        from unittest.mock import patch
        from ui_views import build_help_embed
        with patch.dict(os.environ, {"NGROK_DOMAIN": "captive-imperfect-unmarked.ngrok-free.dev"}):
            embed = build_help_embed("mcp")
        text = "\n".join(f"{f.name} {f.value}" for f in embed.fields)
        self.assertIn("MCP 固定網址", text)
        self.assertIn("```\nhttps://captive-imperfect-unmarked.ngrok-free.dev/mcp\n```", text)

    def test_env_token_and_domain_take_priority(self):
        import os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {
            "NGROK_AUTHTOKEN": "env-token-9999",
            "NGROK_DOMAIN": "captive-imperfect-unmarked.ngrok-free.dev",
        }):
            cfg = self._config(td)
            cfg.save_ngrok_token("file-token-1234")
            self.assertEqual(cfg.ngrok_token(), "env-token-9999")
            self.assertEqual(cfg.ngrok_domain, "captive-imperfect-unmarked.ngrok-free.dev")


class TestMcpTutorialVideo(unittest.IsolatedAsyncioTestCase):
    def _interaction(self):
        from unittest.mock import AsyncMock, MagicMock
        interaction = MagicMock()
        interaction.user.id = 111
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        return interaction

    async def test_send_tutorial_ephemeral_attaches_video(self):
        from mcp_tutorial import send_mcp_tutorial_ephemeral
        with tempfile.TemporaryDirectory() as td:
            video = Path(td) / "tutorial.mp4"
            video.write_bytes(b"fake-mp4")
            interaction = self._interaction()
            await send_mcp_tutorial_ephemeral(
                interaction,
                fixed_url="https://captive-imperfect-unmarked.ngrok-free.dev/mcp",
                video_path=video,
            )
            interaction.response.defer.assert_awaited_once_with(ephemeral=True)
            kwargs = interaction.followup.send.await_args.kwargs
            self.assertTrue(kwargs["ephemeral"])
            self.assertEqual(kwargs["file"].filename, "gemini-mcp-tutorial.mp4")
            self.assertIn("Customize", interaction.followup.send.await_args.args[0])

    async def test_send_tutorial_missing_video_falls_back_to_text(self):
        from mcp_tutorial import send_mcp_tutorial_ephemeral
        with tempfile.TemporaryDirectory() as td:
            interaction = self._interaction()
            await send_mcp_tutorial_ephemeral(
                interaction,
                fixed_url="https://captive-imperfect-unmarked.ngrok-free.dev/mcp",
                video_path=Path(td) / "missing.mp4",
            )
            kwargs = interaction.followup.send.await_args.kwargs
            self.assertTrue(kwargs["ephemeral"])
            self.assertNotIn("file", kwargs)
            text = interaction.followup.send.await_args.args[0]
            self.assertIn("文字步驟", text)
            self.assertIn("gemini.google.com", text)

    def _write_b64_parts(self, assets: Path, data: bytes, parts: int = 3) -> None:
        import base64
        import math

        assets.mkdir(parents=True, exist_ok=True)
        encoded = base64.b64encode(data).decode("ascii")
        chunk = math.ceil(len(encoded) / parts)
        for i in range(parts):
            piece = encoded[i * chunk:(i + 1) * chunk]
            wrapped = "\n".join(
                piece[j:j + 120] for j in range(0, len(piece), 120)
            )
            (assets / f"gemini-mcp-tutorial.b64.{i + 1:03d}").write_text(
                wrapped + "\n", encoding="ascii"
            )

    def _patched_video_constants(self, data: bytes):
        import hashlib
        from unittest.mock import patch

        import mcp_tutorial

        return (
            patch.object(mcp_tutorial, "MCP_TUTORIAL_VIDEO_SIZE", len(data)),
            patch.object(
                mcp_tutorial,
                "MCP_TUTORIAL_VIDEO_SHA256",
                hashlib.sha256(data).hexdigest(),
            ),
        )

    def test_load_video_assembles_b64_parts_and_uses_cache(self):
        from mcp_tutorial import load_mcp_tutorial_video

        data = b"fake-mp4-" * 500
        with tempfile.TemporaryDirectory() as td:
            assets = Path(td) / "assets"
            cache = Path(td) / ".cache" / "gemini-mcp-tutorial.mp4"
            self._write_b64_parts(assets, data)
            size_patch, sha_patch = self._patched_video_constants(data)
            with size_patch, sha_patch:
                loaded = load_mcp_tutorial_video(
                    assets_dir=assets, cache_path=cache
                )
                self.assertEqual(loaded, ("gemini-mcp-tutorial.mp4", data))
                self.assertEqual(cache.read_bytes(), data)
                # 快取有效時不再需要分割檔
                for part in assets.glob("*.b64.*"):
                    part.unlink()
                self.assertEqual(
                    load_mcp_tutorial_video(assets_dir=assets, cache_path=cache),
                    ("gemini-mcp-tutorial.mp4", data),
                )
                # 快取損壞且分割檔不在 → fallback None
                cache.write_bytes(b"corrupt")
                self.assertIsNone(
                    load_mcp_tutorial_video(assets_dir=assets, cache_path=cache)
                )

    def test_load_video_reassembles_when_cache_corrupt(self):
        from mcp_tutorial import load_mcp_tutorial_video

        data = b"reassemble-me" * 200
        with tempfile.TemporaryDirectory() as td:
            assets = Path(td) / "assets"
            cache = Path(td) / ".cache" / "gemini-mcp-tutorial.mp4"
            cache.parent.mkdir(parents=True)
            cache.write_bytes(b"stale")
            self._write_b64_parts(assets, data)
            size_patch, sha_patch = self._patched_video_constants(data)
            with size_patch, sha_patch:
                self.assertEqual(
                    load_mcp_tutorial_video(assets_dir=assets, cache_path=cache),
                    ("gemini-mcp-tutorial.mp4", data),
                )
            self.assertEqual(cache.read_bytes(), data)

    def test_load_video_fallback_on_missing_or_bad_parts(self):
        from mcp_tutorial import load_mcp_tutorial_video

        data = b"fake-mp4-" * 100
        with tempfile.TemporaryDirectory() as td:
            assets = Path(td) / "assets"
            cache = Path(td) / ".cache" / "gemini-mcp-tutorial.mp4"
            size_patch, sha_patch = self._patched_video_constants(data)
            with size_patch, sha_patch:
                # 完全沒有分割檔
                assets.mkdir(parents=True)
                self.assertIsNone(
                    load_mcp_tutorial_video(assets_dir=assets, cache_path=cache)
                )
                # 缺中間一檔（編號不連續）
                self._write_b64_parts(assets, data)
                (assets / "gemini-mcp-tutorial.b64.002").unlink()
                self.assertIsNone(
                    load_mcp_tutorial_video(assets_dir=assets, cache_path=cache)
                )
                # 內容損壞（雜湊不符）
                self._write_b64_parts(assets, b"other-bytes" * 100)
                self.assertIsNone(
                    load_mcp_tutorial_video(assets_dir=assets, cache_path=cache)
                )
                self.assertFalse(cache.exists())

    async def test_mcp_panel_has_tutorial_button(self):
        from unittest.mock import AsyncMock, patch
        import discord
        from mcp_admin import McpAdminView
        view = McpAdminView(111, is_admin=False)
        button = next(
            item for item in view.children
            if isinstance(item, discord.ui.Button) and item.label == "🎬 教學影片"
        )
        interaction = self._interaction()
        with patch("mcp_admin.send_mcp_tutorial_ephemeral", new=AsyncMock()) as send:
            await button.callback(interaction)
        send.assert_awaited_once()
        self.assertIn("fixed_url", send.await_args.kwargs)
