import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message, PrivateMessageEvent

from qq_group_chatter.agent.chat_agent import ChatAgent
from qq_group_chatter.agent.deepseek_llm import ToolModelResponse
from qq_group_chatter.agent.harness import Harness
from qq_group_chatter.agent.tools import AgentTool
from qq_group_chatter.models import (ChatMessage, ConversationContext, LongTermMemoryBundle,
                                    ConversationArchiveRecord)
from qq_group_chatter.services.short_term_memory import ShortTermMemoryService


@pytest.mark.parametrize(("private", "tool_name"), [
    (False, "web_search"),
    (True, "web_search"),
    (False, "web_fetch"),
    (False, None),
])
async def test_first_search_notice_without_model_notice(tmp_path, monkeypatch, private, tool_name):
    from qq_group_chatter.orchestrator import ChatOrchestrator
    from qq_group_chatter.plugins import chat

    monkeypatch.setattr(chat, "CHAT_KEYWORD_TRIGGER_ENABLED", True)
    timeline = []
    model_calls = 0

    async def invoke(messages, **kwargs):
        nonlocal model_calls
        model_calls += 1
        if model_calls > 1 or tool_name is None:
            return ToolModelResponse("查到了。", [], None, "stop", None)
        calls = [dict(id=f"call_{i}", type="function", function=dict(
            name=f"mcp__qq__{tool_name}", arguments=json.dumps({"query": query})))
            for i, query in enumerate(("internal query one", "internal query two"))]
        return ToolModelResponse("", calls, None, "tool_calls", None)

    async def run_tool(query):
        timeline.append(("tool", query))
        return {"result": "ok"}

    async def send(event, message):
        timeline.append(("sent", str(message)))
        return {"message_id": len(timeline) + 100}

    memory = SimpleNamespace(search=AsyncMock(return_value=LongTermMemoryBundle([], [])),
                             enqueue_ingestion=AsyncMock())
    history = ShortTermMemoryService()
    llm = SimpleNamespace(ainvoke_messages=invoke, model="deepseek-flash", trace_store=None)
    agent = ChatAgent(llm, harness=Harness(history, tmp_path))
    if tool_name:
        agent.tools.register(AgentTool(tool_name, "search", {
            "type": "object", "required": ["query"], "additionalProperties": False,
            "properties": {"query": {"type": "string"}},
        }, run_tool))
    orch = ChatOrchestrator(short_term_memory=history, long_term_memory=memory, chat_agent=agent)
    text = "神奈，丰川祥子三技能总伤害"
    msg = Message(text)
    fields = dict(time=1700000000, self_id=201, user_id=1, message_id=10, post_type="message",
                  original_message=msg, message=msg, raw_message=text, font=0, sender={"nickname": "tester"})
    event = (PrivateMessageEvent(message_type="private", sub_type="friend", **fields) if private else
             GroupMessageEvent(message_type="group", sub_type="normal", group_id=20, **fields))
    await chat._handle_message_event(SimpleNamespace(self_id="201", send=send), event, orch)
    tools = [("tool", "internal query one"), ("tool", "internal query two")] if tool_name else []
    assert timeline == tools + [("sent", "查到了。")]
    assert model_calls == (2 if tool_name else 1)


async def test_native_resume_and_tools(tmp_path):
    history = ShortTermMemoryService()
    requests, executions = [], []

    async def invoke(messages, *, tools, **kwargs):
        requests.append(messages)
        calls = []
        if len(requests) == 1:
            assert any(t["function"]["name"] == "mcp__qq__web_search" for t in tools)
            calls = [dict(id="call_test", type="function", function=dict(
                name="mcp__qq__web_search", arguments="{}"))]
        return ToolModelResponse("我翻翻今天的消息～" if calls else "done", calls, "reason",
            "tool_calls" if calls else "stop", None, {"prompt_tokens": 3000})

    async def search():
        executions.append(1)
        return {"items": "cached-result"}

    llm = SimpleNamespace(ainvoke_messages=invoke, model="deepseek-flash", trace_store=None)
    notices = []
    for i, cid in enumerate(["qq_group:1", "qq_group:1", "qq_private:1"]):
        agent = ChatAgent(llm, harness=Harness(history, tmp_path))
        agent.tools.register(AgentTool("web_search", "search", {"type": "object", "properties": {}}, search))
        ctx = ConversationContext(cid, "group" if i < 2 else "private", "1", "1" if i < 2 else None,
                                  str(i), None, "tester", 1700000000 + i)
        if i == 1:
            await history.add_message(ChatMessage(cid, "assistant", "done", "0", "bot", "a", 1700000000))
            await history.add_message(ChatMessage(cid, "user", "observed", "2", "other", "b", 1700000000))
        await history.add_message(ChatMessage(cid, "user", "ask", "1", "tester", str(i), ctx.timestamp))
        answer = await agent.generate_reply(context=ctx, user_message="ask", short_term_messages=[],
            long_term_memory=LongTermMemoryBundle([], []), on_search_start=notices.append,
            conversation_archive=[ConversationArchiveRecord(f"transient-{i}", "user", "1", "t", "x", 1)])
        assert answer.content == "done"
    assert executions == [1] and notices == ["我翻翻今天的消息～"]
    assert len(requests) == 4
    assert "transient-0" in str(requests[1]) and "transient-0" not in str(requests[2])
    assert "observed" in str(requests[2]) and str(requests[2]).count("done") == 1
    assert "cached-result" in str(requests[2]) and "cached-result" not in str(requests[3])
    assert not any(b"transient-0" in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())


