"""One conversation workflow regardless of whether a QQ example exists."""
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from qq_group_chatter.agent.tools import ToolRegistry
from qq_group_chatter.plugins import chat
from test_rsi_cases import seed
from test_rsi_dual import group, jobs
from test_rsi_publish import FEATURE, NOTE, live, reply


@pytest.fixture
def workflow(tmp_path, live, monkeypatch):
    monkeypatch.setattr(chat, "_route_message", AsyncMock())
    registry = ToolRegistry()
    for tool in live.tools():
        registry.register(tool)
    ctx = seed(tmp_path)
    live.model.ainvoke.return_value = '{"confirm":true}'
    return registry, ctx


@pytest.mark.parametrize("change", [
    FEATURE,
    {"name": "表达更自然", "description": "调整回复语气", "acceptance": ["保留原本称呼"]},
    dict(FEATURE, name="修正统计", reproduction="两数相等时，差值被错误省略。"),
])
async def test_new_request_does_not_inherit_unrelated_quote(live, workflow, change):
    tools, ctx = workflow
    evidence = await tools.call("inspect_reply", {}, context=ctx)
    assert evidence["round"]
    ctx = replace(ctx, reply_to_message_id=None, quoted_message=None, message_id="2")
    result = await tools.call("submit_change", dict(change=change, presentation=NOTE), context=ctx)
    assert "送达" in result["result"] and not jobs(live)
    await group(live)
    task, = jobs(live)
    assert task["spec"] == change and "evidence" not in task["spec"]
    assert task["kind"] == "project"
    assert (await tools.call("change_status", {}, context=ctx))["已确认"][0]["name"] == change["name"]
    assert not (await tools.call("change_status", {}, context=replace(ctx, group_id="456")))["已确认"]


async def test_quote_can_inform_feature_without_reproduction(live, workflow):
    tools, ctx = workflow
    evidence = await tools.call("inspect_reply", {}, context=ctx)
    await tools.call("submit_change", dict(change=FEATURE, presentation=NOTE, include_reply=True), context=ctx)
    await reply(live)
    spec = jobs(live)[0]["spec"]
    assert evidence["receipt"] in spec["evidence"] and "reproduction" not in spec


@pytest.mark.parametrize("raw", ['{}', '{"confirm":false}', '{"confirm":1}', 'true',
                                 '{"confirm":true,"version":1}', '{"confirm":false,"confirm":true}', 'bad'])
async def test_invalid_intent_never_enqueues(live, workflow, raw):
    tools, ctx = workflow
    await tools.call("submit_change", dict(change=FEATURE, presentation=NOTE), context=ctx)
    live.model.ainvoke.return_value = raw
    await group(live)
    assert not jobs(live)


@pytest.mark.parametrize("override", [dict(scheduled_task_id="s"), dict(bot_user_id=None),
                                      dict(conversation_type="private", user_id="333", group_id=None)])
async def test_no_implicit_authority(live, workflow, override):
    tools, ctx = workflow
    for name, args in [("inspect_reply", {}), ("submit_change", dict(change=FEATURE, presentation=NOTE)),
                       ("change_status", {})]:
        assert "error" in await tools.call(name, args, context=replace(ctx, **override))
    assert not live.pending and not jobs(live)


@pytest.mark.parametrize("override", [dict(acceptance=[]), dict(name=""), dict(description="[CQ:at,qq=all]"),
                                      dict(command="something"), dict(evidence="forged"), dict(reproduction="")])
async def test_invalid_spec_never_sent(live, workflow, override):
    tools, ctx = workflow
    assert "error" in await tools.call("submit_change", dict(change={**FEATURE, **override}, presentation=NOTE), context=ctx)
    assert not live.pending
    live.provider("201").call_api.assert_not_awaited()


async def test_version_tampering_fails_closed(live, workflow):
    tools, ctx = workflow
    await tools.call("submit_change", dict(change=FEATURE, presentation=NOTE), context=ctx)
    plan, = live.pending.values()
    live.pending[plan.id] = replace(plan, change=replace(plan.change, name="altered"))
    await reply(live)
    assert not jobs(live)


async def test_stale_baseline_fails_closed(live, workflow):
    tools, ctx = workflow
    await tools.call("submit_change", dict(change=FEATURE, presentation=NOTE), context=ctx)
    live.delivery.revision = "0"*40
    assert "基线" in await reply(live)
    assert not jobs(live)


async def test_only_explicit_single_switch_activates(tmp_path, monkeypatch):
    from qq_group_chatter.app import create_default_application, NoopMem0Client
    monkeypatch.chdir(tmp_path)
    for key, value in dict(RSI_BAD_CASE_ENABLED="true", RSI_ADMIN_QQ="101", STICKERS_ENABLED="false",
                           WEB_SEARCH_ENABLED="false").items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("RSI_ENABLED", raising=False)
    app = create_default_application(chat_llm=AsyncMock(), planner_llm=AsyncMock(), mem0_client=NoopMem0Client())
    assert not hasattr(app.orchestrator, "live_rsi")
    assert not {"inspect_reply", "submit_change", "change_status"}.intersection(app.tools.tools)
