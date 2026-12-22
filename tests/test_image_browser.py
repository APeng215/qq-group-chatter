import base64
import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from qq_group_chatter.agent.chat_agent import ChatAgent
from qq_group_chatter.agent.deepseek_llm import DeepSeekChatLLM
from qq_group_chatter.agent.harness import Harness
from qq_group_chatter.agent.image_browser import ImageBrowser
from qq_group_chatter.agent.tools import ToolRegistry
from qq_group_chatter.llm_tracing import LLMTraceStore
from qq_group_chatter.models import (ChatMessage, ImageAttachment, LongTermMemoryBundle,
                                     build_group_conversation_context)
from qq_group_chatter.services.image_understanding import ImageUnderstandingService
from qq_group_chatter.services.short_term_memory import ShortTermMemoryService


def paper(service, mid="paper", group=1):
    service.path.mkdir(exist_ok=True)
    attachments = []
    for i in range(1, 5):
        data = b"\x89PNG\r\n\x1a\n" + f"page-{i}".encode()
        rid = hashlib.sha256(data).hexdigest()
        (service.path / rid).write_bytes(data)
        attachments.append(ImageAttachment(i, resource_id=rid, status="ready", media_type="image/png"))
    return ChatMessage(f"qq_group:{group}", "user", "[图片] " * 4 + "做完整份试卷",
                       "123", "tester", mid, 1700000000, attachments)


def context():
    return build_group_conversation_context(group_id=1, user_id=123, message_id="paper",
        nickname="tester", timestamp=1700000000)


def pages(*indices, mid="current"):
    return [{"message_id": mid, "position": i} for i in indices]


