import base64
import json
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message
from PIL import Image

from qq_group_chatter.agent import web_pictures as web
from qq_group_chatter.agent.chat_agent import ChatAgent
from qq_group_chatter.agent.deepseek_llm import DeepSeekChatLLM
from qq_group_chatter.agent.harness import Harness
from qq_group_chatter.agent.image_browser import ImageBrowser
from qq_group_chatter.agent.tools import AgentTool, ToolRegistry
from qq_group_chatter.models import (LongTermMemoryBundle, PendingAssistantReply,
                                     build_group_conversation_context)
from qq_group_chatter.orchestrator import ChatOrchestrator
from qq_group_chatter.plugins.chat import _handle_message_event, _send_reply_and_record
from qq_group_chatter.services.image_understanding import ImageUnderstandingService
from qq_group_chatter.services.short_term_memory import ShortTermMemoryService


def picture(color):
    buf = BytesIO()
    Image.new("RGB", (100, 80), color).save(buf, "PNG")
    return buf.getvalue()


RED, BLUE = picture("red"), picture("blue")


def context():
    return build_group_conversation_context(group_id=789, user_id=456, message_id="1",
                                            nickname="tester", timestamp=1)


def registry():
    tools = ToolRegistry()
    search = AsyncMock(return_value={"results": [{"url": "https://example.org/post"}]})
    tools.register(AgentTool("web_search", "search", {"type": "object"}, search))
    return tools


def fetch(url):
    if url.startswith("https://www.bing.com/"):
        data = b"""<a class="iusc" m='{"murl":"https://example.org/red"}'></a>
                   <a class="iusc" m='{"murl":"https://example.org/blue"}'></a>"""
        return url, {"content-type": "text/html"}, data
    if url.endswith("/post"):
        return url, {}, b'<img src="/blue"><img src="/invalid">'
    return url, {"content-type": "image/png"}, {"/red": RED, "/blue": BLUE}.get(
        urlsplit(url).path, b"invalid")


def test_feature_switches(tmp_path):
    for enabled, tools in [(False, registry()), (True, ToolRegistry())]:
        owner = ImageBrowser(ImageUnderstandingService(enabled=enabled, path=tmp_path), context(), [])
        assert not {"image_search", "browse_web", "send_images"} & owner.bind(tools).tools.keys()


async def test_fallback_scope_duplicates_and_errors(monkeypatch, tmp_path):
    def unavailable(url):
        if "bing.com" in url:
            raise TimeoutError
        return fetch(url)
    monkeypatch.setattr(web, "get_public", unavailable)
    owner = ImageBrowser(ImageUnderstandingService(path=tmp_path), context(), [])
    tools = owner.bind(registry())
    result = await tools.call("image_search", {"query": "蓝色"})
    key, = [entry["id"] for entry in result["images"]]
    assert tools.tools["web_search"].execute.await_count == 1
    assert owner.take().outbound_images[0].resource_id == key
    assert owner.take() is None
    assert "error" in await tools.call("send_images", {"ids": [key, "file:///etc/passwd"]})
    reply = await tools.call("send_images", {"ids": [key, key]})
    assert [load() for load in reply.pictures] == [BLUE]
    assert await tools.call("send_images", {"ids": [key]}) == {"already_selected": True}
    await owner.close()
    assert "error" in await tools.call("send_images", {"ids": [key]})
    assert "error" in await tools.call("browse_web", {"url": "http://127.0.0.1/"})
    assert "error" in await tools.call("browse_web", {"url": "file:///foo"})
    assert "error" in await tools.call("browse_web", {"url": "https://example.org", "scroll": 1})


async def test_real_chromium_dynamic_page_and_paging(monkeypatch, tmp_path):
    calls = []
    def site(url):
        calls.append(url)
        if url.endswith("/blue"):
            return fetch(url)
        html = b"""<button onclick="document.title='next'">next</button>
          <script>document.title='dynamic';fetch('/write',{method:'POST'});</script>
          <img src="/blue"><div style="height:1500px">article</div>"""
        return "https://example.org/final", {"content-type": "text/html"}, html
    monkeypatch.setattr(web, "get_public", site)
    owner = ImageBrowser(ImageUnderstandingService(path=tmp_path), context(), [])
    tools = owner.bind(registry())
    try:
        page = await tools.call("browse_web", {"url": "https://example.org/"})
        if page.get("error") == "page_unavailable" and not calls:
            import os
            if not os.getenv("REQUIRE_CHROMIUM"):
                pytest.skip("Install Playwright Chromium shell to run browser test")
        assert page["title"] == "dynamic" and "article" in page["text"]
        assert not any(url.endswith("/write") for url in calls)
        assert len(owner.take().outbound_images) == 2
        reply = await tools.call("send_images", {"ids": [page["screenshot"]["id"], page["images"][0]["id"]]})
        assert reply.pictures[0]().startswith(b"\xff\xd8") and reply.pictures[1]() == BLUE
        click = {"control": next(iter(page["controls"]))}
        assert (await tools.call("browse_web", click))["title"] == "next"
        assert "error" in await tools.call("browse_web", click)
        assert (await tools.call("browse_web", {"scroll": 1}))["controls"] == {}
    finally:
        await owner.close()


