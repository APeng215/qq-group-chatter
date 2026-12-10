from dataclasses import replace
from importlib import import_module
from types import SimpleNamespace

import pytest

from qq_group_chatter.models import (ChatMessage, QuotedMessage, PendingAssistantReply,
    LongTermMemoryBundle, LongTermMemoryIngestionJob, build_group_conversation_context)
from qq_group_chatter.orchestrator import ChatOrchestrator
from qq_group_chatter.plugins.chat import _message_text_from_event, _enrich_context, _send_reply_and_record
from qq_group_chatter.agent.chat_agent import _format_quoted_message
from qq_group_chatter.services.short_term_memory import ShortTermMemoryService
from qq_group_chatter.services.conversation_archive import ConversationArchiveService, _normalize_archive_records
from qq_group_chatter.services.long_term_memory import _known_user_ids
from qq_group_chatter.services.long_term_memory_planner import _collect_known_users, LongTermMemoryPlanner
from qq_group_chatter.services.team_tools import TeamTools


def context():
    return build_group_conversation_context(group_id=100, user_id=1, message_id="current",
        nickname="sender", timestamp=1, bot_user_id=9)


class Memory:
    def __init__(self):
        self.jobs = []

    async def enqueue_ingestion(self, job):
        self.jobs.append(job)


class Archive:
    def __init__(self):
        self.messages = []

    async def enqueue_message(self, message):
        self.messages.append(message)


def orchestrator(short=None):
    return ChatOrchestrator(short_term_memory=short or ShortTermMemoryService(),
        long_term_memory=Memory(), conversation_archive=Archive(), chat_agent=object())


def segment(kind, **data):
    return {"type": kind, "data": data}


def test_mentions_and_unsupported_segments_survive_preprocessing():
    original = [segment("text", text="把"), segment("at", qq="2"), segment("at", qq="3"),
                segment("text", text="加进名单"), segment("at", qq="all")]
    event = SimpleNamespace(message=[segment("text", text="加进名单")], original_message=original,
                            message_type="group", self_id=9)
    text = _message_text_from_event(event)
    assert "QQ:2" in text and "QQ:3" in text and "全体成员" in text
    assert _enrich_context(context(), event).mentioned_user_ids == ["2", "3"]
    for kind in ("record", "video", "file", "forward", "json", "xml", "face", "unknown"):
        event.original_message = [segment(kind)]
        assert "内容未读取" in _message_text_from_event(event)


def test_event_quote_snapshot_and_bare_reply_survive():
    event = SimpleNamespace(message=[segment("reply", id="old")], message_type="group", self_id=9,
        reply=SimpleNamespace(message_id="old", message=[segment("text", text="周末来玩")],
                              sender=SimpleNamespace(user_id=2, nickname="小明")))
    enriched = _enrich_context(replace(context(), reply_to_message_id="old"), event)
    assert enriched.quoted_message == QuotedMessage("old", "周末来玩", "2", "小明")
    assert "引用了一条消息" in _message_text_from_event(event)


async def test_quote_outside_prompt_window_persists_and_reaches_planner(tmp_path):
    path = tmp_path / "short.jsonl"
    short = ShortTermMemoryService(path=path)
    await short.add_message(ChatMessage("qq_group:100", "user", "我周末有空", "2", "小明", "old", 1))
    for i in range(35):
        await short.add_message(ChatMessage("qq_group:100", "user", "闲聊", "3", "小红", str(i), i + 2))
    orch = orchestrator(short)
    ctx = replace(context(), reply_to_message_id="old", mentioned_user_ids=["4"])
    ctx = await orch.resolve_context(ctx)
    assert ctx.quoted_message.user_id == "2"
    assert "我周末有空" in _format_quoted_message(ctx, await short.get_recent(ctx.conversation_id, 30))
    await orch.record_user_message(context=ctx, user_message="他也玩卫戍")
    restored = ShortTermMemoryService(path=path)
    saved = await restored.get_message(ctx.conversation_id, "current")
    assert saved.quoted_message == ctx.quoted_message and saved.mentioned_user_ids == ["4"]
    assert await restored.get_message("qq_group:200", "old") is None
    job = LongTermMemoryIngestionJob(ctx, "他也玩卫戍", short_term_messages=[saved])
    assert {"1", "2", "4"} <= _known_user_ids(job)
    assert {"1", "2", "4"} <= {u["user_id"] for u in _collect_known_users(ctx, [saved], [])}
    prompt = LongTermMemoryPlanner(llm=object())._build_prompt(user_message="他也玩卫戍", context=ctx,
        user_memories=[], conversation_memories=[], global_memories=[], short_term_messages=[saved],
        conversation_archive=[], assistant_reply=None)
    assert "我周末有空" in prompt and "仅用于指代理解" in prompt