async def test_four_pages_with_notes_and_reread(tmp_path):
    service = ImageUnderstandingService(path=tmp_path / "cache", max_images=2)
    msg = paper(service)
    history = ShortTermMemoryService()
    await history.add_message(msg)
    requests = []
    plan = [
        ("view_images", {"items": pages(3, 4), "notes": "前两页完成1至13题"}),
        ("view_images", {"items": pages(1, 2, 3, 4)}),
        ("view_images", {"items": pages(3, 4), "notes": "前两页完成1至13题"}),
        ("list_images", {}),
    ]

    async def create(**kwargs):
        step = len(requests)
        requests.append(kwargs["messages"])
        if step < len(plan):
            name, args = plan[step]
            name = "mcp__qq__" + name
            assert name in {t["function"]["name"] for t in kwargs["tools"]}
            message = {"content": "", "tool_calls": [{"id": f"call_{step}", "type": "function",
                       "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}
        else:
            message = {"content": "四页都核对好了。"}
        return SimpleNamespace(choices=[SimpleNamespace(message=message,
            finish_reason="tool_calls" if step < len(plan) else "stop")], usage=None)

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    store = LLMTraceStore(tmp_path / "trace.jsonl")
    llm = DeepSeekChatLLM(api_key="test", client=client, trace_store=store)
    agent = ChatAgent(llm, harness=Harness(history, tmp_path / "session"),
                      image_service=service)
    original = service.snapshot([msg], context())
    result = await agent.generate_reply(context=context(), user_message=msg.content, short_term_messages=[msg],
                        long_term_memory=LongTermMemoryBundle([], []), image_snapshot=original)
    assert result.content == "四页都核对好了。"
    assert len(requests) == 5
    for request, expected in zip(requests, [[1, 2], [3, 4], [1, 2, 3, 4], [3, 4], []]):
        body = next(m for m in reversed(request) if m["role"] == "user")["content"]
        if not expected:
            assert isinstance(body, str) and "本次实际附图" not in body
        else:
            images = [base64.b64decode(p["image_url"]["url"].split(",")[1])
                      for p in body if p["type"] == "image_url"]
            assert [data[8:] for data in images] == [f"page-{i}".encode() for i in expected]
            assert "本次实际附图" in body[0]["text"]
    assert requests[1][-2]["role"] == "tool"
    assert requests[1][-1]["role"] == "user"
    assert "前两页完成1至13题" in requests[2][-1]["content"][0]["text"]
    assert len(original.images) == 2 and original.images[0].data.endswith(b"page-1")
    assert "view_images" not in agent.tools.tools
    for file in tmp_path.rglob("*"):
        if file.is_file():
            assert b"data:image/" not in file.read_bytes()


async def test_quoted_history_limits_missing_and_conversation_scope(tmp_path):
    service = ImageUnderstandingService(path=tmp_path, max_images=2)
    msg = paper(service)
    ctx = replace(context(), message_id="followup", reply_to_message_id="paper")
    browser = ImageBrowser(service, ctx, [paper(service, "foreign", 2), msg])
    assert browser.state(ctx)["quoted"]["positions"] == [1, 2, 3, 4]
    assert [m["message_id"] for m in (await browser.list_images())["messages"]] == ["paper"]
    registry = browser.bind(ToolRegistry())
    async def read(*items):
        result = await registry.call("view_images", {"items": list(items)})
        return [i["status"] for i in result["items"]]
    assert await read(*pages(1, mid="foreign")) == ["not_found"]
    assert await read(*pages(3, 3, 4, 1, mid="quoted")) == [
        "sent", "sent_duplicate", "sent", "sent"]
    assert [i.data[8:] for i in browser.take().outbound_images] == [b"page-3", b"page-4", b"page-1"]
    assert browser.take() is None
    (tmp_path / msg.attachments[0].resource_id).unlink()
    assert await read(*pages(1, 2, mid="paper")) == ["unavailable", "sent"]
    assert browser.state(ctx)["本次实际附图"] == [{"图": 1, "message_id": "paper", "position": 2}]
    assert "resource_id" not in str(await browser.list_images())


@pytest.mark.parametrize("enabled", [True, False])
async def test_followup_after_restart_previews_then_reads_requested_page(tmp_path, enabled):
    service = ImageUnderstandingService(path=tmp_path / "images", enabled=enabled)
    path = tmp_path / "history.jsonl"
    history = ShortTermMemoryService(path=path)
    await history.add_message(paper(service))
    history = ShortTermMemoryService(path=path)
    ctx = replace(context(), message_id="followup", timestamp=1700001000)
    msg = ChatMessage(ctx.conversation_id, "user", "再核对一下第三页", "123", "tester",
                      ctx.message_id, ctx.timestamp)
    await history.add_message(msg)
    snapshots = []
    from qq_group_chatter.agent.deepseek_llm import ToolModelResponse

    async def invoke(messages, tools, image_snapshot, **kwargs):
        snapshots.append(image_snapshot)
        names = {tool["function"]["name"] for tool in tools}
        assert ("mcp__qq__view_images" in names) == enabled
        if enabled and len(snapshots) <= 2:
            name = "list_images" if len(snapshots) == 1 else "view_images"
            if len(snapshots) == 2:
                assert "paper" in messages[-1]["content"]
            args = {} if name == "list_images" else {"items": pages(3, mid="paper")}
            call = dict(id=f"call_{len(snapshots)}", type="function",
                        function=dict(name="mcp__qq__" + name, arguments=json.dumps(args)))
            return ToolModelResponse("", [call], None, "tool_calls", None)
        return ToolModelResponse("完成", [], None, "stop", None)

    model = SimpleNamespace(model="deepseek-flash", ainvoke_messages=invoke, trace_store=None)
    agent = ChatAgent(model, harness=Harness(history, tmp_path / "session"), image_service=service)
    answer = await agent.generate_reply(context=ctx, user_message=msg.content, short_term_messages=[msg],
                                        long_term_memory=LongTermMemoryBundle([], []))
    assert answer.content == "完成"
    if enabled:
        assert [v.data[8:] for v in snapshots[0].images] == [b"page-1", b"page-2"]
        assert snapshots[1] is None
        assert [v.data[8:] for v in snapshots[2].images] == [b"page-3"]
    else:
        assert snapshots == [None]


def test_preview_prefers_current_then_quote_then_newest_history(tmp_path):
    service = ImageUnderstandingService(path=tmp_path)
    msg = paper(service)
    messages = [replace(msg, message_id=mid, attachments=[msg.attachments[i]])
                for i, mid in enumerate(("old", "quote", "recent", "paper"))]
    for ctx, expected in [
        (replace(context(), reply_to_message_id="quote"), ["paper", "quote"]),
        (context(), ["paper", "recent"]),
        (replace(context(), message_id="text"), ["paper", "recent"]),
    ]:
        browser = ImageBrowser(service, ctx, messages)
        browser.prime()
        state = browser.state(ctx)
        assert [a["message_id"] for a in state["本次实际附图"]] == expected
        assert len(browser.take().outbound_images) == 2
        assert "本次实际附图" not in browser.state(ctx)


async def test_preview_and_reread_bind_original_times_to_actual_pixels(tmp_path):
    service = ImageUnderstandingService(path=tmp_path)
    msg = paper(service)
    early = replace(msg, message_id="older", nickname="甲", timestamp=1700000000,
                    attachments=msg.attachments[:1])
    later = replace(msg, message_id="later", nickname="乙", timestamp=1700000360,
                    attachments=msg.attachments[1:2])
    ctx = replace(context(), message_id="text", timestamp=1700000600)
    browser = ImageBrowser(service, ctx, [later, early])
    browser.prime()
    requests = []

    async def create(**kwargs):
        requests.append(kwargs["messages"][-1]["content"])
        return SimpleNamespace(choices=[SimpleNamespace(message={"content": "ok"},
                                                       finish_reason="stop")], usage=None)

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    llm = DeepSeekChatLLM(api_key="test", client=client)
    for order in ((2, 1), (1, 2)):
        if order == (1, 2):
            await browser.view_images(pages(1, mid="older") + pages(2, mid="later"))
        await llm.ainvoke_messages([dict(role="user", content="哪个先发？")], tools=[],
                                   image_snapshot=browser.take())
        blocks = requests[-1]
        for i, page in enumerate(order):
            label, picture = blocks[1+2*i:3+2*i]
            assert base64.b64decode(picture["image_url"]["url"].split(",")[1]).endswith(
                f"page-{page}".encode())
            text = label["text"]
            assert "历史消息" in text
            if page == 1:
                assert "甲" in text and "2023-11-15T06:13:20+08:00" in text and "乙" not in text
            else:
                assert "乙" in text and "2023-11-15T06:19:20+08:00" in text and "甲" not in text
    assert browser.take() is None


def test_shared_pixels_keep_both_quote_and_current_send_events(tmp_path):
    service = ImageUnderstandingService(path=tmp_path)
    msg = paper(service)
    current = replace(msg, attachments=msg.attachments[:1])
    quote = replace(current, message_id="old", timestamp=1699999999, nickname="另一人")
    ctx = replace(context(), reply_to_message_id="old")
    browser = ImageBrowser(service, ctx, [quote, current])
    browser.prime()
    snap = browser.take()
    assert len(snap.outbound_images) == 1
    label = snap.image_labels[1]
    assert label.index("直接引用") < label.index("当前消息")
    assert "06:13:19" in label and "06:13:20" in label
