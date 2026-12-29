import asyncio
from types import SimpleNamespace

import pytest

from qq_group_chatter.agent.tools import ToolRegistry
from qq_group_chatter.services.team_tools import TeamTools


def context(group="100", kind="group"):
    return SimpleNamespace(group_id=group, conversation_type=kind, bot_user_id="9")


class Bot:
    def __init__(self):
        self.members = [{"user_id": 1, "card": "小明"}, {"user_id": 2, "nickname": "小红"}]
        self.sent = []
        self.fail = False

    async def call_api(self, action, **params):
        if action == "get_group_member_list":
            return self.members
        assert action == "send_group_msg"
        self.sent.append(params)
        if self.fail:
            raise TimeoutError("send unknown")
        return {"message_id": 123}


async def test_roster_persists_and_groups_are_isolated(tmp_path):
    bot = Bot()
    path = tmp_path / "roster.json"
    service = TeamTools(path, lambda _: bot)
    assert (await service.roster(context=context(), action="list"))["total"] == 0
    assert (await service.roster(context=context(), action="add", user_id="1"))["changed"]
    assert not (await service.roster(context=context(), action="add", user_id="1"))["changed"]
    restored = TeamTools(path, lambda _: bot)
    assert (await restored.roster(context=context(), action="list"))["members"] == [{"user_id": "1", "nickname": "小明"}]
    assert (await restored.roster(context=context("101"), action="list"))["total"] == 0
    assert (await restored.roster(context=context(), action="remove", user_id="1"))["total"] == 0


async def test_invalid_targets_and_private_calls_do_not_write(tmp_path):
    bot = Bot()
    service = TeamTools(tmp_path / "roster.json", lambda _: bot)
    assert (await service.roster(context=context(kind="private"), action="add", user_id="1"))["error"] == "group_only"
    assert (await service.summon(context=context(kind="private")))["error"] == "group_only"
    assert (await service.roster(context=context(), action="add"))["error"] == "user_id_required"
    for uid, error in [("9", "cannot_add_bot"), ("10", "not_a_group_member")]:
        assert (await service.roster(context=context(), action="add", user_id=uid))["error"] == error
    assert not service.path.exists()


async def test_consecutive_summons_skip_departed_members_without_cooldown(tmp_path):
    bot = Bot()
    service = TeamTools(tmp_path / "roster.json", lambda _: bot)
    for uid in ("1", "2"):
        await service.roster(context=context(), action="add", user_id=uid)
    bot.members = bot.members[:1]
    results = await asyncio.gather(service.summon(context=context()), service.summon(context=context()))
    assert results[0]["mentioned_user_ids"] == ["1"]
    assert results[0]["skipped_user_ids"] == ["2"]
    assert results[0]["skipped_names"] == ["小红"]
    assert results[1]["sent"] and results[1]["mentioned_user_ids"] == ["1"]
    assert len(bot.sent) == 2
    assert bot.sent[0]["group_id"] == 100
    assert bot.sent[0]["message"][0] == {"type": "at", "data": {"qq": "1"}}


async def test_empty_roster_and_send_failure(tmp_path):
    bot = Bot()
    service = TeamTools(tmp_path / "roster.json", lambda _: bot)
    assert (await service.summon(context=context()))["error"] == "empty_roster"
    await service.roster(context=context(), action="add", user_id="1")
    bot.fail = True
    with pytest.raises(TimeoutError):
        await service.summon(context=context())
    assert len(bot.sent) == 1
    bot.fail = False
    assert (await service.summon(context=context()))["sent"]
    assert len(bot.sent) == 2


async def test_tool_schema_rejects_cross_group_or_at_all(tmp_path):
    registry = ToolRegistry()
    for tool in TeamTools(tmp_path / "roster.json", lambda _: Bot()).tools():
        registry.register(tool)
    for name, args in [("weishu_summon", {"group_id": 101}),
                       ("weishu_roster", {"action": "add", "user_id": "all"})]:
        assert (await registry.call(name, args, context=context()))["error"] == "invalid_arguments"


async def test_roster_beyond_twenty(tmp_path):
    bot = Bot()
    bot.members = [{"user_id": i} for i in range(100, 125)]
    service = TeamTools(tmp_path/"roster.json", lambda _: bot)
    for member in bot.members:
        result = await service.roster(context=context(), action="add", user_id=str(member["user_id"]))
    assert result["total"] == 25
