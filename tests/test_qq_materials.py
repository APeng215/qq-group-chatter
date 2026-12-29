from dataclasses import replace
from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message, MessageSegment
from PIL import Image
import pytest

from qq_group_chatter.agent import qq_materials as qm
from qq_group_chatter.agent.chat_agent import ChatAgent
from qq_group_chatter.agent.deepseek_llm import DeepSeekChatLLM
from qq_group_chatter.agent.harness import Harness
from qq_group_chatter.agent.image_browser import ImageBrowser
from qq_group_chatter.agent.tools import ToolRegistry
from qq_group_chatter.models import ChatMessage, LongTermMemoryBundle, build_group_conversation_context
from qq_group_chatter.orchestrator import ChatOrchestrator
from qq_group_chatter.plugins.chat import _handle_message_event, _segments_text
from qq_group_chatter.services import group_tools
from qq_group_chatter.services.image_understanding import ImageUnderstandingService
from qq_group_chatter.services.short_term_memory import ShortTermMemoryService


def ctx():
    return build_group_conversation_context(group_id=789, user_id=456, bot_user_id=123,
        nickname="甲", message_id="20", timestamp=2, reply_to_message_id="1")


def registry(bot):
    tools = ToolRegistry()
    for tool in group_tools.GroupTools(lambda _: bot).tools():
        tools.register(tool)
    return tools


def test_rich_segments():
    data = {"meta": {"news": {"title": "夏日", "desc": "照片", "tag": "新闻",
             "jumpUrl": "https://example.org/read?id=3&token=SECRET#SECRET", "extra": "SECRET"}}}
    text = _segments_text([MessageSegment.face(14), MessageSegment.face(9999),
        MessageSegment.json(json.dumps(data)), MessageSegment.xml('<msg url="http://127.0.0.1"><item><title>春天</title></item></msg>')])
    assert all(word in text for word in ("微笑", "编号9999", "夏日", "照片", "新闻", "read?id=3", "春天"))
    assert "SECRET" not in text and "127.0" not in text
    assert "未能解析" in _segments_text([MessageSegment.xml('<!DOCTYPE a><msg/>')])
    assert "未能解析" in _segments_text([MessageSegment.json("bad")])


@pytest.mark.parametrize("name,xml", [
    ("word/document.xml", "<doc><p><t>你好</t></p></doc>"),
    ("ppt/slides/slide1.xml", "<slide><t>你好</t></slide>"),
    ("xl/worksheets/sheet1.xml", '<sheet><row><c t="inlineStr"><is><t>你好</t></is></c></row></sheet>'),
])
def test_document(name, xml):
    buf = BytesIO()
    with ZipFile(buf, "w") as z:
        z.writestr(name, xml)
    assert "你好" in qm.document(buf.getvalue())


def test_pdf_text():
    from pypdf import PdfWriter
    from pypdf.generic import NameObject, DecodedStreamObject, DictionaryObject
    out = BytesIO()
    writer = PdfWriter()
    pdf_page = writer.add_blank_page(100, 100)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    pdf_page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf (picnic) Tj ET")
    pdf_page[NameObject("/Contents")] = writer._add_object(stream)
    writer.write(out)
    assert "picnic" in qm.document(out.getvalue())
    assert not qm.document(b"%PDF-corrupt")


