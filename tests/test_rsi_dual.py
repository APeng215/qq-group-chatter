"""Real production tool registration and QQ handler with fake transport and intent."""
import asyncio
import json
import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message, MessageSegment
from nonebot.adapters.onebot.v11.event import Reply

from qq_group_chatter.agent.tools import ToolRegistry
from qq_group_chatter.models import build_group_conversation_context, build_private_conversation_context
from qq_group_chatter.plugins import chat
from qq_group_chatter.services.mac_delivery import Delivery
from test_rsi_publish import FEATURE, NOTE, live, reply
from test_rsi_project import SPEC


@pytest.fixture
def setup(live, monkeypatch):
    monkeypatch.setattr(chat, "_route_message", AsyncMock())
    live.delivery = Delivery(live, live.publisher.path.parent)
    live.model.ainvoke.return_value = '{"confirm":true}'
    registry = ToolRegistry()
    for tool in live.tools():
        registry.register(tool)
    ctx = build_group_conversation_context(group_id=123, bot_user_id=201, user_id=303,
                                           message_id=1, timestamp=1, nickname="member")
    return registry, ctx


async def submit(setup, **kw):
    registry, ctx = setup
    args = {"feature": FEATURE, "presentation": NOTE, **kw}
    if "project" in kw:
        del args["feature"]
    return await registry.call("rsi_project" if "project" in kw else "rsi_propose", args, context=ctx)


async def group(live, text="好，按这版做吧", *, uid=101, gid=123, mid=78, author=201,
                at=201, subtype="normal", quoted="group", addressed=True):
    msg = Message(MessageSegment.reply(mid)) + MessageSegment.at(at) + MessageSegment.text(text)
    event = GroupMessageEvent(time=1, self_id=201, user_id=uid, message_id=31,
        post_type="message", message_type="group", sub_type=subtype, group_id=gid,
        original_message=msg, message=msg, raw_message=text, font=0, to_me=addressed,
        sender={"user_id": 101, "nickname": "owner"},
        reply=Reply(time=1, message_id=mid, real_id=mid, message_type=quoted,
                    sender={"user_id": author}, message=Message("不信任引用正文")))
    bot = live.provider("201")
    await chat._handle_message_event(bot, event, SimpleNamespace(live_rsi=live))


def jobs(live):
    with live.delivery.queue.tx() as db:
        return [json.loads(r[0]) for r in db.execute("select body from jobs")]


@pytest.mark.parametrize("project", [False, True])
async def test_two_views_same_authorization(live, setup, project):
    spec = SPEC if project else FEATURE
    note = dict(NOTE, brief="时间换算") if project else NOTE
    await submit(setup, **({"project": SPEC, "presentation": note} if project else {}))
    bot = live.provider("201")
    private, public = bot.call_api.await_args_list
    assert private.args[0] == "send_private_msg" and private.kwargs["user_id"] == 101
    assert public.args[0] == "send_group_msg" and public.kwargs["group_id"] == 123
    full, brief = private.kwargs["message"], public.kwargs["message"]
    assert all(v in full for v in note.values()) and spec["description"] in full
    assert "v1" in full and "v1" in brief and note["brief"] in brief
    assert spec["description"] not in brief and note["implementation"] not in brief
    assert spec["description"] not in str(live.state(setup[1]))
    assert live.previews[201, 101, 77] == live.group_previews[201, 123, 78]
    await group(live)
    assert "已入队" in bot.send.await_args.args[-1]
    assert "已处理" in await reply(live)
    assert [j["spec"] for j in jobs(live)] == [spec]
    assert note["risks"] not in str(jobs(live))


async def test_scope_identity_and_intent(live, setup):
    await submit(setup)
    for args in [dict(uid=303), dict(gid=456), dict(mid=77), dict(author=303),
                 dict(at=999), dict(subtype="anonymous"), dict(quoted="private"), dict(text="")]:
        await group(live, **args)
        assert not live.model.ainvoke.await_count, args
    live.model.ainvoke.assert_not_awaited()
    live.model.ainvoke.return_value = "{}"
    for text in ("别做了", "如果免费就做", "这个是上次那个吗", "改一下再说"):
        await group(live, text)
    assert live.model.ainvoke.await_count == 4
    assert not jobs(live)
    live.model.ainvoke.return_value = '{"confirm":true}'
    await reply(live, text="我同意按这个方案开发")
    await group(live)
    assert "已处理" in live.provider("201").send.await_args.args[-1]
    assert len(jobs(live)) == 1


async def test_concurrent_confirmations(live, setup):
    await submit(setup)
    barrier = asyncio.Barrier(2)
    async def decide(*args, **kwargs):
        await asyncio.wait_for(barrier.wait(), 2)
        return '{"confirm":true}'
    live.model.ainvoke.side_effect = decide
    await asyncio.gather(group(live), reply(live))
    assert len(jobs(live)) == 1 and not live.pending
    assert sum("已入队" in c.args[-1] for c in live.provider("201").send.await_args_list) == 1