@pytest.mark.parametrize("text,wants_image", [
    ("神奈，网上找两张图，把蓝的发我", True),
    ("神奈，刚才说的那两张只看颜色，别发图", False),
    ("神奈，找找红色和蓝色的配图，蓝色那张给我看看", True),
])
async def test_group_entry_harness_select_and_send(monkeypatch, tmp_path, text, wants_image):
    monkeypatch.setattr(web, "get_public", fetch)
    requests = []
    async def create(**kwargs):
        step = len(requests)
        requests.append(kwargs["messages"])
        if step == 0:
            name, args = "image_search", {"query": "红色 蓝色"}
        elif step == 1 and wants_image:
            info = json.loads(requests[1][-2]["content"])
            name, args = "send_images", {"ids": [info["images"][1]["id"]]}
        else:
            answer = "你指的是蓝色那张吗？" if step == 3 else ("[图片]" if wants_image else "红色和蓝色。")
            return SimpleNamespace(choices=[SimpleNamespace(
                message={"content": answer}, finish_reason="stop")], usage=None)
        message = {"content": "", "tool_calls": [{"id": f"call_{step}", "type": "function",
                   "function": {"name": "mcp__qq__" + name, "arguments": json.dumps(args)}}]}
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")], usage=None)

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    history = ShortTermMemoryService()
    service = ImageUnderstandingService(path=tmp_path / "cache")
    agent = ChatAgent(DeepSeekChatLLM(api_key="test", client=client), tools=registry(),
                      harness=Harness(history, tmp_path / "session"), image_service=service)
    memory = SimpleNamespace(search=AsyncMock(return_value=LongTermMemoryBundle([], [])),
                             enqueue_ingestion=AsyncMock())
    orch = ChatOrchestrator(short_term_memory=history, long_term_memory=memory, chat_agent=agent,
                            image_service=service)
    event = GroupMessageEvent(time=1, self_id=123, post_type="message", sub_type="normal",
        user_id=456, message_type="group", message_id=1, group_id=789, message=Message(text),
        original_message=Message(text), raw_message=text, font=0, sender={"user_id": 456, "nickname": "tester"})
    bot = SimpleNamespace(send=AsyncMock(return_value={"message_id": 2}))
    await _handle_message_event(bot, event, orch)
    assert len(requests) == (3 if wants_image else 2)
    body = requests[1][-1]["content"]
    assert sum(p["type"] == "image_url" for p in body) == 2
    assert "网络图片" in str(body)
    assert bot.send.await_count == 1
    sent = bot.send.await_args.args[1]
    if wants_image:
        assert sent.type == "image" and sent.data.get("sub_type") != 1
        assert sent.data["file"] == "base64://" + base64.b64encode(BLUE).decode()
        assert "data:image" not in str(requests[2])
        # A follow-up resumes the same Harness session without keeping image bytes.
        follow = "神奈，刚才那个呢？"
        event.message_id = 3
        event.message = event.original_message = Message(follow)
        event.raw_message = follow
        await _handle_message_event(bot, event, orch)
        assert len(requests) == 4 and "data:image" not in str(requests[3])
        assert "image_search" in str(requests[3])
    else:
        assert sent == "红色和蓝色。"
    for f in tmp_path.rglob("*"):
        if f.is_file():
            assert b"data:image/" not in f.read_bytes()


async def test_partial_failure():
    orch = SimpleNamespace(record_assistant_reply=AsyncMock(), record_sent_message=AsyncMock())
    bot = SimpleNamespace(send=AsyncMock(side_effect=[RuntimeError(), {}, {}]))
    pics = web.StickerReply("", "", (web.WebPicture(RED), web.WebPicture(BLUE)))
    await _send_reply_and_record(bot, None, PendingAssistantReply(context(), "", 1, sticker=pics), orch)
    assert [call.kwargs["content"] for call in orch.record_sent_message.await_args_list] == [
        "[图片]", "有1张图片没发出去。"]


@pytest.mark.parametrize("url", ["http://localhost/", "http://169.254.169.254/",
                                  "https://example.org:8443/", "http://user@example.org/",
                                  "file:///tmp/example", "http://[::1]/"])
def test_transport_rejects_non_public_targets(url, monkeypatch):
    from qq_group_chatter.services.image_understanding import ImageReadError
    monkeypatch.setattr("socket.getaddrinfo", lambda *a, **kw: pytest.fail("must reject before DNS"))
    with pytest.raises(ImageReadError):
        web.get_public(url)