async def test_quote_and_mentions_archive_roundtrip():
    class Mem0:
        def add(self, messages, **kwargs):
            self.record = {"memory": messages[0]["content"], "metadata": kwargs["metadata"]}
    mem0 = Mem0()
    service = ConversationArchiveService(mem0_client=mem0, max_messages_per_conversation=0)
    message = ChatMessage("qq_group:100", "user", "他也是", "1", "sender", "current", 1,
        reply_to_message_id="old", mentioned_user_ids=["2"],
        quoted_message=QuotedMessage("old", "旧消息", "2", "小明"))
    await service._write_message(message)
    record = _normalize_archive_records([mem0.record])[0]
    assert record.quoted_message == message.quoted_message
    assert record.mentioned_user_ids == ["2"] and record.reply_to_message_id == "old"


@pytest.mark.parametrize("fail_second", [False, True])
async def test_each_sent_paragraph_is_recorded_and_ingestion_runs_once(monkeypatch, fail_second):
    async def sleep(seconds):
        pass
    monkeypatch.setattr("qq_group_chatter.plugins.chat.asyncio.sleep", sleep)
    class Bot:
        count = 0
        async def send(self, event, message):
            self.count += 1
            if fail_second and self.count == 2:
                raise RuntimeError("failed")
            return {"message_id": self.count}
    orch = orchestrator()
    reply = PendingAssistantReply(context(), "第一段\n\n第二段", 1, user_message="问题",
                                  long_term_memory=LongTermMemoryBundle([], []))
    if fail_second:
        with pytest.raises(RuntimeError):
            await _send_reply_and_record(Bot(), object(), reply, orch)
    else:
        await _send_reply_and_record(Bot(), object(), reply, orch)
    saved = await orch._short_term_memory.get_recent("qq_group:100")
    assert [(m.message_id, m.content) for m in saved] == ([("1", "第一段")] if fail_second else [("1", "第一段"), ("2", "第二段")])
    assert len(orch._long_term_memory.jobs) == (0 if fail_second else 1)
    assert orch._conversation_archive.messages == saved


async def test_summon_is_recorded_without_memory_ingestion(tmp_path):
    class Bot:
        async def call_api(self, action, **kwargs):
            return [{"user_id": 2}] if action == "get_group_member_list" else {"message_id": 123}
    orch = orchestrator()
    tool = TeamTools(tmp_path / "team.json", lambda _: Bot(), orch.record_sent_message)
    await tool.roster(context=context(), action="add", user_id="2")
    assert (await tool.summon(context=context()))["sent"]
    message = await orch.get_message("qq_group:100", "123")
    assert message.mentioned_user_ids == ["2"] and "QQ:2" in message.content
    assert orch._long_term_memory.jobs == []


async def test_adapter_never_fetches_remote_reply(monkeypatch):
    from nonebot.adapters.onebot.v11 import Message, MessageSegment
    from qq_group_chatter.onebot_local_reply import install_local_reply_handler
    module = import_module("nonebot.adapters.onebot.v11.bot")
    monkeypatch.setattr(module, "_check_reply", module._check_reply)
    calls = []
    async def lookup(conversation_id, message_id):
        calls.append((conversation_id, message_id))
        return SimpleNamespace(user_id="9")
    class Bot:
        async def get_msg(self, **kwargs):
            raise AssertionError("Remote lookup is forbidden")
    install_local_reply_handler(lookup)
    event = SimpleNamespace(message=Message(MessageSegment.reply("old")), reply=None,
        message_type="group", group_id=100, user_id=1, self_id=9, to_me=False)
    await module._check_reply(Bot(), event)
    assert event.to_me and calls == [("qq_group:100", "old")]
    assert event.message[0].type == "reply"
