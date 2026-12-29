import asyncio
from types import SimpleNamespace

import pytest

from qq_group_chatter.agent.tools import ToolRegistry
from qq_group_chatter.services.group_tools import GroupTools


def context(group="100", bot="200", kind="group"):
    return SimpleNamespace(conversation_type=kind, group_id=group, bot_user_id=bot)


class Bot:
    def __init__(self, data):
        self.data = data
        self.calls = []

    async def call_api(self, action, **params):
        self.calls.append((action, params))
        await asyncio.sleep(0)
        return self.data


def registry(bot):
    tools = ToolRegistry()
    for tool in GroupTools(lambda bot_id: bot).tools():
        tools.register(tool)
    return tools


async def test_scope_validation_and_concurrent_contexts():
    bots = {"200": Bot({"group_name": "one"}), "201": Bot({"group_name": "two"})}
    tools = ToolRegistry()
    for tool in GroupTools(bots.__getitem__).tools():
        tools.register(tool)
    assert (await tools.call("group_info", {}, context=context(kind="private")))["error"] == "group_only"
    assert (await tools.call("group_info", {"group_id": 999}, context=context()))["error"] == "invalid_arguments"
    assert (await tools.call("group_info", {}, context=context(bot="missing")))["error"] == "bot_unavailable"
    assert all(not bot.calls for bot in bots.values())
    results = await asyncio.gather(tools.call("group_info", {}, context=context()),
        tools.call("group_info", {}, context=context("101", "201")))
    assert results == [{"group_name": "one"}, {"group_name": "two"}]
    assert bots["200"].calls == [("get_group_info", {"group_id": 100})]
    assert bots["201"].calls == [("get_group_info", {"group_id": 101})]


async def test_search_pagination_and_member_fields():
    bot = Bot([{"user_id": 1, "card": "小明", "nickname": "MING", "title": "画师", "password": "hidden"},
               {"user_id": 2, "card": "小明同学"}, {"user_id": 3, "card": "小红"}])
    tools = registry(bot)
    first = await tools.call("group_search_members", {"query": "小明", "limit": 1}, context=context())
    assert first["total"] == 2 and first["next_offset"] == 1
    assert "password" not in first["items"][0]
    second = await tools.call("group_search_members", {"query": "小明", "offset": 1}, context=context())
    assert second["items"][0]["user_id"] == 2
    bot.data = {"user_id": 1, "role": "admin", "title": "画师"}
    assert (await tools.call("group_member_info", {"user_id": "1"}, context=context()))["title"] == "画师"
    assert bot.calls[-1] == ("get_group_member_info", {"group_id": 100, "user_id": 1, "no_cache": True})


@pytest.mark.parametrize("name,args", [("group_search_members", {"limit": 21}),
    ("group_member_info", {"user_id": "bad"}), ("group_notices", {"offset": -1}),
    ("group_honors", {"type": "bad"})])
async def test_invalid_arguments_do_not_call_bot(name, args):
    bot = Bot([])
    assert (await registry(bot).call(name, args, context=context()))["error"] == "invalid_arguments"
    assert bot.calls == []


async def test_notices_honors_essences_are_bounded_and_text_only():
    bot = Bot([{"sender_id": 1, "message": {"text": "x" * 3000, "images": ["secret-url"]}}])
    tools = registry(bot)
    notice = await tools.call("group_notices", {}, context=context())
    assert notice["items"][0]["message"]["text"].endswith("[截断]")
    assert "secret-url" not in str(notice)
    bot.data = {"current_talkative": {"user_id": 1, "day_count": 3}, "talkative_list": [{"user_id": 2}]}
    honor = await tools.call("group_honors", {}, context=context())
    assert honor["current_talkative"]["day_count"] == 3
    assert bot.calls[-1][1]["type"] == "all"
    bot.data = [{"message_id": 3, "content": [{"type": "text", "data": {"text": "hello"}},
        {"type": "image", "data": {"url": "secret-url"}}]}]
    essence = await tools.call("group_essences", {}, context=context())
    assert essence["items"][0]["text"] == "hello[非文字内容]"
    assert [call[0] for call in bot.calls] == ["_get_group_notice", "get_group_honor_info", "get_essence_msg_list"]


