from types import SimpleNamespace
from dataclasses import replace

import pytest

from qq_group_chatter.models import PendingAssistantReply, build_group_conversation_context
from qq_group_chatter.plugins.chat import (
    _context_from_event,
    _handle_message_event,
    _handle_regular_chat,
    _message_text_from_event,
    _send_reply_and_record,
    should_handle_message,
    should_record_message,
    should_reply_to_message,
)


def event(**kwargs):
    defaults = {
        "user_id": 123456,
        "self_id": 654321,
        "message_type": "group",
        "to_me": False,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


@pytest.mark.parametrize("text", ["卫戍集结", "卫戍集结！！", "卫戍集结!!", "今晚卫戍集结！"])
@pytest.mark.parametrize("keyword_enabled", [True, False])
def test_weishu_trigger_without_bot_name_or_mention(monkeypatch, text, keyword_enabled):
    monkeypatch.setattr("qq_group_chatter.plugins.chat.CHAT_KEYWORD_TRIGGER_ENABLED", keyword_enabled)
    source = event(to_me=False, message=[{"type": "text", "data": {"text": text}}])
    assert should_reply_to_message(source)


def test_weishu_trigger_does_not_match_nontext_segments():
    source = event(to_me=False, message=[{"type": "json", "data": {"data": "卫戍集结"}}])
    assert not should_reply_to_message(source)


def test_should_ignore_bot_own_message():
    assert should_record_message(event(user_id=654321, self_id=654321), "hello") is False


def test_should_ignore_empty_message():
    assert should_record_message(event(), "   ") is False


def test_should_record_group_message_not_addressed_to_bot_without_replying():
    source_event = event(message_type="group", to_me=False)

    assert should_record_message(source_event, "hello") is True
    assert should_reply_to_message(source_event) is False
    assert should_handle_message(source_event, "hello") is False


def test_should_handle_private_message():
    source_event = event(message_type="private", to_me=False)

    assert should_record_message(source_event, "hello") is True
    assert should_reply_to_message(source_event) is True
    assert should_handle_message(source_event, "hello") is True


def test_should_handle_group_message_addressed_to_bot():
    source_event = event(message_type="group", to_me=True)

    assert should_record_message(source_event, "hello") is True
    assert should_reply_to_message(source_event) is True
    assert should_handle_message(source_event, "hello") is True


@pytest.mark.parametrize("target,expected", [(654321, True), ("654321", True), ("123456", False), ("all", False), (None, False)])
def test_group_message_checks_middle_mention_target(target, expected):
    source_event = event(message=[
        {"type": "text", "data": {"text": "请问"}},
        {"type": "at", "data": {"qq": target}},
        {"type": "text", "data": {"text": "你怎么看？"}},
    ])

    assert should_reply_to_message(source_event) is expected
    assert should_handle_message(source_event, _message_text_from_event(source_event)) is expected


def test_group_message_checks_object_mention_segments():
    source_event = event(message=[SimpleNamespace(type="at", data={"qq": "654321"})])

    assert should_reply_to_message(source_event) is True


def test_message_text_from_event_keeps_image_placeholder():
    source_event = event(
        message=[
            {"type": "image", "data": {"file": "abc.jpg"}},
        ]
    )

    assert _message_text_from_event(source_event) == "[图片]"


def test_message_text_from_event_keeps_text_and_image_placeholder():
    source_event = event(
        message=[
            {"type": "text", "data": {"text": "看这个"}},
            {"type": "image", "data": {"file": "abc.jpg"}},
        ]
    )

    assert _message_text_from_event(source_event) == "看这个 [图片]"


def test_message_text_from_event_ignores_reply_segment():
    source_event = event(
        message=[
            {"type": "reply", "data": {"id": "m0"}},
            {"type": "text", "data": {"text": "就是这个"}},
        ]
    )

    assert _message_text_from_event(source_event) == "就是这个"


def test_context_from_group_event_captures_reply_message_id(monkeypatch):
    class FakeGroupMessageEvent:
        pass

    class FakePrivateMessageEvent:
        pass

    monkeypatch.setattr("qq_group_chatter.plugins.chat.GroupMessageEvent", FakeGroupMessageEvent)
    monkeypatch.setattr("qq_group_chatter.plugins.chat.PrivateMessageEvent", FakePrivateMessageEvent)
    source_event = FakeGroupMessageEvent()
    source_event.group_id = 888888
    source_event.user_id = 123456
    source_event.message_id = "m1"
    source_event.time = 123.0
    source_event.sender = SimpleNamespace(card="群名片", nickname="QQ昵称")
    source_event.message = [
        {"type": "reply", "data": {"id": "m0"}},
        {"type": "text", "data": {"text": "就是这个"}},
    ]

    context = _context_from_event(source_event)

    assert context is not None
    assert context.reply_to_message_id == "m0"


@pytest.mark.parametrize("message_type", ["private", "group"])
@pytest.mark.parametrize("reply", [SimpleNamespace(message_id=987654), {"message_id": 987654}])
def test_context_reads_reply_after_adapter_removes_segment(monkeypatch, message_type, reply):
    class GroupEvent:
        pass

    class PrivateEvent:
        pass

    monkeypatch.setattr("qq_group_chatter.plugins.chat.GroupMessageEvent", GroupEvent)
    monkeypatch.setattr("qq_group_chatter.plugins.chat.PrivateMessageEvent", PrivateEvent)
    source_event = PrivateEvent() if message_type == "private" else GroupEvent()
    source_event.group_id = 888888
    source_event.user_id = 123456
    source_event.self_id = 654321
    source_event.message_id = 987655
    source_event.time = 123.0
    source_event.sender = SimpleNamespace(nickname="tester")
    source_event.message = [{"type": "text", "data": {"text": "我引用了谁"}}]
    source_event.reply = reply
    context = _context_from_event(source_event)
    assert context.reply_to_message_id == "987654"
    assert context.conversation_type == message_type


def test_context_from_group_event_uses_group_card_before_nickname(monkeypatch):
    class FakeGroupMessageEvent:
        pass

    class FakePrivateMessageEvent:
        pass

    monkeypatch.setattr("qq_group_chatter.plugins.chat.GroupMessageEvent", FakeGroupMessageEvent)
    monkeypatch.setattr("qq_group_chatter.plugins.chat.PrivateMessageEvent", FakePrivateMessageEvent)
    source_event = FakeGroupMessageEvent()
    source_event.group_id = 888888
    source_event.user_id = 123456
    source_event.message_id = "m1"
    source_event.time = 123.0
    source_event.sender = SimpleNamespace(card="群名片", nickname="QQ昵称")

    context = _context_from_event(source_event)

    assert context is not None
    assert context.nickname == "群名片"


def test_context_from_group_event_captures_bot_identity(monkeypatch):
    class FakeGroupMessageEvent:
        pass

    class FakePrivateMessageEvent:
        pass

    monkeypatch.setattr("qq_group_chatter.plugins.chat.GroupMessageEvent", FakeGroupMessageEvent)
    monkeypatch.setattr("qq_group_chatter.plugins.chat.PrivateMessageEvent", FakePrivateMessageEvent)
    source_event = FakeGroupMessageEvent()
    source_event.self_id = 654321
    source_event.group_id = 888888
    source_event.user_id = 123456
    source_event.message_id = "m1"
    source_event.time = 123.0
    source_event.sender = SimpleNamespace(card="群名片", nickname="QQ昵称")

    context = _context_from_event(source_event)

    assert context is not None
    assert context.bot_user_id == "654321"
    assert context.bot_nickname == "神奈"


def test_context_from_group_event_marks_to_me_as_addressed_to_bot(monkeypatch):
    class FakeGroupMessageEvent:
        pass

    class FakePrivateMessageEvent:
        pass

    monkeypatch.setattr("qq_group_chatter.plugins.chat.GroupMessageEvent", FakeGroupMessageEvent)
    monkeypatch.setattr("qq_group_chatter.plugins.chat.PrivateMessageEvent", FakePrivateMessageEvent)
    source_event = FakeGroupMessageEvent()
    source_event.group_id = 888888
    source_event.user_id = 123456
    source_event.message_id = "m1"
    source_event.time = 123.0
    source_event.to_me = True
    source_event.sender = SimpleNamespace(card="群名片", nickname="QQ昵称")

    context = _context_from_event(source_event)

    assert context is not None
    assert context.is_addressed_to_bot is True


def test_context_from_group_event_falls_back_to_nickname_when_card_is_blank(monkeypatch):
    class FakeGroupMessageEvent:
        pass

    class FakePrivateMessageEvent:
        pass

    monkeypatch.setattr("qq_group_chatter.plugins.chat.GroupMessageEvent", FakeGroupMessageEvent)
    monkeypatch.setattr("qq_group_chatter.plugins.chat.PrivateMessageEvent", FakePrivateMessageEvent)
    source_event = FakeGroupMessageEvent()
    source_event.group_id = 888888
    source_event.user_id = 123456
    source_event.message_id = "m1"
    source_event.time = 123.0
    source_event.sender = SimpleNamespace(card="  ", nickname="QQ昵称")

    context = _context_from_event(source_event)

    assert context is not None
    assert context.nickname == "QQ昵称"


class FakeBot:
    def __init__(self, raises=None):
        self.raises = raises
        self.sent = []

    async def send(self, event, message):
        if self.raises:
            raise self.raises
        self.sent.append({"event": event, "message": message})
        return {"message_id": 987654}


class FakeOrchestrator:
    def __init__(self):
        self.recorded = []
        self.recorded_user_messages = []
        self.handle_calls = []
        self.record_notice = None
        self.recorded_message_ids = []

    async def record_assistant_reply(self, reply, on_memory_error_notice=None, *, message_id=None):
        self.recorded.append(reply)
        self.recorded_message_ids.append(message_id)
        return self.record_notice

    async def record_user_message(self, *, context, user_message):
        self.recorded_user_messages.append(
            {
                "context": context,
                "user_message": user_message,
            }
        )

    async def handle_message(self, *, context, user_message, on_search_start=None):
        self.handle_calls.append(
            {
                "context": context,
                "user_message": user_message,
                "on_search_start": on_search_start,
            }
        )
        if on_search_start is not None:
            await on_search_start("我查一下再回你。")
        return PendingAssistantReply(
            context=context,
            content="搜索最终答案",
            timestamp=125.0,
        )


@pytest.mark.parametrize("case", ["middle", "bare", "stripped", "stripped_without_segments", "other", "all", "empty"])
async def test_group_mentions_through_message_handler(monkeypatch, case):
    class GroupEvent(SimpleNamespace):
        def get_plaintext(self):
            return "".join(segment["data"].get("text", "") for segment in getattr(self, "message", []))

    monkeypatch.setattr("qq_group_chatter.plugins.chat.GroupMessageEvent", GroupEvent)
    source_event = GroupEvent(
        message_type="group", to_me=case.startswith("stripped"), self_id=654321,
        group_id=888888, user_id=123456, message_id="m2", time=123.0,
        sender=SimpleNamespace(card="alice", nickname="alice"), message=[],
    )
    if case in {"middle", "bare", "other", "all"}:
        target = {"other": "111111", "all": "all"}.get(case, "654321")
        source_event.message = [{"type": "at", "data": {"qq": target}}]
    if case == "middle":
        source_event.message.insert(0, {"type": "text", "data": {"text": "请问"}})
        source_event.message.append({"type": "text", "data": {"text": "你怎么看？"}})
    if case == "stripped":
        source_event.message = [{"type": "text", "data": {"text": "   "}}]
    if case == "stripped_without_segments":
        del source_event.message
    bot = FakeBot()
    orchestrator = FakeOrchestrator()

    await _handle_message_event(bot, source_event, orchestrator)

    if case in {"other", "all", "empty"}:
        assert orchestrator.handle_calls == []
        assert bot.sent == []
        return
    assert len(orchestrator.handle_calls) == 1
    call = orchestrator.handle_calls[0]
    assert call["context"].is_addressed_to_bot is True
    expected = "请问 你怎么看？" if case == "middle" else "[用户仅提及了神奈，未附文字]"
    assert call["user_message"] == expected
    assert orchestrator.recorded_user_messages == []
    assert bot.sent[-1]["message"] == "搜索最终答案"
    assert len(orchestrator.recorded) == 1


def context():
    return build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m1",
        nickname="alice",
        timestamp=123.0,
    )


