import pytest

from qq_group_chatter.agent.chat_agent import ChatAgent, ChatReplyDecision, WebSearchDecision
from qq_group_chatter.models import (
    ChatMessage,
    ConversationArchiveRecord,
    ErrorNoticeContext,
    LongTermMemoryBundle,
    LongTermMemoryRecord,
    build_group_conversation_context,
)
from qq_group_chatter.orchestrator import ChatOrchestrator
from qq_group_chatter.services.short_term_memory import ShortTermMemoryService
from qq_group_chatter.services.web_search import SearchSource


class RecordingShortTermMemory:
    def __init__(self, events):
        self._events = events
        self._inner = ShortTermMemoryService(max_messages_per_conversation=10)

    async def add_message(self, message: ChatMessage) -> None:
        self._events.append("short_term.add")
        await self._inner.add_message(message)

    async def get_recent(self, conversation_id: str, limit: int = 20) -> list[ChatMessage]:
        self._events.append("short_term.get_recent")
        return await self._inner.get_recent(conversation_id, limit=limit)


class FakeLongTermMemory:
    def __init__(self, events=None):
        self.events = events
        self.enqueued = []
        self.search_calls = []

    async def enqueue_ingestion(self, job):
        if self.events is not None:
            self.events.append("long_term.enqueue")
        self.enqueued.append(job)

    async def search(self, user_message, context):
        if self.events is not None:
            self.events.append("long_term.search")
        self.search_calls.append({"user_message": user_message, "context": context})
        return LongTermMemoryBundle(
            user_memories=[
                LongTermMemoryRecord(id="mem-user-1", content="用户不吃辣", metadata={})
            ],
            conversation_memories=[
                LongTermMemoryRecord(id="mem-conv-1", content="当前会话默认中文", metadata={})
            ],
        )


class FailingLongTermMemory(FakeLongTermMemory):
    async def search(self, user_message, context):
        self.search_calls.append({"user_message": user_message, "context": context})
        raise RuntimeError("mem0 unavailable")


class EnqueueFailingLongTermMemory(FakeLongTermMemory):
    async def enqueue_ingestion(self, job):
        raise RuntimeError("api_key=sk-secret failed")


class FakeConversationArchive:
    def __init__(self, events=None, records=None):
        self.events = events
        self.records = records or [
            ConversationArchiveRecord(
                content="我买的苹果太酸了",
                role="user",
                user_id="123456",
                nickname="alice",
                message_id="archive-1",
                timestamp=120.0,
                score=0.95,
            )
        ]
        self.search_calls = []
        self.enqueued = []

    async def enqueue_message(self, message):
        if self.events is not None:
            self.events.append("archive.enqueue")
        self.enqueued.append(message)

    async def search(self, user_message, context):
        if self.events is not None:
            self.events.append("archive.search")
        self.search_calls.append({"user_message": user_message, "context": context})
        return self.records


class FailingConversationArchive(FakeConversationArchive):
    async def search(self, user_message, context):
        self.search_calls.append({"user_message": user_message, "context": context})
        raise RuntimeError("archive unavailable")


class FakeResponder:
    def __init__(self, events=None):
        self.events = events
        self.calls = []
        self.error_notice_calls = []

    async def generate_reply(
        self,
        *,
        user_message,
        context,
        short_term_messages,
        long_term_memory,
        conversation_archive=None,
        memory_warning=None,
    ):
        if self.events is not None:
            self.events.append("agent.generate_reply")
        self.calls.append(
            {
                "user_message": user_message,
                "short_term_messages": short_term_messages,
                "long_term_memory": long_term_memory,
                "conversation_archive": conversation_archive,
                "memory_warning": memory_warning,
            }
        )
        return ChatReplyDecision(content="好的")

    async def generate_error_notice(self, *, error_context, context):
        self.error_notice_calls.append(
            {
                "error_context": error_context,
                "context": context,
            }
        )
        return "记忆好像出了点小问题。"