async def test_compaction(tmp_path, monkeypatch):
    from qq_group_chatter.agent import harness
    monkeypatch.setattr(harness, "PATCH", harness.PATCH + """
- id: compaction-basic
  config:
    thresholdRatio: 0.005
    retainTokens: 100
    headroomTokens: 4096
""")
    history = ShortTermMemoryService()
    requests = []

    async def invoke(messages, **kwargs):
        requests.append(messages)
        return ToolModelResponse("summary-ok", [], None, "stop", None, {"prompt_tokens": 6000})

    llm = SimpleNamespace(ainvoke_messages=invoke, model="deepseek-flash", trace_store=None)
    agent = ChatAgent(llm, harness=Harness(history, tmp_path))
    for i in range(4):
        ctx = ConversationContext("qq_private:1", "private", "1", None, str(i), None, "tester", 1700000000+i)
        answer = await agent.generate_reply(context=ctx, user_message=str(i) + "文本" * 1600,
            short_term_messages=[], long_term_memory=LongTermMemoryBundle([], []))
        assert answer.content == "summary-ok"
    assert len(requests) > 4
    assert "summary-ok" in str(requests[-1])


async def test_schedule_refresh_and_legacy_history(tmp_path):
    from time import time
    from qq_group_chatter.services.scheduled_tasks import ScheduledTasks

    history = ShortTermMemoryService()
    requests = []

    async def invoke(messages, **kwargs):
        requests.append(messages)
        calls = []
        if len(requests) == 1:
            calls.append(dict(id="call_schedule", type="function", function=dict(
                name="mcp__qq__scheduled_task",
                arguments=json.dumps(dict(action="create", delay_minutes=15, text="test-reminder")))))
        return ToolModelResponse("" if calls else "done", calls, "reason",
                                 "tool_calls" if calls else "stop", None)

    llm = SimpleNamespace(ainvoke_messages=invoke, model="deepseek-flash", trace_store=None)
    agent = ChatAgent(llm, harness=Harness(history, tmp_path))
    scheduler = ScheduledTasks(orchestrator=None, path=tmp_path/"tasks.json")
    agent.tools.register(scheduler.tool())
    for i in range(130):
        await history.add_message(ChatMessage("qq_group:1", "user", "legacy-" + str(i), "2", "t", str(i), time()))
    ctx = ConversationContext("qq_group:1", "group", "1", "1", "200", None, "tester", time(), bot_user_id="3")
    answer = await agent.generate_reply(context=ctx, user_message="提醒我", short_term_messages=[],
                                       long_term_memory=LongTermMemoryBundle([], []))
    assert answer.content == "done" and len(scheduler.read()) == 1
    assert "legacy-0" in requests[0][-1]["content"]
    assert "test-reminder" not in requests[0][-1]["content"]
    assert "test-reminder" not in requests[1][1]["content"]
    assert "test-reminder" in str(requests[1][-2]["tool_calls"])
    assert requests[1][-1]["role"] == "tool"


async def test_runtime_directory_separate_from_durable_session(tmp_path, monkeypatch):
    from qq_group_chatter.agent import harness
    import tempfile
    from pathlib import Path

    launch_dirs = []
    original = harness.DeepSeekHarness

    def launch(**kwargs):
        work = Path(kwargs["runtime_cwd"])
        assert work.is_dir() and work != Path(kwargs["cwd"])
        assert Path(kwargs["dsh_home"]).is_relative_to(tmp_path)
        launch_dirs.append(work)
        return original(**kwargs)

    monkeypatch.setattr(harness, "runtime_directory", tempfile.TemporaryDirectory)
    monkeypatch.setattr(harness, "DeepSeekHarness", launch)
    await test_native_resume_and_tools(tmp_path)
    assert len(set(launch_dirs)) == 3
    assert all(not folder.exists() for folder in launch_dirs)


