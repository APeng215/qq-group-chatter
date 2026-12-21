import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from qq_group_chatter.agent.deepseek_llm import DeepSeekChatLLM, ToolModelResponse
from qq_group_chatter.agent.limits import AgentLimits
from qq_group_chatter.services.scheduled_generation import generate_task_text
from qq_group_chatter.agent.chat_agent import ChatAgent
from qq_group_chatter.models import LongTermMemoryBundle
from qq_group_chatter.agent.tools import AgentTool, ToolRegistry
from qq_group_chatter.services.deepseek_search import DeepSeekSearchClient


def call(name, arguments, identifier="c1"):
    return {"id": identifier, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}

class Model:
    model = "deepseek-flash"
    trace_store = None
    def __init__(self, steps):
        self.steps = iter(steps)
        self.messages = []
    async def ainvoke_messages(self, messages, **kwargs):
        self.messages.append(json.loads(json.dumps(messages)))
        content, calls = next(self.steps)
        return ToolModelResponse(content, calls, "private thought", "tool_calls" if calls else "stop", None)

async def run(model, registry, **kwargs):
    return await generate_task_text(model, registry, kwargs.pop("limits", AgentLimits()), prompt="hello",
        system_prompt="system", context=SimpleNamespace(round_id="round", conversation_type="group"), **kwargs)

async def test_tools_continue_cache_and_keep_reasoning_private():
    executed = []
    async def tool(query):
        executed.append(query)
        return {"answer": query}
    registry = ToolRegistry()
    registry.register(AgentTool("web_search", "search", {"type": "object", "required": ["query"]}, tool))
    model = Model([( "我去翻翻第一条～", [call("web_search", {"query": "one"})]),
                   ("", [call("web_search", {"query": "one"}, "c2")]),
                   ("", [call("web_search", {"query": "two"}, "c3")]), ("final", [])])
    assert await run(model, registry) == "final"
    assert executed == ["one", "two"]
    assert model.messages[1][2]["reasoning_content"] == "private thought"
    assert model.messages[1][3]["tool_call_id"] == "c1"


async def test_tool_loop_passes_trusted_context_without_exposing_it_in_schema():
    received = []

    async def tool(*, context):
        received.append(context.round_id)
        return {"group_name": "test"}

    registry = ToolRegistry()
    registry.register(AgentTool("group_info", "group", {"type": "object", "additionalProperties": False},
                                tool, requires_context=True))
    model = Model([("", [call("group_info", {})]), ("done", [])])
    assert await run(model, registry) == "done"
    assert received == ["round"]
    assert "context" not in str(registry.definitions())


async def test_mutable_tool_results_are_not_cached():
    calls = []

    async def roster():
        calls.append(True)
        return {"total": len(calls)}

    registry = ToolRegistry()
    registry.register(AgentTool("roster", "roster", {"type": "object"}, roster, cacheable=False))
    model = Model([("", [call("roster", {})]), ("", [call("roster", {}, "c2")]), ("done", [])])
    assert await run(model, registry) == "done"
    assert len(calls) == 2

async def test_schema_errors_unknown_tools_and_timeout_recover():
    async def slow(query):
        await asyncio.sleep(1)
    registry = ToolRegistry()
    registry.register(AgentTool("slow", "slow", {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}, slow))
    assert (await registry.call("slow", {"query": 2}))["error"] == "invalid_arguments"
    assert (await registry.call("missing", {}))["error"] == "unknown_tool"
    model = Model([("", [call("slow", {"query": "x"})]), ("recovered", [])])
    assert await run(model, registry, limits=AgentLimits(tool_timeout=.01)) == "recovered"
    assert "tool_timeout" in model.messages[1][-1]["content"]

async def test_limits_and_round_timeout():
    registry = ToolRegistry()
    model = Model([("", [call("missing", {})]), ("partial results", [])])
    assert await run(model, registry, limits=AgentLimits(model_calls=2, tool_calls=1)) == "partial results"
    class Slow:
        async def ainvoke_messages(self, *args, **kwargs):
            await asyncio.sleep(1)
    answer = await run(Slow(), registry, limits=AgentLimits(round_timeout=.01))
    assert answer and "限制" not in answer


async def test_default_loop_exceeds_previous_model_and_tool_limits():
    executed = []
    async def tool(user_id):
        executed.append(user_id)
        return {"added": user_id}
    registry = ToolRegistry()
    registry.register(AgentTool("add", "add", {"type": "object"}, tool))
    model = Model([("", [call("add", {"user_id": str(i)}, str(i))]) for i in range(20)] + [("all added", [])])
    assert await run(model, registry) == "all added"
    assert len(executed) == 20
    assert len(model.messages) == 21
    assert len([m for m in model.messages[-1] if m["role"] == "tool"]) == 20