async def test_group_message_not_addressed_to_bot_is_recorded_without_reply(monkeypatch):
    class FakeGroupMessageEvent:
        pass

    class FakePrivateMessageEvent:
        pass

    monkeypatch.setattr("qq_group_chatter.plugins.chat.GroupMessageEvent", FakeGroupMessageEvent)
    monkeypatch.setattr("qq_group_chatter.plugins.chat.PrivateMessageEvent", FakePrivateMessageEvent)
    source_event = FakeGroupMessageEvent()
    source_event.message_type = "group"
    source_event.to_me = False
    source_event.self_id = 654321
    source_event.group_id = 888888
    source_event.user_id = 123456
    source_event.message_id = "m2"
    source_event.time = 123.0
    source_event.sender = SimpleNamespace(card="alice", nickname="alice")
    source_event.message = [{"type": "text", "data": {"text": "刚刚说的上下文"}}]

    bot = FakeBot()
    orchestrator = FakeOrchestrator()

    await _handle_message_event(bot, source_event, orchestrator)

    assert orchestrator.recorded_user_messages[0]["user_message"] == "刚刚说的上下文"
    assert orchestrator.handle_calls == []
    assert bot.sent == []


def pending_reply():
    return PendingAssistantReply(
        context=context(),
        content="ok",
        timestamp=124.0,
    )


