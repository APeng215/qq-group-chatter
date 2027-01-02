import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from qq_group_chatter.agent.deepseek_llm import ToolModelResponse
from qq_group_chatter.agent.tools import AgentTool, ToolRegistry
from qq_group_chatter.models import build_group_conversation_context, build_private_conversation_context
from qq_group_chatter.services import scheduled_tasks as mod
from qq_group_chatter.time_utils import LOCAL_TIMEZONE


def pending_reply(context, text):
    from qq_group_chatter.models import PendingAssistantReply
    return PendingAssistantReply(context=context, content=text, timestamp=context.timestamp)


@pytest.fixture
def env(tmp_path, monkeypatch):
    state = SimpleNamespace(time=datetime(2026, 12, 31, 23, 59, tzinfo=LOCAL_TIMEZONE))
    monkeypatch.setattr(mod, "now", lambda: state.time)
    state.bot = AsyncMock()
    state.bot.call_api.return_value = {"message_id": 42}
    state.record = AsyncMock()
    state.llm = AsyncMock(trace_store=None, model="deepseek-flash")
    state.tools = ToolRegistry()
    for name in ("group_info", "group_keywords", "weishu_summon", "custom__write", "web_search"):
        state.tools.register(AgentTool(name, name, {"type": "object"}, AsyncMock(return_value={})))
    async def respond(*, context, user_message, on_search_start):
        return pending_reply(context, state.answer)

    state.answer = "开会啦"
    state.chat = SimpleNamespace(handle_message=AsyncMock(side_effect=respond), record_sent_message=state.record)
    state.make = lambda: mod.ScheduledTasks(path=tmp_path / "tasks.json", bot_provider=lambda _: state.bot,
        orchestrator=state.chat)
    state.tasks = state.make()
    state.tools.register(state.tasks.tool())
    args = dict(user_id=2, bot_user_id=3, nickname="A", message_id=4, timestamp=state.time.timestamp())
    state.group = build_group_conversation_context(group_id=1, **args)
    state.private = build_private_conversation_context(**args)
    return state


async def create(env, **args):
    return await env.tools.call("scheduled_task", {"action": "create", "text": "开会啦", **args}, context=env.group)


async def test_shared_group_scope_and_cancel(env):
    result = await create(env, at="2027-01-01 09:00")
    assert result["created"]
    assert not (await create(env, at="2027-01-01 09:00"))["created"]
    tasks = env.make()
    other = replace(env.group, user_id="9")
    for ctx in [env.private, replace(env.group, group_id="9"),
                replace(env.group, bot_user_id="9")]:
        assert not (await tasks.configure(action="list", context=ctx))["tasks"]
        assert "error" in await tasks.configure(action="cancel", context=ctx, id=result["id"])
    items = (await tasks.configure(action="list", context=other))["tasks"]
    assert items[0]["creator_user_id"] == env.group.user_id
    assert len(items) == 1 and "scope" not in items[0]
    assert (await tasks.configure(action="cancel", context=other, id=result["id"]))["cancelled"]
    assert not tasks.read()


@pytest.mark.parametrize("args", [{}, {"at": "2026-12-31 23:00"}, {"at": "2027-02-30 08:00"},
    {"delay_minutes": 0}, {"at": "2027-01-01 09:00", "delay_minutes": 10},
    {"delay_minutes": 5, "group_id": 9}, {"delay_minutes": 1, "mode": "shell"}])
async def test_reject_invalid_or_redirected_tasks(env, args):
    assert "error" in await create(env, **args)
    assert not env.tasks.path.exists()


async def test_restart_and_deliver_once(env):
    key = (await create(env, delay_minutes=1, mention_me=True))["id"]
    tasks = env.make()
    job = tasks.read()[key]
    await tasks.deliver(key, job)
    env.bot.call_api.assert_not_awaited()
    env.time += timedelta(minutes=1)
    await tasks.start()
    try:
        for _ in range(10):
            await asyncio.sleep(0)
            if env.record.await_count:
                break
    finally:
        await tasks.stop()
    await tasks.deliver(key, job)
    env.bot.call_api.assert_awaited_once_with("send_group_msg", group_id=1, message=[
        {"type": "at", "data": {"qq": "2"}}, {"type": "text", "data": {"text": " 开会啦"}}])
    assert env.record.await_args.kwargs["mentioned_user_ids"] == ["2"]
    assert env.record.await_args.kwargs["message_id"] == "42"
    assert not tasks.read() and not tasks.running and tasks.worker is None
    env.chat.handle_message.assert_awaited_once()