async def test_api_failure_returns_safe_tool_error():
    class FailingBot(Bot):
        async def call_api(self, action, **params):
            raise RuntimeError("private server details")
    result = await registry(FailingBot(None)).call("group_info", {}, context=context())
    assert result == {"error": "RuntimeError", "message": "Tool execution failed"}


class ProfileBot(Bot):
    def __init__(self, member, profile):
        super().__init__(member)
        self.profile = profile

    async def call_api(self, action, **params):
        member = await super().call_api(action, **params)
        if action != "get_stranger_info":
            return member
        if isinstance(self.profile, Exception):
            raise self.profile
        return self.profile


async def test_profile_only_on_request_separates_group_and_account_fields():
    bot = ProfileBot({"group_id": 100, "user_id": 1, "card": "小明", "level": "6", "is_robot": False},
        {"user_id": "1", "qqLevel": 42, "age": 21, "sex": "male", "qid": "ming",
         "long_nick": "今天休息", "reg_time": 1704067200, "status": 30, "is_vip": True,
         "is_years_vip": False, "vip_level": 3, "birthday_month": 2, "birthday_day": 29,
         "province": "浙江", "city": "杭州", "remark": "hidden", "phoneNum": "hidden",
         "email": "hidden", "address": "hidden", "uid": "hidden", "card": "hidden"})
    tools = registry(bot)
    base = await tools.call("group_member_info", {"user_id": "1"}, context=context())
    assert len(bot.calls) == 1 and "long_nick" not in base
    full = await tools.call("group_member_info", {"user_id": "1", "include_profile": True}, context=context())
    assert bot.calls[-1] == ("get_stranger_info", {"user_id": 1, "no_cache": True})
    assert full == {**base, "qq_level": 42, "age": 21, "sex": "male", "qid": "ming",
                    "long_nick": "今天休息", "reg_time": 1704067200, "registered_at": "2024-01-01 08:00",
                    "online_status": "离开", "is_vip": True, "is_years_vip": False, "vip_level": 3,
                    "birthday": "02-29", "province": "浙江", "city": "杭州"}
    assert full["card"] == "小明" and full["level"] == "6" and "hidden" not in str(full)


@pytest.mark.parametrize("member", [None, {}, {"user_id": 2}, {"group_id": 9, "user_id": 1}])
async def test_profile_requires_current_group_member(member):
    bot = ProfileBot(member, {})
    args = {"user_id": "1", "include_profile": True}
    assert "error" in await registry(bot).call("group_member_info", args, context=context(kind="private"))
    assert not bot.calls
    assert "error" in await registry(bot).call("group_member_info", args, context=context())
    assert len(bot.calls) == 1


@pytest.mark.parametrize("profile", [None, TimeoutError(), {"user_id": 9, "long_nick": "hidden"}])
async def test_failed_profile_preserves_membership(profile):
    bot = ProfileBot({"user_id": 1, "role": "admin"}, profile)
    result = await registry(bot).call("group_member_info", {"user_id": "1", "include_profile": True}, context=context())
    assert result == {"user_id": 1, "role": "admin", "profile_unavailable": True}