async def test_send_reply_records_assistant_after_send_success():
    bot = FakeBot()
    orchestrator = FakeOrchestrator()
    source_event = event(to_me=True)
    reply = pending_reply()

    await _send_reply_and_record(bot, source_event, reply, orchestrator)

    assert bot.sent == [{"event": source_event, "message": "ok"}]
    assert orchestrator.recorded == [reply]
    assert orchestrator.recorded_message_ids == ["987654"]


@pytest.mark.parametrize("separator", ["\n\n", "\r\n\r\n", "\n \t\n\n"])
async def test_send_reply_sends_paragraphs_with_delay_and_records_once(monkeypatch, separator):
    actions = []
    orchestrator = FakeOrchestrator()

    class RecordingBot(FakeBot):
        async def send(self, event, message):
            assert orchestrator.recorded == []
            actions.append(message)
            await super().send(event, message)
            return {"message_id": len(self.sent)}

    async def sleep(seconds):
        actions.append(seconds)

    monkeypatch.setattr("qq_group_chatter.plugins.chat.asyncio.sleep", sleep)
    reply = replace(pending_reply(), content=separator.join(["第一段\n仍在第一段", "第二段", "第三段"]))
    await _send_reply_and_record(RecordingBot(), event(to_me=True), reply, orchestrator)

    assert actions == ["第一段\n仍在第一段", 1, "第二段", 1, "第三段"]
    assert orchestrator.recorded == [reply]
    assert orchestrator.recorded_message_ids == ["3"]