async def test_only_transmitted_images_get_context(tmp_path):
    from qq_group_chatter.agent.deepseek_llm import DeepSeekChatLLM
    from qq_group_chatter.models import ImageAttachment, ImageSnapshot, VisualImage

    requests = []

    async def create(**kwargs):
        requests.append(kwargs["messages"][-1]["content"])
        return SimpleNamespace(choices=[SimpleNamespace(message={"content": "ok"}, finish_reason="stop")],
                               usage=None)

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    history = ShortTermMemoryService()
    agent = ChatAgent(DeepSeekChatLLM(api_key="", client=client), harness=Harness(history, tmp_path))
    await history.add_message(ChatMessage("qq_group:1", "user", "旧记录 [图片]", "2", "t", "old",
                                          1700000000, [ImageAttachment(position=0)]))
    for i in range(3):
        mid = str(i)
        ctx = ConversationContext("qq_group:1", "group", "1", "1", mid, None, "tester", 1700000001+i)
        entries = [dict(message_id="old", status="not_selected", position=0)]
        images = []
        content = "神奈猜猜作品"
        if i:
            content = "前 [图片] 中 [图片] 后 [图片]"
            entries.extend([dict(message_id=mid, position=0, status="unavailable"),
                            dict(message_id=mid, position=1, status="sent", input_index=1, resource_id="a"),
                            dict(message_id=mid, position=2, status="request_limit")])
            images = [VisualImage("a", "image/png", b"test")]
        await history.add_message(ChatMessage(ctx.conversation_id, "user", content, "1", "tester", mid,
            ctx.timestamp, [ImageAttachment(position=j) for j in range(3)] if i else []))
        snapshot = ImageSnapshot(enabled=i != 2, images=images, attachments=entries)
        result = await agent.generate_reply(context=ctx, user_message=content, short_term_messages=[],
            long_term_memory=LongTermMemoryBundle([], []), image_snapshot=snapshot,
            conversation_archive=[ConversationArchiveRecord("文字 [图片]", "user", "2", "t", "old", 1)])
        assert result.content == "ok"
        body = requests[-1]
        assert "[历史图片]" not in str(body) and "[图片未读取" not in str(body)
        if i == 1:
            assert [part["type"] for part in body] == ["text", "text", "image_url"]
            text = body[0]["text"]
            assert "本轮图片对应文本" in text and "中 [图1] 后" in text and "旧记录" not in text
        else:
            assert [part["type"] for part in body] == ["text"]
            assert "本轮图片对应文本" not in body[0]["text"] and "[图1]" not in body[0]["text"]


async def test_due_search_survives_mid_turn_compaction_and_followup(tmp_path, monkeypatch):
    from dataclasses import replace
    from qq_group_chatter.agent import harness

    monkeypatch.setattr(harness, "PATCH", harness.PATCH.replace("0.09", "0.005")
                        .replace("retainTokens: 8000", "retainTokens: 100")
                        .replace("8192", "4096"))
    history = ShortTermMemoryService()
    requests, searches, notices, summaries = [], [], [], []
    instruction = "查询CP33公告，最终回复开头说星星回来了"
    notice = "我翻翻展会公告。"
    rules = ("查前说「先去看看」。", "查后说「星星回来了」。")
    merged = "先去看看～星星回来了"

    async def invoke(messages, *, tools, **kw):
        if "CONTEXT CHECKPOINT COMPACTION" in messages[-1]["content"]:
            summaries.append(messages)
            assert not tools and instruction not in str(messages)
            return ToolModelResponse("轮次摘要：" + merged, [], None, "stop", None, {"prompt_tokens": 1000})
        requests.append(messages)
        assert any(t["function"]["name"] == "mcp__qq__web_search" for t in tools)
        if len(requests) == 1:
            call = dict(id="call_a", type="function", function=dict(name="mcp__qq__web_search",
                        arguments=json.dumps({"query": "CP33", "notice": notice})))
            return ToolModelResponse("", [call], None, "tool_calls", None, {"prompt_tokens": 4000})
        if len(requests) == 2:
            assert summaries and instruction in str(messages) and notice in str(messages)
            assert merged not in str(messages) and all(rule in str(messages) for rule in rules)
            assert any(m["role"] == "tool" and "展会周五开票" in m["content"] for m in messages)
            text = "星星回来了，周五开票。"
        else:
            assert instruction not in str(messages) and notice not in str(messages)
            text = "周五。"
        return ToolModelResponse(text, [], None, "stop", None, {"prompt_tokens": 1000})

    async def search(query):
        searches.append(query)
        return {"answer": "展会周五开票" + "文" * 20000}

    llm = SimpleNamespace(ainvoke_messages=invoke, model="deepseek-flash", trace_store=None)
    agent = ChatAgent(llm, harness=Harness(history, tmp_path))
    agent.tools.register(AgentTool("web_search", "search", {"type": "object",
                         "properties": {"query": {"type": "string"}}}, search))
    ctx = ConversationContext("qq_group:1", "group", "1", "1", "200", None, "tester", 1700000000, bot_user_id="3")
    for context, question, expected in [
        (replace(ctx, scheduled_task_id="abc"), instruction, "星星回来了，周五开票。"),
        (ctx, "刚刚说哪天？", "周五。"),
    ]:
        answer = await agent.generate_reply(context=context, user_message=question, short_term_messages=[],
            long_term_memory=LongTermMemoryBundle([], [], conversation_rules=rules), on_search_start=notices.append)
        assert answer.content == expected
    assert searches == ["CP33"] and notices == [notice]
    assert len(requests) == 3