async def test_rank_and_filter_before_pagination(monkeypatch):
    monkeypatch.setattr("qq_group_chatter.services.group_tools.time", lambda: 1704067200)
    tools = registry(Bot([
        {"user_id": 1, "qq_level": "9", "shut_up_timestamp": 1704067100},
        {"user_id": 2, "qq_level": 0, "age": 0, "sex": "unknown", "area": "", "title_expire_time": 0},
        {"user_id": 3, "qq_level": 12, "shut_up_timestamp": 1704070800, "is_robot": False}]))
    page = await tools.call("group_search_members", {"sort_by": "qq_level", "limit": 1}, context=context())
    assert page["total"] == 2 and page["missing_qq_levels"] == 1 and page["next_offset"] == 1
    assert page["items"][0]["user_id"] == 3
    muted = await tools.call("group_search_members", {"muted_only": True}, context=context())
    assert muted["missing_mute_status"] == 1
    assert muted["items"] == [{"user_id": 3, "muted": True, "muted_until": "2024-01-01 09:00",
                               "shut_up_timestamp": 1704070800, "qq_level": 12, "is_robot": False}]
    all_members = await tools.call("group_search_members", {}, context=context())
    assert all_members["items"][1] == {"user_id": 2}


@pytest.mark.parametrize("fields", [{"qq_level": 55}, {"level": 55}, {"qq_level": 0, "qqLevel": 55}])
async def test_nero_profile_level_and_group_activity_are_distinct(fields):
    bot = ProfileBot({"group_id": 100, "user_id": 1, "level": "9", "qq_level": 0}, {"user_id": 1, **fields})
    result = await registry(bot).call("group_member_info", {"user_id": "1", "include_profile": True}, context=context())
    assert result["level"] == "9" and result["qq_level"] == 55


async def test_nero_ranking_fetches_missing_profiles_once_and_only_in_group():
    class Nero(Bot):
        async def call_api(self, action, **params):
            if action == "get_group_member_list":
                return [{"group_id": 100, "user_id": i, "qq_level": 0, "level": "9",
                         "role": "owner" if i == 1 else "member"} for i in (1, 2, 3)] + [
                    {"group_id": 101, "user_id": 4, "qq_level": 0}]
            uid = params["user_id"]
            self.calls.append(uid)
            return {"user_id": uid if uid != 3 else 999, "qq_level": uid * 10}
    bot = Nero(None)
    tools = registry(bot)
    owner = await tools.call("group_search_members", {"role": "owner"}, context=context())
    assert owner["total"] == 1 and not bot.calls
    for offset in (0, 1):
        result = await tools.call("group_search_members", {"sort_by": "qq_level", "limit": 1, "offset": offset}, context=context())
        assert result["items"][0]["qq_level"] == 20 - offset*10
        assert result["missing_qq_levels"] == 1
    assert bot.calls.count(1) == bot.calls.count(2) == 1 and 4 not in bot.calls


async def test_notice_failure_is_not_empty_and_text_only():
    class Failed(Bot):
        async def call_api(self, *args, **kwargs):
            error = RuntimeError("private")
            error.info = {"wording": "NERONET_ACTION_DISABLED"}
            raise error
    result = await registry(Failed(None)).call("group_notices", {}, context=context())
    assert result["error"] == "notice_disabled" and "private" not in str(result)
    bot = Bot([{"message": {"text": "集合", "images": ["private"]}, "send_to_new_members": True}])
    result = await registry(bot).call("group_notices", {}, context=context())
    assert result["items"] == [{"message": {"text": "集合"}, "send_to_new_member": True}]


async def test_all_notices_and_long_bodies():
    class Notices:
        async def call_api(self, action, **kwargs):
            return [{"notice_id": str(i), "message": {"text": "a"*2000+"end"}} for i in range(75)][:kwargs["count"]]
    tools = registry(Notices())
    ids = []
    offset = 0
    while offset is not None:
        result = await tools.call("group_notices", {"offset": offset}, context=context())
        ids.extend(row["notice_id"] for row in result["items"])
        offset = result["next_offset"]
    assert ids == list(map(str, range(75)))
    page = await tools.call("group_notices", {"offset": 74, "text_offset": 2000}, context=context())
    assert page["items"][0]["message"]["text"] == "end"
    result = await registry(Bot([{"content":"a"*4000+"end"}])).call(
        "group_essences", {"text_offset": 4000}, context=context())
    assert result["items"][0]["text"] == "end"