async def test_send_reply_stops_on_partial_failure_without_recording_full_reply(monkeypatch):
    class FailingBot(FakeBot):
        async def send(self, event, message):
            if self.sent:
                raise RuntimeError("second paragraph failed")
            return await super().send(event, message)

    async def sleep(seconds):
        pass

    monkeypatch.setattr("qq_group_chatter.plugins.chat.asyncio.sleep", sleep)
    bot = FailingBot()
    orchestrator = FakeOrchestrator()
    reply = replace(pending_reply(), content="第一段\n\n第二段\n\n第三段")
    with pytest.raises(RuntimeError, match="second paragraph failed"):
        await _send_reply_and_record(bot, event(to_me=True), reply, orchestrator)
    assert [item["message"] for item in bot.sent] == ["第一段"]
    assert orchestrator.recorded == []


async def test_send_reply_sends_memory_error_notice_after_record_success():
    bot = FakeBot()
    orchestrator = FakeOrchestrator()
    orchestrator.record_notice = "记忆好像出了点小问题。"
    source_event = event(to_me=True)
    reply = pending_reply()

    await _send_reply_and_record(bot, source_event, reply, orchestrator)

    assert [item["message"] for item in bot.sent] == [
        "ok",
        "记忆好像出了点小问题。",
    ]
    assert orchestrator.recorded == [reply]


async def test_send_reply_logs_error_when_memory_notice_send_fails(monkeypatch):
    class NoticeFailingBot(FakeBot):
        async def send(self, event, message):
            if message == "记忆好像出了点小问题。":
                raise RuntimeError("notice send failed")
            await super().send(event, message)

    bot = NoticeFailingBot()
    orchestrator = FakeOrchestrator()
    orchestrator.record_notice = "记忆好像出了点小问题。"
    recorded_errors = []
    monkeypatch.setattr(
        "qq_group_chatter.plugins.chat.record_error",
        lambda stage, exc: recorded_errors.append({"stage": stage, "exc": exc}),
    )

    await _send_reply_and_record(bot, event(to_me=True), pending_reply(), orchestrator)

    assert [item["message"] for item in bot.sent] == ["ok"]
    assert recorded_errors[0]["stage"] == "memory_error_notice_send"