def test_zero_env_disables_count_limits(monkeypatch):
    monkeypatch.setenv("AGENT_MAX_MODEL_CALLS", "0")
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "0")
    assert AgentLimits.from_env().model_calls == AgentLimits.from_env().tool_calls == 0
    with pytest.raises(ValueError):
        AgentLimits(model_calls=-1)

async def test_search_fetch_retry_and_truncation(monkeypatch):
    requests = []
    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429)
        if request.url.path.endswith("search"):
            return httpx.Response(200, json={"results": [{"title": "t", "url": "https://example.com", "snippet": "s", "content": "abcd", "date": "2026"}, {"url": "https://example.com/empty"}]})
        return httpx.Response(200, json={"title": "page", "content": "abcdef"})
    monkeypatch.setenv("WEB_SEARCH_MAX_RAW_CONTENT_CHARS_PER_RESULT", "3")
    monkeypatch.setenv("WEB_FETCH_MAX_CONTENT_CHARS", "4")
    client = DeepSeekSearchClient("test", transport=httpx.MockTransport(respond))
    data = await client.search("神奈")
    assert len(requests) == 2
    assert json.loads(requests[-1].content) == {"query": "神奈", "count": 5, "need_content": True}
    assert data["results"][0]["content"] == "abc"
    assert data["results"][0]["truncated"] is True
    assert len(data["results"]) == 2
    assert (await client.fetch("https://example.com"))["content"] == "abcd"
    assert (await client.search("x" * 129))["error"] == "invalid_query"
    assert (await client.fetch("file:///secret"))["error"] == "invalid_url"

async def test_non_retryable_http_errors():
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(401)
    client = DeepSeekSearchClient("test", transport=httpx.MockTransport(respond))
    assert (await client.search("x"))["error"] == "http_401"
    assert len(requests) == 1

def test_keyword_switch_and_preprocessed_events(monkeypatch):
    from qq_group_chatter.plugins import chat
    def event(text, *, to_me=False, original=None):
        message = [{"type": "text", "data": {"text": text}}]
        return SimpleNamespace(message_type="group", message=message, self_id=123,
            to_me=to_me, original_message=original if original is not None else message)
    monkeypatch.setattr(chat, "CHAT_KEYWORD_TRIGGER_ENABLED", True)
    assert chat.should_reply_to_message(event("  神奈在吗"))
    assert chat.should_reply_to_message(event("我觉得神奈很可爱"))
    assert chat.should_reply_to_message(event("你怎么看，神奈"))
    assert not chat.should_reply_to_message(event("大家在吗"))
    monkeypatch.setattr(chat, "CHAT_KEYWORD_TRIGGER_ENABLED", False)
    assert not chat.should_reply_to_message(event("神奈在吗"))
    assert not chat.should_reply_to_message(event("我觉得神奈很可爱"))
    original = [{"type": "text", "data": {"text": "神奈在吗"}}]
    assert not chat.should_reply_to_message(event("在吗", to_me=True, original=original))
    original.insert(0, {"type": "at", "data": {"qq": "123"}})
    assert chat.should_reply_to_message(event("在吗", to_me=True, original=original))

def test_duplicate_and_invalid_plugin_config():
    from pathlib import Path
    import uuid
    tmp_path = Path('tests/.tmp/tools') / uuid.uuid4().hex
    tmp_path.mkdir(parents=True)
    registry = ToolRegistry()
    async def execute():
        return "ok"
    tool = AgentTool("x", "x", {"type": "object"}, execute)
    registry.register(tool)
    with pytest.raises(ValueError, match="Duplicate"):
        registry.register(tool)
    path = tmp_path / "tools.json"
    path.write_text(json.dumps({"python": [{"factory": "missing_plugin_xyz:create"}]}))
    with pytest.raises(ModuleNotFoundError):
        registry.load_config(path)

@pytest.mark.parametrize("transport", ["stdio", "streamable_http"])
async def test_mcp_transport_lifecycle_and_mixed_python_tools(monkeypatch, transport):
    import mcp
    import mcp.client.stdio
    import mcp.client.streamable_http
    from contextlib import asynccontextmanager
    events = []
    @asynccontextmanager
    async def connect(*args, **kwargs):
        events.append("connect")
        yield (object(), object(), None)
        events.append("close")
    class Session:
        def __init__(self, *args): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): events.append("session_closed")
        async def initialize(self): pass
        async def list_tools(self, cursor=None):
            return SimpleNamespace(tools=[SimpleNamespace(name="echo", description="echo", inputSchema={"type": "object"})], nextCursor=None)
        async def call_tool(self, name, arguments):
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="remote")], isError=False)
    monkeypatch.setattr(mcp, "ClientSession", Session)
    monkeypatch.setattr(mcp.client.stdio, "stdio_client", connect)
    monkeypatch.setattr(mcp.client.streamable_http, "streamablehttp_client", connect)
    registry = ToolRegistry()
    registry.servers["server"] = {"transport": transport, "command": "python", "url": "https://example.com/mcp"}
    async def local(): return "local"
    registry.register(AgentTool("local", "local", {"type": "object"}, local))
    await registry.start()
    model = Model([("", [call("server__echo", {})]), ("", [call("local", {}, "c2")]), ("mixed", [])])
    assert await run(model, registry) == "mixed"
    await registry.stop()
    assert "server__echo" not in registry.tools
    assert "local" in registry.tools
    assert events == ["connect", "session_closed", "close"]

