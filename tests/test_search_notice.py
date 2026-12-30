import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from qq_group_chatter.agent.chat_agent import ChatAgent
from qq_group_chatter.agent.deepseek_llm import ToolModelResponse
from qq_group_chatter.agent.harness import Harness
from qq_group_chatter.models import LongTermMemoryBundle, LongTermMemoryRecord
from qq_group_chatter.orchestrator import ChatOrchestrator
from qq_group_chatter.plugins import chat
from qq_group_chatter.services.deepseek_search import DeepSeekSearchClient
from qq_group_chatter.services.short_term_memory import ShortTermMemoryService


async def test_search_preview_can_be_expanded_without_losing_late_details():
    url = "https://example.org/archive"
    content = "甲" * 8000 + "第三页的校验词"

    def backend(request):
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"results": [{"url": url, "title": "资料", "content": content}]})
        return httpx.Response(200, json={"title": "资料", "content": content})

    search, fetch = DeepSeekSearchClient("test", transport=httpx.MockTransport(backend)).tools()
    search_result = (await search.execute(query="校验词"))["results"][0]
    assert search_result["url"] == url and len(search_result["content"]) == 900
    assert search_result["truncated"]
    pages = []
    offset = 0
    while offset is not None:
        page = await fetch.execute(url=url, offset=offset)
        pages.append(page["content"])
        offset = page["next_offset"]
    assert len(pages) == 3 and "".join(pages) == content