async def test_revise_and_expire(live, setup):
    await submit(setup)
    live.provider("201").call_api.side_effect = [{"message_id": 79}, {"message_id": 80}]
    await submit((setup[0], replace(setup[1], message_id="2")), revise=1,
                 presentation=dict(NOTE, brief="换个更直观的说法"))
    assert live.previews[201, 101, 79] == live.group_previews[201, 123, 80]
    assert live.previews[201, 101, 79][1] == 2
    await group(live)
    await reply(live)
    assert not jobs(live)
    live.clock = lambda: 10**11
    await group(live, mid=80)
    assert "过期" in live.provider("201").send.await_args.args[-1] and not jobs(live)


async def test_private_only(live, setup):
    ctx = build_private_conversation_context(user_id=101, bot_user_id=201, message_id=7,
                                              nickname="owner", timestamp=1)
    await submit((setup[0], ctx))
    assert live.provider("201").call_api.await_count == 1
    assert not live.group_previews and not live.state(setup[1])["pending"]
    await group(live, mid=77)
    assert not jobs(live)
    assert "已入队" in await reply(live)


@pytest.mark.parametrize("lost", ["private", "group"])
async def test_transport_failure(live, setup, lost):
    api = live.provider("201").call_api
    api.side_effect = [TimeoutError()] if lost == "private" else [{"message_id": 77}, {}]
    result = await submit(setup)
    await group(live)
    assert not jobs(live) and not live.group_previews
    if lost == "private":
        assert "不可执行" in result["result"] and not live.pending and api.await_count == 1
    else:
        assert "群内送达未确认" in result["result"] and "已入队" in await reply(live)


async def test_harness_group_request_to_confirmation(live, tmp_path, monkeypatch):
    from qq_group_chatter.agent.chat_agent import ChatAgent
    from qq_group_chatter.agent.deepseek_llm import ToolModelResponse
    from qq_group_chatter.agent.harness import Harness
    from qq_group_chatter.models import LongTermMemoryBundle
    from qq_group_chatter.orchestrator import ChatOrchestrator
    from qq_group_chatter.services.short_term_memory import ShortTermMemoryService

    monkeypatch.setattr(chat, "CHAT_KEYWORD_TRIGGER_ENABLED", True)
    live.delivery = Delivery(live, live.publisher.path.parent)
    live.model.ainvoke.return_value = '{"confirm":true}'
    registry = ToolRegistry()
    for tool in live.tools():
        registry.register(tool)
    requests = []

    async def invoke(messages, **kwargs):
        requests.append(messages)
        calls = []
        if len(requests) == 1:
            calls.append(dict(id="call_1", type="function", function=dict(
                name="mcp__qq__rsi_propose",
                arguments=json.dumps(dict(feature=FEATURE, presentation=NOTE)))))
        return ToolModelResponse("" if calls else "还有想补充的吗？", calls, "reason",
                                 "tool_calls" if calls else "stop", None)

    history = ShortTermMemoryService()
    model = SimpleNamespace(ainvoke_messages=invoke, model="deepseek-flash", trace_store=None)
    agent = ChatAgent(model, tools=registry, harness=Harness(history, tmp_path / "session"))
    memory = SimpleNamespace(search=AsyncMock(return_value=LongTermMemoryBundle([], [])),
                             enqueue_ingestion=AsyncMock())
    orch = ChatOrchestrator(short_term_memory=history, long_term_memory=memory, chat_agent=agent)
    orch.live_rsi = live
    bot = live.provider("201")
    bot.send.return_value = {"message_id": 88}
    for i, text in enumerate(["新功能", "神奈，帮大家加个算极差的功能吧"]):
        msg = Message(text)
        event = GroupMessageEvent(time=1700000000+i, self_id=201, user_id=303, message_id=i+1,
            post_type="message", message_type="group", sub_type="normal", group_id=123,
            original_message=msg, message=msg, raw_message=text, font=0, sender={"nickname":"tester"})
        await chat._handle_message_event(bot, event, orch)
        assert bot.call_api.await_count == 2*i
    assert len(requests) == 2 and not jobs(live)
    assert NOTE["implementation"] not in str(requests[1][-1])
    await group(live, "就照你说的来")
    assert len(jobs(live)) == 1


