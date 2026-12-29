"""@機器人／私訊觸發 AI 對話的判斷、冷卻與 on_message 行為測試。"""
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot import CHAT_BUSY_TEXT, CHAT_GREETING, ChatCooldown, CourseTrackingCog, chat_trigger_text

BOT_ID = 111


class TriggerTextTests(unittest.TestCase):
    def test_dm_triggers_without_mention(self):
        self.assertEqual(
            chat_trigger_text("這週有什麼作業", is_dm=True, author_is_bot=False,
                              bot_user_id=BOT_ID, mentioned_ids=[]),
            "這週有什麼作業",
        )

    def test_guild_mention_triggers_and_strips(self):
        self.assertEqual(
            chat_trigger_text(f"<@{BOT_ID}> 幫我查課", is_dm=False, author_is_bot=False,
                              bot_user_id=BOT_ID, mentioned_ids=[BOT_ID, 222]),
            "幫我查課",
        )
        self.assertEqual(
            chat_trigger_text(f"<@!{BOT_ID}>查課", is_dm=False, author_is_bot=False,
                              bot_user_id=BOT_ID, mentioned_ids=[BOT_ID]),
            "查課",
        )

    def test_guild_without_mention_ignored(self):
        self.assertIsNone(
            chat_trigger_text("幫我查課", is_dm=False, author_is_bot=False,
                              bot_user_id=BOT_ID, mentioned_ids=[222])
        )

    def test_bot_message_ignored(self):
        self.assertIsNone(
            chat_trigger_text("hi", is_dm=True, author_is_bot=True,
                              bot_user_id=BOT_ID, mentioned_ids=[])
        )
        self.assertIsNone(
            chat_trigger_text(f"<@{BOT_ID}> hi", is_dm=False, author_is_bot=True,
                              bot_user_id=BOT_ID, mentioned_ids=[BOT_ID])
        )

    def test_empty_mention_is_empty_string(self):
        self.assertEqual(
            chat_trigger_text(f"<@{BOT_ID}>", is_dm=False, author_is_bot=False,
                              bot_user_id=BOT_ID, mentioned_ids=[BOT_ID]),
            "",
        )

    def test_other_mentions_kept(self):
        self.assertEqual(
            chat_trigger_text(f"<@{BOT_ID}> 問 <@222> 的課", is_dm=False,
                              author_is_bot=False, bot_user_id=BOT_ID,
                              mentioned_ids=[BOT_ID, 222]),
            "問 <@222> 的課",
        )


class CooldownTests(unittest.TestCase):
    def test_busy_and_interval(self):
        cd = ChatCooldown(min_interval=2.0)
        self.assertTrue(cd.try_acquire(1, now=100.0))
        self.assertFalse(cd.try_acquire(1, now=100.5))  # 同時只跑一個
        self.assertTrue(cd.try_acquire(2, now=100.5))   # 不同使用者互不影響
        cd.release(1)
        self.assertFalse(cd.try_acquire(1, now=101.0))  # 間隔未到
        self.assertTrue(cd.try_acquire(1, now=102.0))


class _Typing:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return False


def _make_cog():
    cog = CourseTrackingCog.__new__(CourseTrackingCog)
    cog.bot = SimpleNamespace(user=SimpleNamespace(id=BOT_ID))
    cog.supabase = None
    cog._chat_cooldown = ChatCooldown(min_interval=0)
    cog._process_chat = AsyncMock(return_value=("AI 回覆", None, []))
    return cog


def _make_message(content, *, guild=True, author_bot=False, mentions=(), attachments=()):
    channel = SimpleNamespace(id=999, send=AsyncMock(return_value=MagicMock()),
                              typing=lambda: _Typing())
    return SimpleNamespace(
        content=content,
        guild=SimpleNamespace(id=555) if guild else None,
        author=SimpleNamespace(id=42, bot=author_bot),
        mentions=[SimpleNamespace(id=m) for m in mentions],
        attachments=list(attachments),
        channel=channel,
    )


class OnMessageTests(unittest.IsolatedAsyncioTestCase):
    async def test_dm_triggers_agent(self):
        cog = _make_cog()
        msg = _make_message("這週有什麼作業", guild=False)
        await cog.on_message(msg)
        cog._process_chat.assert_awaited_once()
        self.assertEqual(cog._process_chat.call_args.kwargs["message"], "這週有什麼作業")
        _, kwargs = msg.channel.send.call_args
        self.assertNotIn("reference", kwargs)  # 私訊直接回、不引用

    async def test_guild_mention_triggers_with_reference(self):
        cog = _make_cog()
        msg = _make_message(f"<@{BOT_ID}> 查通識", mentions=[BOT_ID])
        await cog.on_message(msg)
        cog._process_chat.assert_awaited_once()
        self.assertEqual(cog._process_chat.call_args.kwargs["message"], "查通識")
        _, kwargs = msg.channel.send.call_args
        self.assertIs(kwargs["reference"], msg)  # 群組引用原訊息

    async def test_guild_no_mention_ignored(self):
        cog = _make_cog()
        msg = _make_message("查通識")
        await cog.on_message(msg)
        cog._process_chat.assert_not_awaited()
        msg.channel.send.assert_not_awaited()

    async def test_bot_message_ignored(self):
        cog = _make_cog()
        msg = _make_message("hi", guild=False, author_bot=True)
        await cog.on_message(msg)
        cog._process_chat.assert_not_awaited()
        msg.channel.send.assert_not_awaited()

    async def test_empty_mention_greeting(self):
        cog = _make_cog()
        msg = _make_message(f"<@{BOT_ID}>", mentions=[BOT_ID])
        await cog.on_message(msg)
        cog._process_chat.assert_not_awaited()
        _, kwargs = msg.channel.send.call_args
        self.assertEqual(kwargs["embed"].description, CHAT_GREETING)

    async def test_attachment_only_dm_triggers(self):
        cog = _make_cog()
        att = SimpleNamespace(filename="a.pdf", content_type="application/pdf")
        msg = _make_message("", guild=False, attachments=[att])
        await cog.on_message(msg)
        cog._process_chat.assert_awaited_once()
        self.assertEqual(cog._process_chat.call_args.kwargs["attachments"],
                         [("檔案", att)])

    async def test_busy_user_gets_wait_message(self):
        cog = _make_cog()
        self.assertTrue(cog._chat_cooldown.try_acquire(42))
        msg = _make_message("查課", guild=False)
        await cog.on_message(msg)
        cog._process_chat.assert_not_awaited()
        _, kwargs = msg.channel.send.call_args
        self.assertEqual(kwargs["embed"].description, CHAT_BUSY_TEXT)


if __name__ == "__main__":
    unittest.main()
