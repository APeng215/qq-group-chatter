import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from qq_group_chatter.agent.chat_agent import ChatAgent
from qq_group_chatter.agent.deepseek_llm import ToolModelResponse
from qq_group_chatter.agent.tools import ToolRegistry
from qq_group_chatter.models import (ChatMessage, LongTermMemoryBundle, PendingAssistantReply,
                                      StickerReply, build_group_conversation_context)
from qq_group_chatter.plugins.chat import _image_attachments_from_event, _send_reply_and_record
from qq_group_chatter.services.image_understanding import ImageUnderstandingService
from qq_group_chatter.services.short_term_memory import ShortTermMemoryService
from qq_group_chatter.services.stickers import Stickers

PNG = b"\x89PNG\r\n\x1a\nexample"


def ctx():
    return build_group_conversation_context(group_id=1, bot_user_id=9, user_id=2,
        message_id=1, timestamp=1, nickname="test")


async def setup(tmp_path, tagged=True):
    event = SimpleNamespace(message=[{"type":"image","data":{"url":"https://example.com/p",
                                                             "sub_type": "1" if tagged else 0}}])
    images = ImageUnderstandingService(path=tmp_path / "cache", downloader=AsyncMock(return_value=PNG))
    attachments = await images.prepare(_image_attachments_from_event(event))
    hist = ShortTermMemoryService()
    msg = ChatMessage("qq_group:1","user","又歪了 [图片]","2","test","1",1,attachments)
    await hist.add_message(msg)
    llm = SimpleNamespace(ainvoke=AsyncMock(return_value='{"safe":true,"meaning":"小猫假哭，抽卡自嘲"}'))
    library = Stickers(tmp_path / "test.db", images, hist, llm, SimpleNamespace(embed=Mock(return_value=[1,0])))
    return library, msg


async def test_only_tagged_auto_and_group_isolation(tmp_path):
    lib, msg = await setup(tmp_path)
    await lib.start()
    try:
        lib.observe(ctx(), msg)
        await asyncio.wait_for(lib.queue.join(), 2)
        lib.observe(ctx(), msg)
        await asyncio.wait_for(lib.queue.join(), 2)
        lib.llm.ainvoke.assert_awaited_once()
        with lib.db() as db:
            assert db.execute("SELECT seen FROM stickers").fetchall() == [(2,)]
        for c in [ctx(),replace(ctx(), group_id="2"),replace(ctx(), bot_user_id="8")]:
            assert await lib.react(context=c, intent="假哭", fallback="呜") == {"available":False}
        lib.observe(replace(ctx(),conversation_type="private"), msg)
        assert lib.queue.empty()
    finally:
        await lib.stop()


async def test_manual_quote_and_reject_photo(tmp_path):
    lib, msg = await setup(tmp_path, False)
    lib.observe(ctx(), msg)
    assert lib.queue.empty()
    c = replace(ctx(), message_id="2", reply_to_message_id="1")
    lib.llm.ainvoke.return_value = '{"safe":false}'
    assert "error" in await lib.collect(context=c)
    with lib.db() as db:
        assert not db.execute("SELECT 1 FROM stickers").fetchall()
    lib.llm.ainvoke.return_value = '{"safe":true,"meaning":"委屈"}'
    assert (await lib.collect(context=c,hint="假哭"))["saved"]
    assert "error" in await lib.collect(context=replace(c, reply_to_message_id=None))


async def test_reaction_end_to_end_and_repeat(tmp_path, chat_harness):
    lib, msg = await setup(tmp_path)
    await lib.collect(context=ctx())
    await lib.history.clear(ctx().conversation_id)
    await lib.history.add_message(replace(msg, content="哈哈又歪了", attachments=[]))
    lib.llm.ainvoke.return_value = '{"ids":[]}'
    assert await lib.react(context=ctx(), intent="假哭", fallback="呜") == {"available":False}
    lib.llm.ainvoke.return_value = '{"ids":[1]}'
    registry = ToolRegistry()
    for tool in lib.tools():
        registry.register(tool)
    call = {"id":"a","type":"function","function":{"name":"mcp__qq__sticker_react",
            "arguments":json.dumps({"intent":"假哭","fallback":"呜"})}}
    model = SimpleNamespace(model="deepseek-flash", trace_store=None, ainvoke_messages=AsyncMock(side_effect=[ToolModelResponse("", [call], "", "tool_calls", None), ToolModelResponse("[表情包]", [], "", "stop", None)]))
    decision = await ChatAgent(model, tools=registry, harness=chat_harness).generate_reply(user_message="哈哈又歪了",context=ctx(),
        short_term_messages=[],long_term_memory=LongTermMemoryBundle([],[]))
    assert decision.content == "" and decision.sticker.pictures[0]() == PNG
    assert (await lib.react(context=ctx(),intent="假哭",fallback="呜")).pictures[0]() == PNG


@pytest.mark.parametrize("caption,fail,expected", [
    ("",False,["[表情包]"]), ("哈哈",False,["哈哈","[表情包]"]),
    ("",True,["呜"]), ("哈哈",True,["哈哈"])])