async def test_files_and_scoping(monkeypatch):
    bot = SimpleNamespace(call_api=AsyncMock(side_effect=[
        {"folders": [{"folder_id": "D", "folder_name": "folder"}], "files": [{"group_id": 12}]},
        {"files": [{"file_name": "a.txt", "file_id": "F", "busid": 23}, {"file_name": "a.jpg", "file_id": "pic"}]},
        {"url": "private-url"}]))
    owner = qm.GroupMaterials(ctx(), [], None, lambda _: bot)
    reader = owner.execute
    monkeypatch.setattr(qm, "download", lambda url: ("a" * 4000 + "尾").encode())
    folder, = (await reader("files"))["items"]
    file, image = (await reader("open", folder["ref"]))["items"]
    assert (await reader("open", image["ref"]))["error"] == "images_disabled"
    assert (await reader("open", file["ref"]))["next_offset"] == 4000
    assert (await reader("open", file["ref"], 4000))["text"] == "尾"
    bot.call_api.assert_called_with("get_group_file_url", group_id=789, file_id="F", busid=23)
    assert bot.call_api.await_count == 3
    assert (await reader("open", "F"))["error"] == "unknown_ref"
    assert (await qm.GroupMaterials(ctx(), [], None).execute("open", file["ref"]))["error"] == "unknown_ref"
    private = replace(ctx(), conversation_type="private")
    assert (await qm.GroupMaterials(private, [], None).execute("albums"))["error"] == "group_only"


async def test_forward_and_album_preview(monkeypatch, tmp_path):
    m = ChatMessage(ctx().conversation_id, "user", "[合并转发]", "456", "甲", "1", 1,
                    qq_resources=[dict(bot="123", type="forward", key="raw")])
    history = [m, replace(m, conversation_id="qq_group:123"), replace(m, qq_resources=[dict(bot="321")])]
    bot = SimpleNamespace(call_api=AsyncMock(side_effect=[
        {"messages": [{"message": [dict(type="forward", data=dict(id="nested"))]}]},
        {"messages": [{"message": [dict(type="image", data=dict(url="private-url"))]}]},
        [{"album_id": "A", "name": "春游"}],
        {"media_list": [{"type": "video", "cover_url": "private-url"}], "next_attach_info": "cursor"},
        {"media_list": [{"type": "photo", "url": "private-url"}]}]))
    buf = BytesIO()
    Image.new("RGB", (30, 30), "red").save(buf, "PNG")
    monkeypatch.setattr(qm, "download", lambda url: buf.getvalue())
    browser = ImageBrowser(ImageUnderstandingService(path=tmp_path), ctx(), [])
    tools = browser.bind(registry(bot))
    reader = qm.GroupMaterials(ctx(), history, browser.web, lambda _: bot).execute
    entry, = (await reader("recent"))["items"]
    assert entry["quoted"]
    node, = (await reader("open", entry["ref"]))["items"]
    nested, = (await reader("open", node["content"][0]["ref"]))["items"]
    assert "nodes" not in m.qq_resources[0]
    album, = (await reader("albums"))["items"]
    page = await reader("open", album["ref"])
    photo, = (await reader("open", page["next_page"]["ref"]))["items"]
    bot.call_api.assert_called_with("get_group_album_media_list", group_id=789, album_id="A", attach_info="cursor")
    assert "private-url" not in str([page, nested, photo])
    for item in (nested["content"][0], page["items"][0], photo):
        result = await reader("open", item["ref"])
        assert browser.take().images and "id" in result
        reply = await tools.call("send_images", {"ids": [result["id"]]})
        if item is nested["content"][0]:
            assert reply.pictures[0]() == buf.getvalue()
        else:
            assert reply["already_selected"]
    await browser.close()