async def test_send_reply_logs_error_and_does_not_record_when_send_fails(monkeypatch):
    error = RuntimeError("send failed")
    bot = FakeBot(raises=error)
    orchestrator = FakeOrchestrator()
    recorded_errors = []
    monkeypatch.setattr(
        "qq_group_chatter.plugins.chat.record_error",
        lambda stage, exc: recorded_errors.append({"stage": stage, "exc": exc}),
    )

    with pytest.raises(RuntimeError, match="send failed"):
        await _send_reply_and_record(bot, event(to_me=True), pending_reply(), orchestrator)

    assert orchestrator.recorded == []
    assert recorded_errors == [{"stage": "send_reply", "exc": error}]


async def test_regular_chat_sends_llm_search_notice_before_final_reply():
    bot = FakeBot()
    orchestrator = FakeOrchestrator()
    source_event = event(to_me=True)

    await _handle_regular_chat(
        bot,
        source_event,
        context(),
        "DeepSeek 今天有什么新闻？",
        orchestrator,
    )

    assert [item["message"] for item in bot.sent] == [
        "我查一下再回你。",
        "搜索最终答案",
    ]
    assert orchestrator.recorded[0].content == "搜索最终答案"


async def test_search_phrase_goes_through_regular_chat():
    bot = FakeBot()
    orchestrator = FakeOrchestrator()
    source_event = event(to_me=True)

    await _handle_regular_chat(
        bot,
        source_event,
        context(),
        "搜一下 DeepSeek 最新消息",
        orchestrator,
    )

    assert orchestrator.handle_calls[0]["user_message"] == "搜一下 DeepSeek 最新消息"
    assert [item["message"] for item in bot.sent] == [
        "我查一下再回你。",
        "搜索最终答案",
    ]


async def test_custom_keywords_live_group_scope_and_restart(tmp_path, monkeypatch):
    from qq_group_chatter.plugins import chat
    from qq_group_chatter.services.group_keywords import GroupKeywords

    path = tmp_path / "keywords.json"
    store = GroupKeywords(path)
    monkeypatch.setattr(chat, "group_keywords", store)
    monkeypatch.setattr(chat, "CHAT_KEYWORD_TRIGGER_ENABLED", True)
    context = build_group_conversation_context(group_id=1, bot_user_id=654321, user_id=123,
        nickname="member", message_id=1, timestamp=1)

    def matches(text, group=1, **kwargs):
        return should_reply_to_message(event(group_id=group,
            message=[{"type": "text", "data": {"text": text}}], **kwargs))

    update = store.tool().execute
    assert matches("神奈") and not matches("小奈")
    await update(context=context, action="add", keywords=["小奈", " 小奈 ", "奈奈"])
    assert matches("请问小奈在吗") and not matches("小奈", group=2)
    assert store.words(654321, 1) == ["神奈", "小奈", "奈奈"]
    assert store.words(111, 1) == ["神奈"]
    await update(context=replace(context, user_id="456"), action="set", keywords=["奈奈"])
    assert not matches("神奈，在吗", to_me=True)
    assert matches("奈奈")
    assert GroupKeywords(path).words(654321, 1) == ["奈奈"]
    assert "error" in await update(context=context, action="add", keywords=[" "])
    assert "error" in await update(context=replace(context, conversation_type="private"), action="reset")
    await update(context=context, action="remove", keywords=["奈奈"])
    assert not matches("奈奈") and not matches("神奈")
    assert matches("卫戍集结")
    assert matches("神奈", original_message=[{"type": "at", "data": {"qq": "654321"}}])
    await update(context=context, action="reset")
    assert matches("神奈")


@pytest.mark.parametrize("kind,content", [
    ("private", "[at:123456]"), ("group", "[at:all]"), ("group", "[at:200]"),
    ("group", "[at:123456]" * 6), ("group", "开头[at:123456]\n\n[at:404]"),
])
async def test_invalid_inline_mention_does_not_ping_anyone(kind, content):
    from unittest.mock import AsyncMock
    bot = FakeBot()
    bot.call_api = AsyncMock(return_value=[{"user_id": 123456}, {"user_id": 200}])
    ctx = replace(context(), conversation_type=kind, bot_user_id="200")
    reply = replace(pending_reply(), context=ctx, content=content)
    orchestrator = FakeOrchestrator()
    await _send_reply_and_record(bot, event(), reply, orchestrator)
    assert len(bot.sent) == 1
    assert isinstance(bot.sent[0]["message"], str)
    assert "[at:" not in bot.sent[0]["message"]
    assert orchestrator.recorded[0].content == bot.sent[0]["message"]