class FixedResponder:
    def __init__(self, decision):
        self.decision = decision
        self.calls = []
        self.grounded_calls = []
        self.error_notice_calls = []

    async def generate_reply(
        self,
        *,
        user_message,
        context,
        short_term_messages,
        long_term_memory,
        conversation_archive=None,
        memory_warning=None,
    ):
        self.calls.append(
            {
                "user_message": user_message,
                "short_term_messages": short_term_messages,
                "long_term_memory": long_term_memory,
                "conversation_archive": conversation_archive,
                "memory_warning": memory_warning,
            }
        )
        return self.decision

    async def generate_grounded_search_reply(
        self,
        *,
        user_message,
        search_query,
        search_sources,
        context,
        short_term_messages,
        long_term_memory,
        conversation_archive=None,
    ):
        self.grounded_calls.append(
            {
                "user_message": user_message,
                "search_query": search_query,
                "search_sources": search_sources,
                "context": context,
                "short_term_messages": short_term_messages,
                "long_term_memory": long_term_memory,
                "conversation_archive": conversation_archive,
            }
        )
        return "神奈基于搜索资料的回复"

    async def generate_error_notice(self, *, error_context, context):
        self.error_notice_calls.append(
            {
                "error_context": error_context,
                "context": context,
            }
        )
        return "记忆好像出了点小问题。"


class FakeWebSearch:
    def __init__(self, sources=None):
        self.sources = sources
        self.search_sources_queries = []

    async def search_sources(self, query):
        self.search_sources_queries.append(query)
        if self.sources is not None:
            return self.sources
        return [
            SearchSource(
                title="来源标题",
                url="https://example.com/news",
                content="摘要",
                raw_content="原网页正文",
            )
        ]


async def test_orchestrator_returns_pending_reply_without_recording_assistant_message():
    events = []
    short_term = RecordingShortTermMemory(events)
    long_term = FakeLongTermMemory(events)
    responder = FakeResponder(events)
    orchestrator = ChatOrchestrator(
        short_term_memory=short_term,
        long_term_memory=long_term,
        chat_agent=responder,
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="阿咳",
        timestamp=123.0,
    )

    pending_reply = await orchestrator.handle_message(context=context, user_message="我不吃辣")

    assert pending_reply is not None
    assert pending_reply.content == "好的"
    assert long_term.enqueued == []
    assert long_term.search_calls[0]["user_message"] == "我不吃辣"
    assert [item.content for item in responder.calls[0]["short_term_messages"]] == ["我不吃辣"]
    assert pending_reply.user_message == "我不吃辣"
    assert [item.content for item in pending_reply.short_term_messages] == ["我不吃辣"]
    assert pending_reply.long_term_memory is responder.calls[0]["long_term_memory"]
    assert responder.calls[0]["long_term_memory"].user_memories[0].content == "用户不吃辣"
    assert events == [
        "short_term.add",
        "short_term.get_recent",
        "long_term.search",
        "agent.generate_reply",
    ]
    assert [item.content for item in await short_term.get_recent("qq_group:888888")] == ["我不吃辣"]


async def test_orchestrator_searches_archive_and_passes_results_to_agent():
    events = []
    short_term = RecordingShortTermMemory(events)
    long_term = FakeLongTermMemory(events)
    archive = FakeConversationArchive(events)
    responder = FakeResponder(events)
    orchestrator = ChatOrchestrator(
        short_term_memory=short_term,
        long_term_memory=long_term,
        conversation_archive=archive,
        chat_agent=responder,
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="alice",
        timestamp=123.0,
    )

    pending_reply = await orchestrator.handle_message(context=context, user_message="苹果")

    assert pending_reply is not None
    assert archive.search_calls[0]["user_message"] == "苹果"
    assert responder.calls[0]["conversation_archive"] == archive.records
    assert events == [
        "short_term.add",
        "archive.enqueue",
        "short_term.get_recent",
        "long_term.search",
        "archive.search",
        "agent.generate_reply",
    ]