async def test_sticker_sending_and_memory(caption,fail,expected,monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    sent = []
    async def send(event, value):
        if not isinstance(value,str):
            assert value.type == "image" and value.data["sub_type"] == 1
            if fail:
                raise RuntimeError()
            value = "[表情包]"
        sent.append(value)
        return {"message_id": len(sent)}
    o = SimpleNamespace(record_assistant_reply=AsyncMock(return_value=None),record_sent_message=AsyncMock())
    reply = PendingAssistantReply(ctx(),caption,1,sticker=StickerReply(caption,"呜",(lambda: PNG,)))
    await _send_reply_and_record(SimpleNamespace(send=send),None,reply,o)
    assert sent == expected
    assert [c.kwargs["content"] for c in o.record_sent_message.await_args_list] == expected
    recorded = o.record_assistant_reply.await_args.args[0]
    assert recorded.sticker is None and recorded.content == "\n".join(expected)


async def test_whole_collection_then_more_and_partial_send(tmp_path, chat_harness):
    lib, msg = await setup(tmp_path)
    await lib.collect(context=ctx())
    with lib.db() as db:
        for i in range(2, 65):
            db.execute("INSERT INTO stickers(room,hash,meaning,picture) VALUES(?,?,?,?)",
                       ("9:1", str(i), f"表情{i}", PNG + bytes([i])))
    assert (await lib.inventory(context=ctx()))["total"] == 64
    assert not (await lib.inventory(context=replace(ctx(), group_id="2")))["items"]
    registry = ToolRegistry()
    for tool in lib.tools():
        registry.register(tool)
    def call(key, name, **args):
        item = dict(id=key, type="function", function=dict(name="mcp__qq__"+name, arguments=json.dumps(args)))
        return ToolModelResponse("", [item], "", "tool_calls", None)
    model = SimpleNamespace(model="deepseek-flash", trace_store=None, ainvoke_messages=AsyncMock(side_effect=[
        call("a","sticker_list"), call("b","sticker_react", send_all=True, fallback="呜"),
        call("c","sticker_react", ids=[64, 2], fallback="呜"),
        ToolModelResponse("[表情包]", [], "", "stop", None)]))
    decision = await ChatAgent(model, tools=registry, harness=chat_harness).generate_reply(
        user_message="全发给我，最后两张再补一下", context=ctx(), short_term_messages=[],
        long_term_memory=LongTermMemoryBundle([], []))
    assert model.ainvoke_messages.await_count == 4
    assert len(decision.sticker.pictures) == 66
    assert decision.sticker.pictures[-1]() == PNG + bytes([2])
    sent = []
    async def send(event, value):
        sent.append(value)
        if len(sent) == 3:
            raise RuntimeError()
        return {"message_id":len(sent)}
    o = SimpleNamespace(record_assistant_reply=AsyncMock(return_value=None),record_sent_message=AsyncMock())
    await _send_reply_and_record(SimpleNamespace(send=send),None,
        PendingAssistantReply(ctx(),decision.content,1,sticker=decision.sticker), o)
    assert len(sent) == 66 and o.record_sent_message.await_count == 65
    assert o.record_assistant_reply.await_args.args[0].content.count("[表情包]") == 65


async def test_backlog_resume_reteach_and_large_inventory(tmp_path):
    lib, msg = await setup(tmp_path)
    lib.observe(ctx(), msg)
    restored, msg = await setup(tmp_path)
    await restored.start()
    try:
        await asyncio.wait_for(restored.queue.join(), 3)
        assert not restored.backlog()
        await restored.history.add_message(replace(msg, content="换了个意思", message_id="2"))
        restored.observe(ctx(), msg)
        await asyncio.wait_for(restored.queue.join(), 3)
        assert restored.llm.ainvoke.await_count == 2
        with restored.db() as db:
            db.executemany("INSERT INTO stickers(room,hash,meaning,picture) VALUES(?,?,?,?)",
                           [("9:1",str(i),"meaning",PNG) for i in range(520)])
        assert (await restored.inventory(context=ctx(), offset=512))["total"] == 521
        assert len((await restored.react(context=ctx(), fallback="呜", send_all=True)).pictures) == 521
    finally:
        await restored.stop()


async def test_semantic_selection_finds_late_rows_in_one_inference(tmp_path):
    lib, _ = await setup(tmp_path)
    with lib.db() as db:
        db.executemany("INSERT INTO stickers(room,hash,meaning,picture,vector) VALUES(?,?,?,?,?)",
                       [("9:1",str(i),"测试",PNG,"[0,1]" if i<100 else "[1,0]") for i in range(101)])
    lib.llm.ainvoke.return_value = '{"ids":[101]}'
    reply = await lib.react(context=ctx(), intent="猫", fallback="呜")
    assert reply.pictures[0]() == PNG
    lib.llm.ainvoke.assert_awaited_once()
    assert json.loads(lib.llm.ainvoke.await_args.args[0])["本群收藏"][0]["id"] == 101


async def test_burst_durable_before_start(tmp_path):
    lib, msg = await setup(tmp_path)
    for i in range(50):
        await lib.observe_async(ctx(), replace(msg, message_id=str(i)))
    assert len(lib.backlog()) == lib.queue.qsize() == 50