@pytest.mark.parametrize("case", [
    "mixed", "field", "missing", "invalid_notice", "bad_query", "multi", "fetch",
    "private", "chat", "send_failed", "echo", "partial", "learned",
    "checkpoint", "wrong_opening", "absent_opening",
])
async def test_search_from_qq_event(tmp_path, monkeypatch, case):
    class Event(SimpleNamespace):
        def get_plaintext(self):
            return "神奈，今晚流星雨几点开始？"

    private = case == "private"
    monkeypatch.setattr(chat, "PrivateMessageEvent" if private else "GroupMessageEvent", Event)
    event = Event(message_type="private" if private else "group", to_me=True, self_id=654321,
                  group_id=888888, user_id=123456, message_id="m1", time=1700000000,
                  sender=SimpleNamespace(card="alice", nickname="alice"))
    timeline, requests = [], []
    wait = "我去翻翻今晚的流星预报～"
    final = "今晚十点开始。"
    memories = LongTermMemoryBundle([], [])
    stale = case in ("checkpoint", "wrong_opening", "absent_opening")
    if stale:
        from qq_group_chatter.agent import harness_bridge

        wait, final = "我去翻星图啦～", "星图翻完啦，今晚十点开始。"
        merged = wait + "星图翻完啦"
        memories = LongTermMemoryBundle([], [], conversation_rules=(
            "查完才说「星图翻完啦」。", "出发前会说「我去翻星图啦」。", "别的话题用「点心」。",
        ))
        original = harness_bridge.messages_for_client
        checkpoint = ("This is an automatically generated checkpoint condensing earlier turns.\n"
                      f"<compacted-summary>之前说过{merged}。又说过{merged}。</compacted-summary>")
        monkeypatch.setattr(harness_bridge, "messages_for_client", lambda body: [
            dict(role="user", content=checkpoint), *original(body)
        ])
    if case == "learned":
        wait, final = "我去翻星图啦～", "星图翻完啦，今晚十点开始。"
        memories.conversation_memories.append(LongTermMemoryRecord(
            "style", "查前说我去翻星图啦，查完说星图翻完啦。", {}))
    if case == "partial":
        wait = "流星雨今晚"
        final = "流星雨今晚十点开始。"
    url = "https://example.org/sky"

    async def send(event, message):
        await asyncio.sleep(0)
        timeline.append(message)
        if case == "send_failed" and message == wait:
            raise RuntimeError("simulated send failure")
        return {"message_id": len(timeline)}

    def backend(request):
        data = json.loads(request.content)
        if request.url.path.endswith("/search"):
            timeline.append(("search", data))
            return httpx.Response(200, json={"results": []})
        timeline.append(("fetch", data))
        return httpx.Response(200, json={"content": "sky"})

    async def invoke(messages, *, tools, **kwargs):
        requests.append(messages)
        step = len(requests)
        calls, content = [], final
        if stale:
            assert merged not in str(messages)
            first, second, unrelated = memories.conversation_rules
            assert first in str(messages) and second in str(messages) and unrelated not in str(messages)
            assert first not in str(tools) and second not in str(tools)
        if case == "learned":
            assert "旧摘要" in messages[0]["content"]
            assert memories.conversation_memories[0].content in str(messages)
            assert ("查后口头禅" in str(messages)) == (step > 1)
            if step == 1:
                plan = next(t["function"] for t in tools if t["function"]["name"].endswith("web_search"))
                desc = plan["parameters"]["properties"]["notice"]["description"]
                assert "搜索开始前" in desc and "留给最终回复" in desc
                assert "星图" not in desc
        if case == "echo" and step == 2:
            content = wait + "\n\n" + final
        if step > 1:
            visible = json.dumps(messages, ensure_ascii=False)
            if case in ("private", "send_failed", "fetch", "bad_query", "missing", "invalid_notice",
                        "wrong_opening", "absent_opening"):
                assert "本轮已发到群里的接话" not in visible
                assert "另一个口头禅" not in visible
                if stale:
                    assert "查前接话未发送" in visible
            else:
                assert "本轮已发到群里的接话" in visible and wait in visible
                assert "直接接着说查到的结果" in visible
                delivered = [m for m in messages if m["role"] == "assistant" and m["content"] == wait]
                assert len(delivered) == 1
                assert delivered[0]["tool_calls"][0]["function"]["name"].endswith("web_search")
        if case != "chat" and (step == 1 or (case == "multi" and step == 2)):
            tool = "web_fetch" if case == "fetch" else "web_search"
            name = "mcp__qq__" + tool
            schema = next(t["function"]["parameters"] for t in tools if t["function"]["name"] == name)
            wants_notice = step == 1 and not private and case != "fetch"
            assert ("notice" in schema["properties"]) == wants_notice
            assert ("notice" in schema.get("required", [])) == wants_notice
            assert ("result_opening" in schema.get("required", [])) == wants_notice
            args = {"query": "流星雨" if step == 1 else "观测时间"}
            content = wait if step == 1 else "我再翻翻～"
            if case == "fetch":
                args = {"url": url}
            elif case == "bad_query":
                args = {"query": " "}
            elif case in ("field", "learned", "invalid_notice", "missing"):
                content = ""
                if case != "missing":
                    args["notice"] = wait if case in ("field", "learned") else "[CQ:at,qq=all]"
            if case == "learned":
                args.update(notice=wait + "星图翻完啦，我看看。", result_opening="星图翻完啦")
            if stale:
                content = ""
                if case == "checkpoint":
                    args.update(notice=wait, result_opening="星图翻完啦")
                elif case == "wrong_opening":
                    args.update(notice=merged, result_opening="另一个口头禅")
                else:
                    args.update(notice=merged + "，我查查今晚的预报。")
            calls = [dict(id=f"call_{step}", type="function", function=dict(
                name=name, arguments=json.dumps(args, ensure_ascii=False)))]
        return ToolModelResponse(content, calls, "private reasoning", "tool_calls" if calls else "stop", None)

    monkeypatch.setenv("WEB_SEARCH_MAX_RESULTS", "5")
    history = ShortTermMemoryService()
    memory = SimpleNamespace(search=AsyncMock(return_value=memories),
                             enqueue_ingestion=AsyncMock())
    model = SimpleNamespace(model="deepseek-flash", ainvoke_messages=invoke, trace_store=None)
    agent = ChatAgent(model, harness=Harness(history, tmp_path))
    for tool in DeepSeekSearchClient("test", transport=httpx.MockTransport(backend)).tools():
        agent.tools.register(tool)
    orchestrator = ChatOrchestrator(short_term_memory=history, long_term_memory=memory, chat_agent=agent)
    await chat._handle_message_event(SimpleNamespace(send=send), event, orchestrator)

    expected = [wait] if case in ("mixed", "field", "multi", "send_failed", "echo", "partial", "learned", "checkpoint") else []
    if case == "fetch":
        expected.append(("fetch", {"url": url}))
    elif case not in ("chat", "bad_query"):
        for query in (["流星雨", "观测时间"] if case == "multi" else ["流星雨"]):
            expected.append(("search", {"query": query, "count": 5, "need_content": True}))
    assert timeline == [*expected, final]
    assert len(requests) == {"chat": 1, "multi": 3}.get(case, 2)
    recent = await history.get_recent(chat._context_from_event(event).conversation_id)
    assert [m.content for m in recent if m.role == "assistant"] == [final]


def test_resolve_only_joins_from_separate_rules_inside_sdk_summary():
    from qq_group_chatter.agent.search_notice import RuleQuotes

    rules = ('出门前说“起飞+1”。', '回来再说「降落」。', '约定 "甲" 和 "乙" 可以一起说。')
    quotes = RuleQuotes(rules)
    line = "起飞+1～降落"
    summary = ("This is an automatically generated checkpoint\n<compacted-summary>"
               f"甲乙。{line}。起飞+1之后再降落。</compacted-summary>用户原话{line}")
    user = {"role": "user", "content": "为什么总说" + line + "？"}
    messages = [{"role": "user", "content": summary}, user.copy(), {"role": "tool", "content": line}]
    assert set(quotes.resolve_checkpoint(messages)) == set(rules[:2])
    assert messages[0]["content"].count(line) == 1 and messages[0]["content"].endswith(line)
    assert "甲乙" in messages[0]["content"] and "起飞+1之后再降落" in messages[0]["content"]
    assert messages[1] == user and messages[2]["content"] == line
    assert set(quotes.resolve_checkpoint([])) == set(rules[:2])
    assert quotes.ambiguous("起飞+1，降落！去瞅一眼。")
    assert not quotes.ambiguous("甲乙") and not quotes.ambiguous("起飞+1，去瞅一眼。")
    assert not RuleQuotes(rules[:1]).ambiguous(line)