async def test_group_followup(monkeypatch, tmp_path):
    bot = SimpleNamespace(send=AsyncMock(return_value={"message_id": 3}), call_api=AsyncMock(
        return_value={"messages": [{"message": [dict(type="text", data=dict(text="周日野餐"))]}]}))
    monkeypatch.setattr(group_tools, "_get_bot", lambda _: bot)
    requests = []

    async def create(**kw):
        requests.append(kw["messages"])
        if len(requests) == 1:
            args = {"action": "recent"}
        elif len(requests) == 2:
            result = json.loads(requests[-1][-1]["content"])
            args = {"action": "open", "ref": result["items"][0]["ref"]}
        else:
            return SimpleNamespace(choices=[SimpleNamespace(message={"content": "周日。"}, finish_reason="stop")], usage=None)
        msg = {"content": "", "tool_calls": [{"id": f"call_{len(requests)}", "type": "function",
            "function": {"name": "mcp__qq__qq_materials", "arguments": json.dumps(args)}}]}
        return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="tool_calls")], usage=None)

    path = tmp_path / "memory"
    history = ShortTermMemoryService(path=path)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    agent = ChatAgent(DeepSeekChatLLM(api_key="test", client=client), tools=registry(bot),
                      harness=Harness(history, tmp_path / "session"))
    orch = ChatOrchestrator(short_term_memory=history, chat_agent=agent, long_term_memory=SimpleNamespace(
        search=AsyncMock(return_value=LongTermMemoryBundle([], [])), enqueue_ingestion=AsyncMock()))
    for n, message in enumerate((Message([MessageSegment.forward("fid")]), Message("神奈，刚才转发里说哪天去？")), 1):
        event = GroupMessageEvent(time=n, self_id=123, post_type="message", sub_type="normal",
            user_id=456, message_type="group", message_id=n, group_id=789, message=message,
            original_message=message, raw_message="", font=0, sender={"user_id": 456, "nickname": "甲"})
        await _handle_message_event(bot, event, orch)
        if n == 1:
            assert not requests and not bot.send.called
    assert len(requests) == 3 and "周日野餐" in str(requests[-1])
    bot.call_api.assert_called_once_with("get_forward_msg", id="fid")
    assert bot.send.await_count == 1
    stored = await ShortTermMemoryService(path=path).get_message("qq_group:789", "1")
    assert stored.qq_resources == [{"type": "forward", "key": "fid", "bot": "123"}]


async def test_quote_without_original_history():
    from qq_group_chatter.plugins.chat import _enrich_context
    event = SimpleNamespace(original_message=Message("神奈，帮我看这份"),
        reply=SimpleNamespace(message_id="1", sender=SimpleNamespace(nickname="乙"),
                              message=Message([MessageSegment("file", {"file_id": "raw", "name": "资料.txt"})])))
    context = _enrich_context(ctx(), event)
    owner = qm.GroupMaterials(context, [], None)
    item, = (await owner.execute("recent"))["items"]
    assert item["quoted"] and item["sender"] == "乙" and item["name"] == "资料.txt"
    assert "raw" not in str(item) and not context.qq_resources


async def test_paged_forward_and_failure_without_sensitive_error():
    nodes = [dict(message=[dict(type="face", data=dict(id=14))], sender=dict(nickname="甲"), time=60)] * 21
    bot = SimpleNamespace(call_api=AsyncMock(side_effect=[dict(messages=nodes), ValueError("private-url")]))
    owner = qm.GroupMaterials(ctx(), [], None, lambda _: bot)
    ref = owner.ref(dict(type="forward", key="original"))["ref"]
    first = await owner.execute("open", ref)
    assert first["next_offset"] == 20 and first["total"] == 21
    last = await owner.execute("open", ref, first["next_offset"])
    assert "微笑" in str(last) and len(last["items"]) == 1 and last["next_offset"] is None
    assert bot.call_api.await_count == 1
    failed = await owner.execute("albums")
    assert failed["error"] == "resource_unavailable" and "private-url" not in str(failed)


def test_card_does_not_wake_group_or_become_resource():
    from qq_group_chatter.plugins.chat import should_reply_to_message
    from qq_group_chatter.services.qq_segments import resources
    msg = Message([MessageSegment.json('{"title":"神奈","file_id":"fake"}')])
    event = SimpleNamespace(message=msg, original_message=msg, message_type="group", self_id=123, group_id=789)
    assert not should_reply_to_message(event)
    assert not resources(msg)


def test_stream_file_larger_than_original_limit(monkeypatch):
    def stream(*args, sink, **kw):
        for _ in range(17):
            sink.write(b"a" * 1024**2)
        sink.write("尾页".encode())
    monkeypatch.setattr(qm, "read_public", stream)
    with qm.download("https://example.org/text") as f:
        item = dict(stream=f, name="text", length=f.tell()//4)
        result = qm.GroupMaterials.stream_page(item, 17*1024**2)
        assert result == {"text":"尾页","name":"text","next_offset":None}