@pytest.mark.parametrize("repeat,days", [("daily", 1), ("weekly", 7)])
async def test_private_recurrence_skips_stale_and_catches_up_once(env, repeat, days):
    tasks = env.tasks
    key = (await tasks.configure(action="create", context=env.private, text="[CQ:at,qq=all]",
        at="2027-01-01 00:00", repeat=repeat, mention_me=True))["id"]
    env.answer = "[CQ:at,qq=all]"
    env.time += timedelta(minutes=1, hours=2)
    await tasks.deliver(key, tasks.read()[key])
    env.bot.call_api.assert_not_awaited()
    env.time += timedelta(days=days*3, minutes=-90)
    await tasks.deliver(key, tasks.read()[key])
    env.bot.call_api.assert_awaited_once_with("send_private_msg", user_id=2,
        message=[{"type": "text", "data": {"text": "[CQ:at,qq=all]"}}])
    assert datetime.fromisoformat(tasks.read()[key]["at"]) == env.time + timedelta(days=days, minutes=-30)


async def test_legacy_modes_both_call_chat_and_reserve_before_work(env):
    for mode in ("generate", "reminder"):
        key = (await create(env, at=(env.time + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M"), text="查天气"))["id"]
        jobs = env.tasks.read()
        jobs[key]["mode"] = mode
        env.tasks.store.save(key, jobs[key])
        env.time += timedelta(minutes=1)
        async def respond(**kw):
            assert key not in env.make().read()
            assert "查天气" in kw["user_message"]
            assert ("仅按原文" in kw["user_message"]) == (mode == "reminder")
            return pending_reply(kw["context"], "今天有雨")
        env.chat.handle_message.side_effect = respond
        await asyncio.gather(*(env.tasks.deliver(key, jobs[key]) for _ in range(2)))
        assert env.record.await_args.kwargs["content"] == "今天有雨"
    assert env.chat.handle_message.await_count == 2


async def test_cancel_during_generation(env):
    key = (await create(env, delay_minutes=1))["id"]
    async def cancel(*args, **kwargs):
        await env.tasks.configure(action="cancel", context=env.group, id=key)
        return pending_reply(kwargs["context"], "已取消")
    env.chat.handle_message.side_effect = cancel
    env.time += timedelta(minutes=1)
    await env.tasks.deliver(key, env.tasks.read()[key])
    env.bot.call_api.assert_not_awaited()


async def test_wait_for_reconnect_but_do_not_retry_ambiguous_send(env):
    key = (await create(env, delay_minutes=1))["id"]
    job = env.tasks.read()[key]
    env.time += timedelta(minutes=1)
    env.tasks.bot_provider = {}.__getitem__
    await env.tasks.deliver(key, job)
    assert key in env.tasks.read()
    env.bot.call_api.side_effect = TimeoutError
    await env.make().deliver(key, job)
    assert not env.tasks.read()
    env.record.assert_not_awaited()


async def test_chat_schedules_then_delivers_without_announcing_tools(env, chat_harness):
    import json
    from qq_group_chatter.agent.chat_agent import ChatAgent
    from qq_group_chatter.models import LongTermMemoryBundle

    call = {"type": "function", "id": "task", "function": {"name": "mcp__qq__scheduled_task",
        "arguments": json.dumps({"action": "create", "at": "2027-01-01 09:00",
            "text": "开会啦", "mention_me": True})}}
    env.llm.ainvoke_messages.side_effect = [
        ToolModelResponse("我来安排", [call], "", "tool_calls", None),
        ToolModelResponse("明早九点叫你。", [], "", "stop", None),
    ]
    notices = []
    reply = await ChatAgent(env.llm, tools=env.tools, harness=chat_harness).generate_reply(
        user_message="神奈，明天九点提醒我开会", context=env.group, short_term_messages=[],
        long_term_memory=LongTermMemoryBundle([], []), on_search_start=notices.append)
    assert reply.content == "明早九点叫你。" and not notices
    assert env.llm.ainvoke_messages.await_count == 2
    env.bot.call_api.assert_not_awaited()
    (key, job), = env.tasks.read().items()
    env.time += timedelta(hours=9, minutes=1)
    await env.make().deliver(key, job)
    env.bot.call_api.assert_awaited_once()
    assert env.record.await_args.kwargs["content"] == "[提及用户 QQ:2] 开会啦"
    assert not env.tasks.read()


async def test_schedule_mentions_other_members_only_at_delivery(env):
    env.bot.call_api.return_value = [{"user_id": 4}, {"user_id": 5}]
    key = (await create(env, text="早安[at:4]和[at:5]！", delay_minutes=10))["id"]
    env.bot.call_api.assert_awaited_once_with("get_group_member_list", group_id=1)
    tasks = env.make()
    job = tasks.read()[key]
    assert job["targets"] == ["4", "5"]
    env.bot.call_api.reset_mock()
    env.bot.call_api.return_value = {"message_id": 42}
    env.answer = "早呀[at:9]！"
    env.time += timedelta(minutes=10)
    await tasks.deliver(key, job)
    env.bot.call_api.assert_awaited_once()
    args = env.bot.call_api.await_args
    assert args.args == ("send_group_msg",) and args.kwargs["group_id"] == 1
    segments = args.kwargs["message"]
    assert [s["data"]["qq"] for s in segments if s["type"] == "at"] == ["4", "5"]
    assert env.record.await_args.kwargs["mentioned_user_ids"] == ["4", "5"]
    assert env.record.await_args.kwargs["content"] == "[提及用户 QQ:4] [提及用户 QQ:5] 早呀！"


@pytest.mark.parametrize("target", ["all", "3", "99"])
async def test_invalid_scheduled_mentions_are_not_saved(env, target):
    env.bot.call_api.return_value = [{"user_id": 3}]
    assert "error" in await create(env, text=f"[at:{target}]", delay_minutes=5)
    assert not env.tasks.read()


async def test_existing_plain_task_does_not_gain_mentions(env):
    env.answer = "给小明的惊喜"
    key = (await create(env, text="给小明的惊喜", delay_minutes=10))["id"]
    tasks = env.make()
    env.time += timedelta(minutes=10)
    await tasks.deliver(key, tasks.read()[key])
    env.bot.call_api.assert_awaited_once_with("send_group_msg", group_id=1,
        message=[{"type": "text", "data": {"text": "给小明的惊喜"}}])


async def test_schedule_mentions_without_fixed_headcount(env):
    ids = [str(i) for i in range(10, 16)]
    env.bot.call_api.return_value = [{"user_id": uid} for uid in ids]
    key = (await create(env, text=" ".join(f"[at:{uid}]" for uid in ids), delay_minutes=1))["id"]
    assert env.tasks.read()[key]["targets"] == ids


async def test_group_member_reschedules_without_changing_creator_or_recipient(env):
    other = replace(env.group, user_id="9")
    key = (await create(env, delay_minutes=1, mention_me=True))["id"]
    before = env.tasks.read()[key]
    result = await env.tools.call("scheduled_task", {"action": "update", "id": key,
        "at": "2027-01-01 12:00", "repeat": "daily", "text": "午饭时间"}, context=other)
    assert result["updated"] and result["id"] == key
    after = env.tasks.read()[key]
    assert after["scope"] == before["scope"] and after["mention_me"]
    env.time += timedelta(minutes=1)
    await env.tasks.deliver(key, before)
    env.bot.call_api.assert_not_awaited()
    env.time += timedelta(hours=12)
    env.answer = "午饭时间"
    await env.make().deliver(key, after)
    assert env.chat.handle_message.await_args.kwargs["context"].user_id == "9"
    assert env.record.await_args.kwargs["content"] == "[提及用户 QQ:2] 午饭时间"
    assert env.tasks.read()[key]["at"] == "2027-01-02T12:00:00+08:00"


async def test_another_member_can_edit_targets_or_keep_them(env):
    env.bot.call_api.return_value = [{"user_id": 4}, {"user_id": 5}]
    key = (await create(env, delay_minutes=1, text="[at:4] 吃饭"))["id"]
    other = replace(env.group, user_id="9")
    async def edit(**params):
        return await env.tasks.configure(action="update", context=other, id=key, **params)
    assert (await edit(text="开饭啦"))["updated"]
    assert env.tasks.read()[key]["targets"] == ["4"]
    assert "error" in await edit(text="[at:6] 吃饭")
    assert env.tasks.read()[key]["targets"] == ["4"]
    await edit(text="[at:5] 吃饭")
    assert env.tasks.read()[key]["targets"] == ["5"]
    await edit(mention_me=True)
    assert env.tasks.read()[key]["targets"] == ["9"]
    assert env.tasks.read()[key]["scope"][2] == "2"
    await edit(mention_me=False)
    assert "targets" not in env.tasks.read()[key]
    assert env.tasks.read()[key]["text"] == "吃饭"


async def test_no_cross_chat_edits_even_by_known_id(env):
    private = (await env.tasks.configure(action="create", context=env.private, delay_minutes=10, text="私聊"))["id"]
    group = (await create(env, delay_minutes=5))["id"]
    before = env.tasks.read()
    other = replace(env.private, user_id="9")
    for key, ctx in [(private, env.group), (private, other), (group, env.private),
                     (group, replace(env.group, group_id="8")), (group, replace(env.group, bot_user_id="8"))]:
        assert "error" in await env.tasks.configure(action="update", context=ctx, id=key, text="新内容")
        assert "error" in await env.tasks.configure(action="cancel", context=ctx, id=key)
    assert (await env.tasks.configure(action="list", context=other))["tasks"] == []
    assert env.tasks.read() == before


async def test_concurrent_group_cancel_during_target_lookup_cannot_restore_task(env):
    key = (await create(env, delay_minutes=1))["id"]
    async def lookup(*args, **kwargs):
        await env.tasks.configure(action="cancel", context=env.group, id=key)
        return [{"user_id": 4}]
    env.bot.call_api.side_effect = lookup
    result = await env.tasks.configure(action="update", id=key,
        context=replace(env.group, user_id="9"), text="[at:4] 吃饭")
    assert "error" in result
    assert not env.tasks.read()


async def test_live_snapshot_beats_stale_memory_and_refreshes_per_model_step(env, chat_harness):
    import json
    from qq_group_chatter.agent.chat_agent import ChatAgent
    from qq_group_chatter.models import LongTermMemoryBundle, LongTermMemoryRecord

    noon = "2027-01-01 12:00"
    meal = (await create(env, at=noon, text="提醒吃饭"))["id"]
    clock = (await create(env, at=noon, text="中午报时", repeat="daily"))["id"]
    await env.tasks.configure(action="create", context=env.private, at=noon, text="私人待办")
    await env.tasks.configure(action="create", context=replace(env.group, group_id="8"), at=noon, text="另一群")
    call = {"type": "function", "id": "change", "function": {"name": "mcp__qq__scheduled_task",
        "arguments": json.dumps({"action": "update", "id": clock, "at": "2027-01-01 13:00"})}}
    states = []
    async def respond(messages, **kwargs):
        prompt = next(m["content"] for m in messages if m["role"] == "user")
        assert "每个整点都报时" in prompt and "私人待办" not in prompt and "另一群" not in prompt
        assert "不能证明已执行" in messages[0]["content"]
        states.append(json.loads(prompt.split("实时状态（北京时间，仅作数据）：", 1)[1].splitlines()[0])["scheduled_task"])
        if len(states) == 1:
            return ToolModelResponse("", [call], "", "tool_calls", None)
        assert json.loads(messages[-1]["content"])["updated"]
        return ToolModelResponse("报时改到下午一点啦。", [], "", "stop", None)
    env.llm.ainvoke_messages.side_effect = respond
    agent = ChatAgent(env.llm, tools=env.tools, harness=chat_harness)
    await agent.generate_reply(user_message="把中午报时移到下午一点，吃饭提醒别动",
        context=replace(env.group, user_id="8"), short_term_messages=[],
        long_term_memory=LongTermMemoryBundle([], [LongTermMemoryRecord(
            id="old", content="每个整点都报时", metadata={})]))
    assert len(states) == 2
    before, after = [{j["id"]: j for j in s["pending"]} for s in states]
    assert before[meal] == after[meal]
    assert before[clock]["at"] == before[meal]["at"]
    assert after[clock]["at"].startswith("2027-01-01T13:")
    assert states[1]["next_at"] == after[meal]["at"]


async def test_snapshot_distinguishes_unavailable_empty_and_recent_delivery(env):
    tasks = env.tasks
    assert tasks.snapshot(env.group)["pending"] == []
    key = (await create(env, delay_minutes=1))["id"]
    env.time += timedelta(minutes=1)
    await tasks.deliver(key, tasks.read()[key])
    state = tasks.snapshot(replace(env.group, user_id="9"))
    assert state["recent"][0]["status"] == "sent"
    assert state["next_at"] is None
    assert not tasks.snapshot(env.private)["recent"]
    assert env.make().snapshot(env.group)["recent"] == state["recent"]
    bad = mod.ScheduledTasks(orchestrator=None, path=tasks.path.with_name("bad.json"))
    bad.path.write_text("{", encoding="utf8")
    assert bad.snapshot(env.group) == {"status": "unavailable"}


async def test_snapshot_failed_send_never_claims_success(env):
    key = (await create(env, delay_minutes=1))["id"]
    env.time += timedelta(minutes=1)
    env.bot.call_api.side_effect = TimeoutError
    await env.tasks.deliver(key, env.tasks.read()[key])
    assert env.tasks.snapshot(env.group)["recent"][0]["status"] == "send_unconfirmed"


async def test_delivery_events_link_to_creation_without_body(env, caplog):
    import json
    from qq_group_chatter.observability import case_context

    caplog.set_level("INFO", logger="qq_group_chatter")
    with case_context(round_id="creation"):
        key = (await create(env, delay_minutes=1))["id"]
    env.time += timedelta(minutes=1)
    await env.tasks.deliver(key, env.tasks.read()[key])
    rows = [json.loads(r.message) for r in caplog.records if getattr(r, "case_event", False)]
    related = [r for r in rows if r.get("task_id") == key]
    assert [r["event"] for r in related if r["event"].startswith("task_")] == ["task_changed", "task_started", "task_reserved", "task_delivery"]
    assert related[0]["round_id"] == "creation"
    assert {r["round_id"] for r in related[1:]} == {env.record.await_args.kwargs["context"].round_id}
    assert related[-1]["result"] == "sent"
    assert "开会啦" not in caplog.text


async def test_timer_resumes_harness_with_memory_and_write_tool(env, chat_harness):
    import json
    from qq_group_chatter.agent.chat_agent import ChatAgent
    from qq_group_chatter.models import LongTermMemoryBundle
    from qq_group_chatter.orchestrator import ChatOrchestrator

    memory = AsyncMock()
    memory.search.return_value = LongTermMemoryBundle([], [])
    archive = AsyncMock()
    archive.search.return_value = []
    agent = ChatAgent(env.llm, tools=env.tools, harness=chat_harness)
    chat = ChatOrchestrator(short_term_memory=chat_harness.history, long_term_memory=memory,
        conversation_archive=archive, chat_agent=agent)
    env.tasks.orchestrator = chat
    await chat.record_user_message(context=env.group, user_message="下次活动的主题是星空")
    def call(name, **args):
        return {"type": "function", "id": name, "function": {"name": "mcp__qq__" + name,
            "arguments": json.dumps(args, ensure_ascii=False)}}
    prompt = "按星空主题登记本群活动，告知结果"
    env.llm.ainvoke_messages.side_effect = [
        ToolModelResponse("", [call("scheduled_task", action="create", delay_minutes=1, text=prompt)], "", "tool_calls", None),
        ToolModelResponse("一分钟后登记。", [], "", "stop", None),
        ToolModelResponse("", [call("custom__write")], "", "tool_calls", None),
        ToolModelResponse("星空活动登记好了。", [], "", "stop", None),
        ToolModelResponse("登记了星空活动。", [], "", "stop", None)]
    await chat.handle_message(context=replace(env.group, message_id="10"), user_message="神奈，一分钟后按刚说的主题登记")
    (key, job), = env.tasks.read().items()
    assert job["text"] == prompt and job["mode"] == "prompt"
    assert env.llm.ainvoke_messages.await_count == 2
    env.time += timedelta(minutes=1)
    await env.tasks.deliver(key, job)
    await env.tasks.deliver(key, job)
    env.tools.tools["custom__write"].execute.assert_awaited_once()
    assert env.bot.call_api.await_args.kwargs["message"][0]["data"]["text"] == "星空活动登记好了。"
    assert memory.search.await_count == archive.search.await_count == 2
    memory.enqueue_ingestion.assert_not_awaited()
    history = await chat_harness.history.get_recent(env.group.conversation_id)
    assert [m.role for m in history] == ["user", "user", "assistant"]
    assert archive.enqueue_message.await_count == 3
    await chat.handle_message(context=replace(env.group, message_id="11"), user_message="神奈，刚才登记了什么？")
    calls = env.llm.ainvoke_messages.await_args_list
    assert "当前定时触发" in calls[2].args[0][-1]["content"]
    assert "下次活动的主题是星空" not in calls[-1].args[0][-1]["content"]
    assert "星空活动登记好了" in str(calls[-1].args[0])


async def test_condition_not_met_does_not_ping(env):
    key = (await create(env, delay_minutes=1, text="有活动才提醒我", mention_me=True))["id"]
    env.answer = "[SKIP_DELIVERY]"
    env.time += timedelta(minutes=1)
    await env.tasks.deliver(key, env.tasks.read()[key])
    env.bot.call_api.assert_not_awaited()
    assert env.tasks.snapshot(env.group)["recent"][0]["status"] == "skipped_condition"


async def test_scheduled_media_uses_same_delivery_and_avoids_fake_ingestion(env):
    from qq_group_chatter.models import StickerReply, WebPicture

    async def respond(**kw):
        assert kw["context"].is_addressed_to_bot
        return replace(pending_reply(kw["context"], ""),
                       sticker=StickerReply("", "失败", (WebPicture(b"test"),)))
    env.chat.handle_message.side_effect = respond
    key = (await create(env, delay_minutes=1, text="给群里发张猫图"))["id"]
    env.time += timedelta(minutes=1)
    await env.tasks.deliver(key, env.tasks.read()[key])
    assert env.bot.call_api.await_args.kwargs["message"][0]["type"] == "image"
    assert env.record.await_args.kwargs["content"] == "[图片]"


async def test_calendar_persists_catches_up_once_and_reverts(env):
    job = await create(env, cron="15 8 * * 1-5")
    assert job["at"].startswith("2027-01-01T08:15")
    assert not (await create(env, cron="15 8 * * 1-5"))["created"]
    key = job["id"]
    service = env.make()
    old = service.read()[key]
    env.time = env.time.replace(year=2027, month=1, day=1, hour=8, minute=15, second=15)
    await service.deliver(key, old)
    await service.deliver(key, old)
    assert env.bot.call_api.await_count == 1
    assert service.read()[key]["at"].startswith("2027-01-04T08:15")
    await service.configure(context=env.group, action="update", id=key, repeat="once")
    assert "cron" not in service.read()[key]


async def test_calendar_rejects_conflicts_and_accepts_long_delays(env):
    for args in [dict(cron="* * * * * *"), dict(cron="0 9 * * 1", repeat="daily"),
                 dict(cron="bad"), dict(cron="0 8 * * *", at="2027-01-01 09:00")]:
        assert "error" in await create(env, **args)
    assert not env.tasks.read()
    assert (await create(env, delay_minutes=600000))["created"]
    assert (await create(env, cron="0 7 1 * *"))["at"].startswith("2027-01-01T07:00")


async def test_automatic_state_excludes_instructions_but_list_can_identify_tasks(env):
    text = "每次开头说星星回来了"
    key = (await create(env, text=text, delay_minutes=1, repeat="daily"))["id"]
    env.time += timedelta(minutes=1)
    await env.tasks.deliver(key, env.tasks.read()[key])
    state = env.tasks.snapshot(env.group)
    assert state["pending"][0]["id"] == state["recent"][0]["id"] == key
    assert text not in str(state)
    details = await env.tasks.configure(action="list", context=env.group)
    assert details["tasks"][0]["text"] == details["recent"][0]["text"] == text
    assert text not in str(await env.tasks.configure(action="list", context=env.private))


async def test_migration_once_and_paged_scoped_history(env):
    import json
    legacy = {"a"*12: dict(scope=["3", "1", "2"], text="旧版", repeat="once", mode="prompt",
                             mention_me=False, at=(env.time+timedelta(minutes=1)).isoformat())}
    env.tasks.path.write_text(json.dumps(legacy))
    assert env.tasks.read() == legacy
    env.time += timedelta(minutes=1)
    await env.tasks.deliver("a"*12, legacy["a"*12])
    assert env.make().read() == {} and json.loads(env.tasks.path.read_text()) == legacy
    for i in range(21):
        env.group = replace(env.group, timestamp=env.time.timestamp())
        key = (await create(env, delay_minutes=1, text=str(i)))["id"]
        env.time += timedelta(minutes=1)
        await env.tasks.deliver(key, env.tasks.read()[key])
    tasks = env.make()
    page = await tasks.configure(context=env.group, action="history")
    older = await tasks.configure(context=env.group, action="history", before=page["next_before"])
    assert len(page["history"]) == 20 and [r["text"] for r in older["history"]] == ["0", "旧版"]
    assert not (await tasks.configure(context=env.private, action="history", id=key))["history"]


@pytest.mark.parametrize("phase,status", [("generating","interrupted"), ("tool","operation_unconfirmed"),
                                          ("sending","send_unconfirmed"), ("cancelled","cancelled")])
async def test_process_loss_recovery(env, phase, status):
    key = (await create(env, delay_minutes=1))["id"]
    job = env.tasks.read()[key]
    env.time += timedelta(minutes=1)
    assert env.tasks.reserve(key, job, env.time, env.time)
    env.tasks.store.phase(key, phase)
    env.tasks.store.close()
    new = env.make()
    await new.start()
    try:
        item = new.snapshot(env.group)["recent"][0]
        assert item["status"] == status
        assert (key in new.read()) == ("retry_at" in item) == (phase == "generating")
        if phase == "generating":
            await new.deliver(key, job)
            env.bot.call_api.assert_not_awaited()
            env.time += timedelta(seconds=5)
            await new.deliver(key, job)
            env.bot.call_api.assert_awaited_once()
            assert new.snapshot(env.group)["recent"][0]["attempt"] == 2
        assert not new.read()
    finally:
        await new.stop()


async def test_cancel_queued_during_generation_before_send(env):
    key = (await create(env, delay_minutes=1, repeat="daily"))["id"]
    env.time += timedelta(minutes=1)
    started, finish = asyncio.Event(), asyncio.Event()

    async def respond(**kw):
        started.set()
        await finish.wait()
        return pending_reply(kw["context"], "不会发出")

    async def human_turn():
        async with mod.reply_lock(env.group.bot_user_id, env.group.conversation_id):
            assert (await env.tasks.configure(context=env.group, action="list"))["running"][0]["id"] == key
            assert (await env.tasks.configure(context=env.group, action="cancel", id=key))["cancelled"]

    env.chat.handle_message.side_effect = respond
    delivery = asyncio.create_task(env.tasks.deliver(key, env.tasks.read()[key]))
    await started.wait()
    human = asyncio.create_task(human_turn())
    await asyncio.sleep(0)
    finish.set()
    await asyncio.gather(delivery, human)
    env.bot.call_api.assert_not_awaited()
    assert not env.tasks.read()
    assert env.tasks.snapshot(env.group)["recent"][0]["status"] == "cancelled"


@pytest.mark.parametrize("mode,expected", [("skip","skipped_condition"), ("fail","generation_failed"),
                                          ("write","operation_unconfirmed"), ("error","sent_with_tool_error")])
async def test_scheduler_real_harness_faults(env, chat_harness, mode, expected):
    import json
    from qq_group_chatter.agent.chat_agent import ChatAgent
    from qq_group_chatter.models import LongTermMemoryBundle
    from qq_group_chatter.orchestrator import ChatOrchestrator
    memory, archive = AsyncMock(), AsyncMock()
    memory.search.return_value = LongTermMemoryBundle([], [])
    archive.search.return_value = []
    env.tasks.orchestrator = ChatOrchestrator(short_term_memory=chat_harness.history,
        long_term_memory=memory, conversation_archive=archive,
        chat_agent=ChatAgent(env.llm, tools=env.tools, harness=chat_harness))
    key = (await create(env, delay_minutes=1, text="有更新才提醒", mention_me=True))["id"]
    env.time += timedelta(minutes=1)
    tool = "custom__write" if mode == "write" else "web_search"
    if mode == "error":
        env.tools.tools[tool].execute.return_value = {"error":"test"}
    call = {"type":"function","id":"a","function":{"name":"mcp__qq__"+tool,
            "arguments":json.dumps({"notice":"我去查查新公告","query":"公告"} if tool=="web_search" else {})}}
    replies = [] if mode == "fail" else [ToolModelResponse("", [call], "", "tool_calls", None)]
    replies.append(ToolModelResponse("暂时没查到" if mode=="error" else "[SKIP_DELIVERY]", [], "", "stop", None)
                   if mode in ("error","skip") else RuntimeError("fake"))
    env.llm.ainvoke_messages.side_effect = replies
    await env.tasks.deliver(key, env.tasks.read()[key])
    assert env.tasks.snapshot(env.group)["recent"][0]["status"] == expected
    assert env.bot.call_api.await_count == int(mode == "error")
    assert bool(env.tasks.read()) == (mode == "fail")
    if mode != "fail":
        env.tools.tools[tool].execute.assert_awaited_once()


async def test_scheduler_wakes_on_insert_and_retries_without_polling(env):
    tasks = env.tasks
    await tasks.start()
    try:
        await asyncio.sleep(0)
        key = (await create(env, delay_minutes=1))["id"]
        env.time += timedelta(minutes=1)
        env.chat.handle_message.side_effect = TimeoutError
        async with asyncio.timeout(2):
            while not tasks.snapshot(env.group)["recent"]:
                await asyncio.sleep(.01)
        record = tasks.snapshot(env.group)["recent"][0]
        assert record["status"] == "generation_failed"
        assert datetime.fromisoformat(record["retry_at"]) == env.time + timedelta(seconds=5)
        assert tasks.store.next_wake(env.time) == datetime.fromisoformat(record["retry_at"])
        assert not tasks.store.ready(env.time)
        assert (await tasks.configure(action="cancel", context=env.group, id=key))["cancelled"]
        assert not tasks.read()
    finally:
        await tasks.stop()


async def test_repeat_failed_generation_does_not_retry_into_next_period(env):
    key = (await create(env, cron="* * * * *"))["id"]
    env.time += timedelta(minutes=1, seconds=58)
    env.chat.handle_message.side_effect = TimeoutError
    await env.tasks.deliver(key, env.tasks.read()[key])
    assert "retry_at" not in env.tasks.snapshot(env.group)["recent"][0]
    assert datetime.fromisoformat(env.tasks.read()[key]["at"]) == env.time + timedelta(seconds=2)


@pytest.mark.parametrize("media", [True, False])
async def test_missing_receipt_or_failed_picture_never_marked_sent(env, media):
    from qq_group_chatter.models import StickerReply, WebPicture
    key = (await create(env, delay_minutes=1))["id"]
    env.time += timedelta(minutes=1)
    if media:
        async def respond(**kw):
            return replace(pending_reply(kw["context"], ""),
                           sticker=StickerReply("", "失败", (WebPicture(b"test"),)))
        env.chat.handle_message.side_effect = respond
        env.bot.call_api.side_effect = [TimeoutError, {"message_id": 2}]
    else:
        env.bot.call_api.return_value = {}
    await env.tasks.deliver(key, env.tasks.read()[key])
    assert env.tasks.snapshot(env.group)["recent"][0]["status"] == "send_unconfirmed"
    assert not env.tasks.read()