async def test_orchestrator_continues_when_archive_search_fails():
    short_term = ShortTermMemoryService(max_messages_per_conversation=10)
    long_term = FakeLongTermMemory()
    archive = FailingConversationArchive()
    responder = FakeResponder()
    orchestrator = ChatOrchestrator(
        short_term_memory=short_term,
        long_term_memory=long_term,
        conversation_archive=archive,
        chat_agent=responder,
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="alice",
        timestamp=123.0,
    )

    pending_reply = await orchestrator.handle_message(context=context, user_message="苹果")

    assert pending_reply is not None
    assert pending_reply.content == "好的"
    assert responder.calls[0]["conversation_archive"] == []


async def test_record_user_message_archives_without_reply_flow():
    short_term = ShortTermMemoryService(max_messages_per_conversation=10)
    long_term = FakeLongTermMemory()
    archive = FakeConversationArchive(records=[])
    responder = FakeResponder()
    orchestrator = ChatOrchestrator(
        short_term_memory=short_term,
        long_term_memory=long_term,
        conversation_archive=archive,
        chat_agent=responder,
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="alice",
        timestamp=123.0,
    )

    await orchestrator.record_user_message(context=context, user_message="路过说一句")

    assert [message.content for message in archive.enqueued] == ["路过说一句"]
    assert archive.enqueued[0].role == "user"
    assert responder.calls == []


async def test_record_assistant_reply_archives_after_send_success():
    short_term = ShortTermMemoryService(max_messages_per_conversation=10)
    long_term = FakeLongTermMemory()
    archive = FakeConversationArchive(records=[])
    responder = FakeResponder()
    orchestrator = ChatOrchestrator(
        short_term_memory=short_term,
        long_term_memory=long_term,
        conversation_archive=archive,
        chat_agent=responder,
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="alice",
        timestamp=123.0,
    )
    pending_reply = await orchestrator.handle_message(context=context, user_message="苹果")

    await orchestrator.record_assistant_reply(pending_reply)

    assert [message.role for message in archive.enqueued] == ["user", "assistant"]
    assert archive.enqueued[-1].content == "好的"


async def test_record_assistant_reply_archives_bot_identity_after_send_success():
    short_term = ShortTermMemoryService(max_messages_per_conversation=10)
    long_term = FakeLongTermMemory()
    archive = FakeConversationArchive(records=[])
    responder = FakeResponder()
    orchestrator = ChatOrchestrator(
        short_term_memory=short_term,
        long_term_memory=long_term,
        conversation_archive=archive,
        chat_agent=responder,
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="alice",
        timestamp=123.0,
        bot_user_id=654321,
        bot_nickname="神奈",
    )
    pending_reply = await orchestrator.handle_message(context=context, user_message="苹果")

    await orchestrator.record_assistant_reply(pending_reply)

    assistant_message = archive.enqueued[-1]
    assert assistant_message.role == "assistant"
    assert assistant_message.user_id == "654321"
    assert assistant_message.nickname == "神奈"


async def test_sent_assistant_reply_can_be_resolved_by_qq_quote():
    from types import SimpleNamespace
    from qq_group_chatter.agent.chat_agent import _format_quoted_message
    from qq_group_chatter.plugins.chat import _send_reply_and_record

    short_term = ShortTermMemoryService(max_messages_per_conversation=10)
    archive = FakeConversationArchive(records=[])
    orchestrator = ChatOrchestrator(
        short_term_memory=short_term,
        long_term_memory=FakeLongTermMemory(),
        conversation_archive=archive,
        chat_agent=FakeResponder(),
    )
    context = build_group_conversation_context(
        group_id=888888, user_id=123456, message_id="m1",
        nickname="alice", timestamp=123.0,
    )
    reply = await orchestrator.handle_message(context=context, user_message="hello")

    class Bot:
        async def send(self, event, message):
            return {"message_id": 987654}

    await _send_reply_and_record(Bot(), SimpleNamespace(), reply, orchestrator)
    messages = await short_term.get_recent(context.conversation_id)
    assert messages[-1].message_id == "987654"
    assert archive.enqueued[-1].message_id == "987654"
    quote_context = build_group_conversation_context(
        group_id=888888, user_id=123456, message_id="m2",
        nickname="alice", timestamp=125.0, reply_to_message_id=987654,
    )
    quote = _format_quoted_message(quote_context, messages)
    assert "[神奈] " + reply.content in quote
    assert "短期上下文中未找到" not in quote