async def test_avatar_discussion_submits_then_enqueues_on_reference(live, tmp_path, monkeypatch):
    from qq_group_chatter.agent.chat_agent import ChatAgent
    from qq_group_chatter.agent.deepseek_llm import ToolModelResponse, create_deepseek_chat_llm
    from qq_group_chatter.agent.harness import Harness
    from qq_group_chatter.models import LongTermMemoryBundle
    from qq_group_chatter.orchestrator import ChatOrchestrator
    from qq_group_chatter.services.short_term_memory import ShortTermMemoryService

    monkeypatch.setattr(chat, "CHAT_KEYWORD_TRIGGER_ENABLED", True)
    live.delivery = Delivery(live, live.publisher.path.parent)
    registry = ToolRegistry()
    for tool in live.tools():
        registry.register(tool)
    project = {
        "name": "查看群成员头像",
        "description": "按 QQ 号或群昵称查看本群成员或神奈自己的头像，重名时先追问。",
        "acceptance": ["可查看普通群成员和自己的头像", "重名或找不到时不给出错误的头像"],
    }
    note = dict(NOTE, brief="按 QQ 号或称呼看群友和神奈自己的头像。")
    requests = []

    async def invoke(messages, **kwargs):
        requests.append(messages)
        if len(requests) == 1:
            assert "明确要求暂缓" in messages[0]["content"]
            return ToolModelResponse("可以按群昵称查，重名先问。", [], None, "stop", None)
        if len(requests) == 2:
            assert "无需再等一句" in messages[0]["content"]
            return ToolModelResponse("", [dict(id="avatar", type="function", function=dict(
                name="mcp__qq__rsi_project", arguments=json.dumps(dict(project=project, presentation=note))))],
                None, "tool_calls", None)
        return ToolModelResponse("方案发好了，引用正式方案就能确认。", [], None, "stop", None)

    if os.environ.get("RSI_TEST_REAL_DEEPSEEK") == "1":
        model = create_deepseek_chat_llm()
        assert model is not None
        live.model = model
    else:
        model = SimpleNamespace(ainvoke_messages=invoke, model="deepseek-flash", trace_store=None)
        live.model.ainvoke.return_value = '{"confirm":true}'

    history = ShortTermMemoryService()
    agent = ChatAgent(model, tools=registry, harness=Harness(history, tmp_path / "avatar-session"))
    memory = SimpleNamespace(search=AsyncMock(return_value=LongTermMemoryBundle([], [])),
                             enqueue_ingestion=AsyncMock())
    orchestrator = ChatOrchestrator(short_term_memory=history, long_term_memory=memory, chat_agent=agent)
    orchestrator.live_rsi = live
    bot = live.provider("201")
    bot.send.return_value = {"message_id": 88}

    async def request(text, message_id):
        message = Message(text)
        event = GroupMessageEvent(time=1700000000 + message_id, self_id=201, user_id=101,
            message_id=message_id, post_type="message", message_type="group", sub_type="normal",
            group_id=123, original_message=message, message=message, raw_message=text, font=0,
            sender={"nickname": "tester"})
        await chat._handle_message_event(bot, event, orchestrator)

    await request("神奈，能不能让你认群友和自己的头像？先聊做法，先别提交。", 1)
    bot.call_api.assert_not_awaited()
    await request("神奈，这个功能就这么定了，按 QQ 号或者群昵称查，重名先问，找不到就直说。", 2)
    assert [call.args[0] for call in bot.call_api.await_args_list] == ["send_private_msg", "send_group_msg"]
    assert not jobs(live)
    await group(live, "确认，你更新吧")
    assert "已入队" in bot.send.await_args.args[-1]
    queued, = jobs(live)
    assert queued["kind"] == "project" and "头像" in queued["spec"]["description"]


async def test_private_edit_of_group_proposal_only_shares_new_brief(live, setup):
    await submit(setup)
    api = live.provider("201").call_api
    api.side_effect = [{"message_id": "79"}, {"message_id": "-80"}]
    ctx = build_private_conversation_context(user_id=101, bot_user_id=201, message_id=7,
                                              nickname="owner", timestamp=1)
    await submit((setup[0], ctx), revise=1,
                 presentation=dict(NOTE, brief="更新的群聊简版", risks="仅管理员查看的测试计划"))
    assert api.await_args.kwargs["group_id"] == 123
    assert "更新的群聊简版" in api.await_args.kwargs["message"]
    assert "仅管理员查看" not in api.await_args.kwargs["message"]
    await group(live, mid=-80)
    assert len(jobs(live)) == 1


async def test_reused_group_receipt_cannot_retarget_confirmation(live, setup):
    await submit(setup)
    api = live.provider("201").call_api
    api.side_effect = [{"message_id": 79}, {"message_id": 78}]
    await submit((setup[0], replace(setup[1], message_id="2")), revise=1,
                 presentation=dict(NOTE, brief="不同版本"))
    await group(live)
    live.model.ainvoke.assert_not_awaited()
    assert not jobs(live)


async def test_invalid_preview_does_not_supersede(live, setup):
    await submit(setup)
    result = await submit((setup[0], replace(setup[1], message_id="2")), revise=1,
                          presentation=dict(NOTE, brief="[CQ:at,qq=all]"))
    assert result["error"] == "invalid_presentation"
    assert live.provider("201").call_api.await_count == 2
    await group(live)
    assert len(jobs(live)) == 1