async def test_failed_mcp_server_does_not_break_python_tools(monkeypatch):
    import mcp.client.stdio
    from contextlib import asynccontextmanager
    @asynccontextmanager
    async def broken(*args, **kwargs):
        raise OSError("disconnected")
        yield
    monkeypatch.setattr(mcp.client.stdio, "stdio_client", broken)
    registry = ToolRegistry()
    registry.servers["broken"] = {"transport": "stdio", "command": "python"}
    await registry.start()
    assert registry.definitions() == []
    await registry.stop()

async def test_search_then_fetch_in_same_round():
    registry = ToolRegistry()
    async def search(query): return {"results": [{"url": "https://example.com"}]}
    async def fetch(url): return {"content": "verified page"}
    registry.register(AgentTool("web_search", "search", {"type": "object"}, search))
    registry.register(AgentTool("web_fetch", "fetch", {"type": "object"}, fetch))
    model = Model([("", [call("web_search", {"query": "x"})]),
                   ("", [call("web_fetch", {"url": "https://example.com"}, "c2")]), ("verified", [])])
    assert await run(model, registry) == "verified"
    assert "verified page" in model.messages[-1][-1]["content"]

def test_real_onebot_nickname_preprocessing_respects_disabled_switch(monkeypatch):
    from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message
    from nonebot.adapters.onebot.v11.bot import _check_nickname
    from qq_group_chatter.plugins import chat
    event = GroupMessageEvent(time=1, self_id=123, post_type="message", sub_type="normal",
        user_id=456, message_type="group", message_id=1, group_id=789,
        message=Message("神奈，在吗"), original_message=Message("神奈，在吗"),
        raw_message="神奈，在吗", font=0, sender={"user_id": 456, "nickname": "tester"})
    bot = SimpleNamespace(config=SimpleNamespace(nickname={"神奈"}))
    _check_nickname(bot, event)
    assert event.to_me
    monkeypatch.setattr(chat, "CHAT_KEYWORD_TRIGGER_ENABLED", False)
    assert not chat.should_reply_to_message(event)
    monkeypatch.setattr(chat, "CHAT_KEYWORD_TRIGGER_ENABLED", True)
    assert chat.should_reply_to_message(event)


@pytest.mark.parametrize("text,bare", [("凑企鹅", True), ("凑企鹅！！", True), ("凑企鹅，帮我查天气", False),
                                       ("凑企鹅，以后也叫你小奈", False)])
async def test_existing_wake_word_is_not_a_new_agreement(chat_harness, tmp_path, monkeypatch, text, bare):
    from qq_group_chatter.plugins import chat
    from qq_group_chatter.services.group_keywords import GroupKeywords
    from qq_group_chatter.models import build_group_conversation_context
    from qq_group_chatter.agent.chat_agent import _format_addressed_to_bot

    store = GroupKeywords(tmp_path / "words.json")
    monkeypatch.setattr(chat, "group_keywords", store)
    monkeypatch.setattr(chat, "CHAT_KEYWORD_TRIGGER_ENABLED", True)
    ctx = build_group_conversation_context(group_id=1, bot_user_id=9, user_id=2,
        message_id=3, timestamp=1, nickname="test", is_addressed_to_bot=True)
    await store.configure(context=ctx, action="add", keywords=["企鹅", "凑企鹅"])
    event = SimpleNamespace(group_id=1, self_id=9, message=[{"type":"text","data":{"text":text}}])
    ctx = chat._enrich_context(ctx, event)
    assert ctx.wake_keyword == "凑企鹅" and ctx.keyword_only == bare
    assert "凑企鹅" in _format_addressed_to_bot(ctx)
    registry = ToolRegistry()
    registry.register(store.tool())
    registry.register(AgentTool("web_search", "search", {"type": "object"}, None))
    class WakeModel(Model):
        async def ainvoke_messages(self, messages, **kwargs):
            names = [t["function"]["name"] for t in kwargs["tools"]]
            assert ("mcp__qq__group_keywords" in names) == (not bare)
            assert "mcp__qq__web_search" in names
            return await super().ainvoke_messages(messages, **kwargs)
    steps = [] if bare else [("", [call("mcp__qq__group_keywords", {"action": "add", "keywords": ["小奈"]})])]
    model = WakeModel([*steps, ("在呢", [])])
    result = await ChatAgent(model, tools=registry, harness=chat_harness).generate_reply(
        context=ctx, user_message=text, short_term_messages=[], long_term_memory=LongTermMemoryBundle([], []))
    assert result.content == "在呢"
    assert ("小奈" in store.words(9, 1)) == (not bare)