async def test_orchestrator_reads_one_hundred_short_term_messages_by_default():
    class LimitRecordingShortTermMemory(ShortTermMemoryService):
        def __init__(self):
            super().__init__()
            self.requested_limits = []

        async def get_recent(self, conversation_id: str, limit: int = 20):
            self.requested_limits.append(limit)
            return await super().get_recent(conversation_id, limit=limit)

    short_term = LimitRecordingShortTermMemory()
    long_term = FakeLongTermMemory()
    responder = FakeResponder()
    orchestrator = ChatOrchestrator(
        short_term_memory=short_term,
        long_term_memory=long_term,
        chat_agent=responder,
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="阿咳",
        timestamp=123.0,
    )

    await orchestrator.handle_message(context=context, user_message="你好")

    assert short_term.requested_limits == [100]


async def test_orchestrator_passes_only_one_hundred_messages_when_memory_stores_more():
    short_term = ShortTermMemoryService()
    long_term = FakeLongTermMemory()
    responder = FakeResponder()
    orchestrator = ChatOrchestrator(
        short_term_memory=short_term,
        long_term_memory=long_term,
        chat_agent=responder,
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="阿咳",
        timestamp=123.0,
    )
    for index in range(105):
        await short_term.add_message(
            ChatMessage(
                conversation_id=context.conversation_id,
                role="user",
                content=f"历史-{index}",
                user_id=context.user_id,
                nickname=context.nickname,
                message_id=f"history-{index}",
                timestamp=float(index),
            )
        )

    await orchestrator.handle_message(context=context, user_message="最新消息")

    contents = [item.content for item in responder.calls[0]["short_term_messages"]]
    assert len(contents) == 100
    assert contents[0] == "历史-6"
    assert contents[-1] == "最新消息"


async def test_orchestrator_records_assistant_message_after_send_success():
    short_term = ShortTermMemoryService(max_messages_per_conversation=10)
    long_term = FakeLongTermMemory()
    responder = FakeResponder()
    orchestrator = ChatOrchestrator(
        short_term_memory=short_term,
        long_term_memory=long_term,
        chat_agent=responder,
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="阿咳",
        timestamp=123.0,
    )

    pending_reply = await orchestrator.handle_message(context=context, user_message="我不吃辣")
    await orchestrator.record_assistant_reply(pending_reply)

    assert long_term.enqueued[0].user_message == "我不吃辣"
    assert long_term.enqueued[0].assistant_reply == "好的"
    assert [item.content for item in long_term.enqueued[0].short_term_messages] == ["我不吃辣"]
    assert long_term.enqueued[0].existing_memories is pending_reply.long_term_memory
    assert [item.content for item in await short_term.get_recent("qq_group:888888")] == [
        "我不吃辣",
        "好的",
    ]


async def test_orchestrator_ignores_empty_messages():
    orchestrator = ChatOrchestrator(
        short_term_memory=ShortTermMemoryService(),
        long_term_memory=FakeLongTermMemory(),
        chat_agent=ChatAgent(),
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="阿咳",
        timestamp=123.0,
    )

    assert await orchestrator.handle_message(context=context, user_message="   ") is None


async def test_orchestrator_continues_reply_and_passes_warning_when_memory_search_fails():
    long_term = FailingLongTermMemory()
    responder = FakeResponder()
    orchestrator = ChatOrchestrator(
        short_term_memory=ShortTermMemoryService(),
        long_term_memory=long_term,
        chat_agent=responder,
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="阿咳",
        timestamp=123.0,
    )

    pending_reply = await orchestrator.handle_message(context=context, user_message="你好")

    assert pending_reply.content == "好的"
    assert long_term.enqueued == []
    assert responder.calls[0]["memory_warning"] == ErrorNoticeContext(
        stage="long_term_memory_search",
        error_type="RuntimeError",
        impact="本轮回复可能没有用上长期记忆。",
    )
    assert "mem0 unavailable" not in repr(responder.calls[0]["memory_warning"])
    assert responder.calls[0]["long_term_memory"] == LongTermMemoryBundle(
        user_memories=[],
        conversation_memories=[],
    )


