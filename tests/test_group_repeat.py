import asyncio
from dataclasses import replace
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment

from qq_group_chatter.app import NoopMem0Client, create_default_application
from qq_group_chatter.orchestrator import ChatOrchestrator
from qq_group_chatter.plugins import chat
from qq_group_chatter.services.group_repeat import GroupRepeat
from qq_group_chatter.services.short_term_memory import ShortTermMemoryService


@pytest.fixture
def env(monkeypatch):
    class Group(SimpleNamespace):
        pass

    monkeypatch.setattr(chat, "GroupMessageEvent", Group)
    monkeypatch.setattr(chat, "PrivateMessageEvent", SimpleNamespace)
    monkeypatch.setattr(chat, "_handle_regular_chat", AsyncMock())
    monkeypatch.setattr(chat.group_keywords, "words", lambda *_: ["神奈"])
    monkeypatch.setattr(chat, "CHAT_KEYWORD_TRIGGER_ENABLED", True)
    images = Mock()
    async def prepare(attachments):
        await asyncio.sleep(0)
        return [replace(a, status="ready", resource_id=a.file) for a in attachments]
    images.prepare = prepare
    images.read_resource.return_value = (b"cached image", "image/png")
    archive = AsyncMock()
    bot = AsyncMock()
    bot.send.return_value = {"message_id": 909}
    history = ShortTermMemoryService()
    orch = ChatOrchestrator(short_term_memory=history, long_term_memory=AsyncMock(),
        conversation_archive=archive, chat_agent=AsyncMock(), image_service=images,
        group_repeat=GroupRepeat(images))
    ids = count()
    async def post(user, value="好耶", group=1, self_id=99, **extra):
        message = Message(MessageSegment.text(value)) if isinstance(value, str) else value
        cls = Group if group else SimpleNamespace
        event = cls(message=message, original_message=message, self_id=self_id, user_id=user,
            message_type="group" if group else "private", group_id=group, message_id=next(ids), **extra)
        await chat._handle_message_event(bot, event, orch)
    return SimpleNamespace(post=post, bot=bot, history=history, orch=orch, images=images, archive=archive)


async def test_distinct_senders_once_per_run_and_record_after_send(env):
    for user in (1, 1, 2, 99):
        await env.post(user)
    env.bot.send.assert_not_called()
    await asyncio.gather(*(env.post(user) for user in range(3, 9)))
    env.bot.send.assert_awaited_once()
    assert env.bot.send.await_args.args[1].extract_plain_text() == "好耶"
    history = await env.history.get_recent("qq_group:1")
    assert [m.message_id for m in history if m.role == "assistant"] == ["909"]
    assert env.archive.enqueue_message.await_count == len(history)
    env.orch._long_term_memory.enqueue_ingestion.assert_not_called()
    env.orch._chat_agent.generate_reply.assert_not_called()
    await env.post(8, "换个话题")
    for user in (1, 2, 3):
        await env.post(user)
    assert env.bot.send.await_count == 2


async def test_separate_groups_bots_private_and_normal_chat(env):
    await env.post(1)
    await env.post(2, group=2)
    await env.post(3, self_id=98)
    await env.post(4, group=None)
    await env.post(2)
    env.bot.send.assert_not_called()
    await env.post(3, "神奈")
    await env.post(4)
    await env.post(5)
    assert chat._handle_regular_chat.await_count == 2
    env.bot.send.assert_not_called()
    await env.post(6)
    env.bot.send.assert_awaited_once()


@pytest.mark.parametrize("part", [MessageSegment.at("all"), MessageSegment.reply(77),
                                    MessageSegment.record("x"), MessageSegment.json("{}")])
async def test_other_segments_break_streak_and_never_forward(env, part):
    await env.post(1)
    await env.post(2)
    for user in (1, 2, 3):
        await env.post(user, Message(part))
    await env.post(3)
    env.bot.send.assert_not_called()


async def test_literal_text_and_distinct_qq_faces(env):
    env.orch.group_repeat.threshold = 2
    def face(i):
        return MessageSegment.text("[CQ:at,qq=all] [at:1]") + MessageSegment.face(i)
    await env.post(1, face(1))
    await env.post(2, face(2))
    env.bot.send.assert_not_called()
    await env.post(3, face(2))
    assert env.bot.send.await_args.args[1] == face(2)


async def test_cached_images_and_stickers_use_content_identity(env):
    env.orch.group_repeat.threshold = 2
    def sticker(key):
        return [{"type": "image", "data": {"file": key, "sub_type": 1}}]
    await env.post(1, sticker("a"))
    await env.post(2, sticker("b"))
    env.bot.send.assert_not_called()
    await env.post(3, sticker("b"))
    env.images.read_resource.assert_called_once_with("b")
    image = env.bot.send.await_args.args[1][0]
    assert image.type == "image" and image.data["sub_type"] == 1
    assert image.data["file"].startswith("base64://")
    env.images.read_resource.return_value = None
    await env.post(1, sticker("c"))
    await env.post(2, sticker("c"))
    env.bot.send.assert_awaited_once()


async def test_no_retry_or_record_on_send_timeout(env):
    env.bot.send.side_effect = TimeoutError
    for user in range(1, 7):
        await env.post(user)
    env.bot.send.assert_awaited_once()
    assert all(m.role == "user" for m in await env.history.get_recent("qq_group:1"))


def test_repeat_production_settings(monkeypatch):
    monkeypatch.setenv("WEB_SEARCH_ENABLED", "false")
    monkeypatch.setenv("STICKERS_ENABLED", "false")
    monkeypatch.setenv("GROUP_REPEAT_THRESHOLD", "4")
    monkeypatch.setenv("GROUP_REPEAT_ENABLED", "true")
    def build():
        return create_default_application(chat_llm=object(), planner_llm=object(),
            mem0_client=NoopMem0Client()).orchestrator
    assert build().group_repeat.threshold == 4
    monkeypatch.setenv("GROUP_REPEAT_THRESHOLD", "0")
    assert build().group_repeat is None
    monkeypatch.setenv("GROUP_REPEAT_THRESHOLD", "3")
    monkeypatch.setenv("GROUP_REPEAT_ENABLED", "false")
    assert build().group_repeat is None
