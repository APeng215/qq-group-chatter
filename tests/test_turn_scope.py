from dataclasses import replace

import pytest

from qq_group_chatter.agent.chat_agent import chat_system_prompt, RSI_RULES, SCHEDULED_RULES
from qq_group_chatter.agent.harness_bridge import TurnBridge
from qq_group_chatter.agent.image_browser import ImageBrowser
from qq_group_chatter.app import create_default_application, NoopMem0Client
from qq_group_chatter.models import build_group_conversation_context, build_private_conversation_context


@pytest.fixture
def make_turn(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    monkeypatch.setenv("RSI_ENABLED", "false")
    for key in ("WEB_SEARCH_ENABLED", "STICKERS_ENABLED", "IMAGE_UNDERSTANDING_ENABLED", "CONVERSATION_ARCHIVE_ENABLED"):
        monkeypatch.setenv(key, "true")
    app = create_default_application(chat_llm=object(), planner_llm=object(), mem0_client=NoopMem0Client())
    agent = app.orchestrator._chat_agent

    def turn(private=False, **opts):
        kw = dict(user_id=22222, bot_user_id=33333, nickname="小青", message_id="20", timestamp=2)
        ctx = (build_private_conversation_context(**kw) if private else
               build_group_conversation_context(group_id=11111, **kw))
        ctx = replace(ctx, **opts)
        return TurnBridge(agent, ctx, "你好", "", None, None, ImageBrowser(app.image_service, ctx, []))
    return turn


async def test_scoped_tools_preserve_group_and_private_capabilities(make_turn):
    group = make_turn()
    private = make_turn(True)
    shared = set("web_search web_fetch project_source recall_conversation scheduled_task list_images "
                 "view_images view_avatar image_search browse_web send_images".split())
    group_only = set("group_keywords group_info group_search_members group_member_info group_notices "
                     "group_honors group_essences group_weather weishu_roster weishu_summon "
                     "sticker_collect sticker_list sticker_react qq_materials".split())
    assert set(private.allowed) == shared
    assert set(group.allowed) == shared | group_only
    assert set(make_turn().allowed) == set(group.allowed)
    assert set(make_turn(keyword_only=True).allowed) == set(group.allowed) - {"group_keywords"}
    assert "weishu_summon" not in private.system and "weishu_summon" in group.system
    assert "不能证明已执行" in private.system and "不能证明已执行" in group.system
    for bridge, targets in ((group, {"sender", "bot", "member", "group"}), (private, {"sender", "bot"})):
        assert set(bridge.allowed["view_avatar"].parameters["properties"]["target"]["enum"]) == targets
        assert RSI_RULES not in bridge.system and SCHEDULED_RULES not in bridge.system
    assert "unavailable" in await private.execute("weishu_summon", {})
    assert (await private.registry.call("weishu_summon", {}, context=private.context))["error"] == "group_only"


@pytest.mark.parametrize("private", [True, False])
def test_optional_rules_follow_capabilities(make_turn, private):
    turn = make_turn(private, scheduled_task_id="demo")
    assert SCHEDULED_RULES in turn.system and RSI_RULES not in turn.system
    assert RSI_RULES in chat_system_prompt(replace(turn.context, scheduled_task_id=None), {"submit_change"})
    assert RSI_RULES not in chat_system_prompt(turn.context, {"submit_change"})
    assert RSI_RULES not in chat_system_prompt(turn.context, {"rsi_run"})


async def test_private_schedule_uses_own_example_and_same_handler(make_turn):
    private = make_turn(True)
    group = make_turn()
    for turn in (private, group):
        tool = turn.allowed["scheduled_task"]
        assert tool.execute == group.allowed["scheduled_task"].execute
        assert tool.snapshot == group.allowed["scheduled_task"].snapshot
        assert ("mention_me" in tool.parameters["properties"]) == (turn is group)
        assert ("[at:" in str(tool.definition())) == (turn is group)
    assert "私聊" in private.allowed["scheduled_task"].description


async def test_learned_voice_is_transient_not_a_hardcoded_identity(chat_harness):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from qq_group_chatter.agent.chat_agent import ChatAgent
    from qq_group_chatter.agent.deepseek_llm import ToolModelResponse
    from qq_group_chatter.models import LongTermMemoryBundle, LongTermMemoryRecord

    invoke = AsyncMock(return_value=ToolModelResponse("在呢。", [], None, "stop", None))
    agent = ChatAgent(SimpleNamespace(ainvoke_messages=invoke, model="deepseek-flash", trace_store=None),
                      harness=chat_harness)
    ctx = build_group_conversation_context(group_id=11111, user_id=22222, bot_user_id=33333,
        nickname="小青", message_id="20", timestamp=2, is_addressed_to_bot=True)
    for i, nickname in enumerate(("青团", "小满")):
        bundle = LongTermMemoryBundle([LongTermMemoryRecord("m1", f"小青希望被称为{nickname}", {})],
                                      [LongTermMemoryRecord("m2", "本群用叽咕咚打招呼", {})])
        await agent.generate_reply(context=replace(ctx, message_id=str(20+i)), user_message="神奈，打个招呼",
                                   short_term_messages=[], long_term_memory=bundle)
        messages = invoke.await_args.args[0]
        assert "牧野神奈" in messages[0]["content"] and "口头禅" in messages[0]["content"]
        assert "叽咕咚" not in messages[0]["content"]
        assert nickname in messages[-1]["content"] and "叽咕咚" in messages[-1]["content"]
        if i:
            assert "青团" not in str(messages)


async def test_progress_refreshes_only_for_new_successful_tool_calls(make_turn):
    import asyncio
    import json
    from unittest.mock import AsyncMock
    from qq_group_chatter.services.deepseek_search import DeepSeekSearchClient

    turn = make_turn()
    client = DeepSeekSearchClient("unused")
    client._post = AsyncMock(return_value={"results": [{"content": "result"}] * 12})
    turn.registry.tools["web_search"] = turn.allowed["web_search"] = client.tools()[0]
    async with asyncio.timeout(1) as timer:
        turn.deadline = timer
        original = timer.when()
        args = dict(query="测试", count=12)
        assert len(json.loads(await turn.execute("web_search", args))["results"]) == 12
        assert client._post.await_args.args[1]["count"] == 12
        renewed = timer.when()
        assert renewed > original
        await turn.execute("web_search", args)
        await turn.execute("web_search", dict(query=""))
        assert timer.when() == renewed
        assert client._post.await_count == 1
    await turn.browser.close()