async def test_record_assistant_reply_reports_enqueue_failure_without_raising(monkeypatch):
    short_term = ShortTermMemoryService(max_messages_per_conversation=10)
    long_term = EnqueueFailingLongTermMemory()
    responder = FakeResponder()
    recorded_errors = []
    monkeypatch.setattr(
        "qq_group_chatter.orchestrator.record_error",
        lambda stage, exc: recorded_errors.append({"stage": stage, "exc": exc}),
    )
    orchestrator = ChatOrchestrator(
        short_term_memory=short_term,
        long_term_memory=long_term,
        chat_agent=responder,
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="阿咳",
        timestamp=123.0,
    )
    pending_reply = await orchestrator.handle_message(context=context, user_message="记住我不吃辣")

    notice = await orchestrator.record_assistant_reply(pending_reply)

    assert notice == "记忆好像出了点小问题。"
    assert recorded_errors[0]["stage"] == "long_term_memory_enqueue"
    error_context = responder.error_notice_calls[0]["error_context"]
    assert error_context == ErrorNoticeContext(
        stage="long_term_memory_enqueue",
        error_type="RuntimeError",
        impact="刚刚这条消息可能没能写入长期记忆。",
    )
    assert "sk-secret" not in repr(error_context)
    assert [item.content for item in await short_term.get_recent("qq_group:888888")] == [
        "记住我不吃辣",
        "好的",
    ]


async def test_error_notice_falls_back_when_llm_notice_generation_fails():
    class NoticeFailingResponder(FakeResponder):
        async def generate_error_notice(self, *, error_context, context):
            raise RuntimeError("notice failed")

    orchestrator = ChatOrchestrator(
        short_term_memory=ShortTermMemoryService(),
        long_term_memory=EnqueueFailingLongTermMemory(),
        chat_agent=NoticeFailingResponder(),
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="阿咳",
        timestamp=123.0,
    )
    pending_reply = await orchestrator.handle_message(context=context, user_message="记住我不吃辣")

    notice = await orchestrator.record_assistant_reply(pending_reply)

    assert notice == "记忆好像出了点小问题，刚刚这条我可能没能记下来。"


async def test_orchestrator_runs_web_search_fallback_after_llm_notice():
    short_term = ShortTermMemoryService(max_messages_per_conversation=10)
    long_term = FakeLongTermMemory()
    responder = FixedResponder(
        WebSearchDecision(
            notice="我查一下再回你。",
            query="DeepSeek 最新消息",
        )
    )
    web_search = FakeWebSearch()
    notices = []
    orchestrator = ChatOrchestrator(
        short_term_memory=short_term,
        long_term_memory=long_term,
        chat_agent=responder,
        web_search=web_search,
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="阿咳",
        timestamp=123.0,
    )

    pending_reply = await orchestrator.handle_message(
        context=context,
        user_message="DeepSeek 今天有什么新闻？",
        on_search_start=lambda notice: notices.append(notice),
    )

    assert pending_reply.content == "神奈基于搜索资料的回复"
    assert notices == ["我查一下再回你。"]
    assert web_search.search_sources_queries == ["DeepSeek 最新消息"]
    assert responder.grounded_calls[0]["user_message"] == "DeepSeek 今天有什么新闻？"
    assert responder.grounded_calls[0]["search_query"] == "DeepSeek 最新消息"
    assert responder.grounded_calls[0]["search_sources"][0].raw_content == "原网页正文"
    assert long_term.enqueued == []
    await orchestrator.record_assistant_reply(pending_reply)
    assert long_term.enqueued[0].user_message == "DeepSeek 今天有什么新闻？"
    assert [item.content for item in await short_term.get_recent("qq_group:888888")] == [
        "DeepSeek 今天有什么新闻？",
        "神奈基于搜索资料的回复",
    ]