async def test_only_search_not_fetch_notifies_during_mixed_round(chat_harness):
    from qq_group_chatter.models import build_group_conversation_context
    registry = ToolRegistry()
    async def execute():
        return {"ok": True}
    names = ["group_info", "scheduled_task", "custom__read", "web_fetch", "web_search"]
    for name in names:
        registry.register(AgentTool(name, name, {"type": "object"}, execute))
    notices = []
    model = Model([("我去找找原文～" if name == "web_search" else "",
                    [call("mcp__qq__" + name, {}, f"call_{i}")]) for i, name in enumerate(names)] + [("好啦", [])])
    ctx = build_group_conversation_context(group_id=1, user_id=2, message_id=3, timestamp=1, nickname="test")
    reply = await ChatAgent(model, tools=registry, harness=chat_harness).generate_reply(
        context=ctx, user_message="查新闻", short_term_messages=[], long_term_memory=LongTermMemoryBundle([], []),
        on_search_start=lambda text: notices.append((len(model.messages), text)))
    assert reply.content == "好啦"
    assert notices == [(5, "我去找找原文～")]


async def test_rephrasing_hidden_tool_name_never_repeats_writes():
    calls = []
    async def execute():
        calls.append(1)
        return {"created": True}
    registry = ToolRegistry()
    registry.register(AgentTool("scheduled_task", "schedule", {"type": "object"}, execute, cacheable=False))
    action = call("scheduled_task", {})
    for final in [("明早九点叫你", []), ("", [action]), ("scheduled_task", [])]:
        model = Model([("", [action]), ("调用 scheduled_task 成功", []), final])
        reply = await run(model, registry)
        assert reply and "scheduled_task" not in reply
        if final[0] == "明早九点叫你":
            assert reply == final[0]
    assert len(calls) == 3


async def test_case_events_distinguish_attempt_from_success(caplog):
    caplog.set_level("INFO", logger="qq_group_chatter")
    model = Model([("", [call("missing_tool", {"query": "secret-query"})]), ("secret-answer", [])])
    await run(model, ToolRegistry())
    rows = [json.loads(r.message) for r in caplog.records if getattr(r, "case_event", False)]
    assert [r["tool_count"] for r in rows if r["event"] == "model_response"] == [1, 0]
    result = next(r for r in rows if r["event"] == "tool_finished")
    assert result["result"] == "error" and result["reason"] == "unknown_tool"
    assert [r["decision"] for r in rows if r["event"] == "agent_decision"] == ["tools", "reply"]
    assert all(s not in caplog.text for s in ("secret-query", "secret-answer", "private thought"))


@pytest.mark.parametrize("text", [
    "神奈，帮我喊一下平时打卫戍的队友",
    "神奈，把上回一起玩卫戍的叫来吧",
    "神奈，刚说的那件事先别办了",
    "神奈，改成明天下午吧",
])
async def test_natural_requests_reach_harness_without_command_syntax(chat_harness, text, monkeypatch, tmp_path):
    from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message
    from qq_group_chatter.plugins import chat
    from unittest.mock import AsyncMock
    from qq_group_chatter.services.group_keywords import GroupKeywords

    monkeypatch.setattr(chat, "group_keywords", GroupKeywords(tmp_path / "words.json"))
    monkeypatch.setattr(chat, "CHAT_KEYWORD_TRIGGER_ENABLED", True)
    event = GroupMessageEvent(time=1, self_id=123, post_type="message", sub_type="normal",
        user_id=456, message_type="group", message_id=1, group_id=789,
        message=Message(text), original_message=Message(text),
        raw_message=text, font=0, sender={"user_id": 456, "nickname": "tester"})
    model = Model([("收到", [])])
    agent = ChatAgent(model, harness=chat_harness)

    async def handle(**kwargs):
        await agent.generate_reply(context=kwargs["context"], user_message=kwargs["user_message"],
                                   short_term_messages=[], long_term_memory=LongTermMemoryBundle([], []))

    bot = SimpleNamespace(send=AsyncMock())
    await chat._handle_message_event(bot, event, SimpleNamespace(handle_message=handle))
    assert text in model.messages[0][-1]["content"]
    assert "无需固定口令" in model.messages[0][0]["content"]
    assert "身份和授权以系统校验为准" in model.messages[0][0]["content"]
    bot.send.assert_not_awaited()