async def test_orchestrator_does_not_search_for_regular_reply():
    web_search = FakeWebSearch()
    orchestrator = ChatOrchestrator(
        short_term_memory=ShortTermMemoryService(),
        long_term_memory=FakeLongTermMemory(),
        chat_agent=FixedResponder(ChatReplyDecision(content="普通回复")),
        web_search=web_search,
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="阿咳",
        timestamp=123.0,
    )
    notices = []

    pending_reply = await orchestrator.handle_message(
        context=context,
        user_message="你好",
        on_search_start=lambda notice: notices.append(notice),
    )

    assert pending_reply.content == "普通回复"
    assert web_search.search_sources_queries == []
    assert notices == []


async def test_orchestrator_returns_search_unavailable_when_fallback_has_no_service():
    orchestrator = ChatOrchestrator(
        short_term_memory=ShortTermMemoryService(),
        long_term_memory=FakeLongTermMemory(),
        chat_agent=FixedResponder(
            WebSearchDecision(
                notice="我查一下再回你。",
                query="DeepSeek 最新消息",
            )
        ),
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="阿咳",
        timestamp=123.0,
    )
    notices = []

    pending_reply = await orchestrator.handle_message(
        context=context,
        user_message="DeepSeek 今天有什么新闻？",
        on_search_start=lambda notice: notices.append(notice),
    )

    assert pending_reply.content == "我现在没法联网搜索，稍后再试。"
    assert notices == []


async def test_orchestrator_returns_no_search_source_message_without_grounded_reply():
    responder = FixedResponder(
        WebSearchDecision(
            notice="我查一下再回你。",
            query="DeepSeek 最新消息",
        )
    )
    web_search = FakeWebSearch(sources=[])
    orchestrator = ChatOrchestrator(
        short_term_memory=ShortTermMemoryService(),
        long_term_memory=FakeLongTermMemory(),
        chat_agent=responder,
        web_search=web_search,
    )
    context = build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="阿咳",
        timestamp=123.0,
    )

    pending_reply = await orchestrator.handle_message(
        context=context,
        user_message="DeepSeek 今天有什么新闻？",
        on_search_start=lambda notice: None,
    )

    assert pending_reply.content == "我搜了一下，但没找到足够可靠的网页正文来确认。"
    assert responder.grounded_calls == []


@pytest.mark.parametrize("targets,text", [(["1"], "[at:1]"), (["1", "2"], "问问[at:1]和[at:2]，来吗？[CQ:at,qq=all]")])
async def test_inline_mention_reply_round_trip(targets, text, chat_harness):
    from unittest.mock import AsyncMock
    from qq_group_chatter.agent.deepseek_llm import ToolModelResponse
    from qq_group_chatter.plugins.chat import _send_reply_and_record

    context = build_group_conversation_context(group_id=100, bot_user_id=200, user_id=1,
        message_id=10, nickname="小明", timestamp=1)
    bot = AsyncMock()
    bot.call_api.return_value = [{"user_id": 1}, {"user_id": 2}]
    bot.send.return_value = {"message_id": 11}
    llm = AsyncMock(trace_store=None, model="deepseek-flash")
    llm.ainvoke_messages.return_value = ToolModelResponse(text, [], "", "stop", None)
    history = ShortTermMemoryService()
    memory = FakeLongTermMemory()
    orchestrator = ChatOrchestrator(short_term_memory=history, long_term_memory=memory,
        chat_agent=ChatAgent(llm, harness=chat_harness))
    reply = await orchestrator.handle_message(context=context, user_message="神奈，at我")
    llm.ainvoke_messages.assert_awaited_once()
    await _send_reply_and_record(bot, object(), reply, orchestrator)
    if len(targets) == 1:
        bot.call_api.assert_not_called()
    else:
        bot.call_api.assert_awaited_once_with("get_group_member_list", group_id=100)
    bot.send.assert_awaited_once()
    message = bot.send.await_args.args[1]
    assert [seg.data["qq"] for seg in message if seg.type == "at"] == targets
    assert "".join(f"[at:{seg.data['qq']}]" if seg.type == "at" else seg.data["text"] for seg in message) == text
    messages = await history.get_recent(context.conversation_id)
    assert len(messages) == 2
    assert messages[-1].mentioned_user_ids == targets
    assert messages[-1].message_id == "11"
    assert messages[-1].content == text.replace("[at:", "[提及用户 QQ:")
    assert len(memory.enqueued) == 1
