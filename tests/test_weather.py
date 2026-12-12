from dataclasses import replace
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from qq_group_chatter.models import build_group_conversation_context
from qq_group_chatter.services import weather


def ctx(group=1):
    return build_group_conversation_context(group_id=group, user_id=3, bot_user_id=9,
        nickname="测试", timestamp=1, message_id=2)


@pytest.fixture
def service(tmp_path, monkeypatch):
    async def lookup(city, region):
        return {city: [30, 120]}
    monkeypatch.setattr(weather, "lookup", lookup)
    monkeypatch.setattr(weather, "forecast", AsyncMock(return_value="晴"))
    monkeypatch.setattr(weather, "now", lambda: datetime(2026, 12, 12, 9, 0))
    bot = AsyncMock()
    bot.call_api.return_value = {"message_id": 5}
    return weather.Weather(tmp_path / "weather.json", lambda _: bot, AsyncMock())


async def test_group_opt_in(service, monkeypatch):
    configure = service.configure
    assert "error" in await configure(context=ctx(), action="enable")
    for group in [1, 2]:
        assert not (await configure(context=ctx(group), action="add", city="杭州"))["enabled"]
    await service.tick()
    bot = service.bot_provider("9")
    bot.call_api.assert_not_called()
    assert (await configure(context=ctx(), action="enable"))["enabled"]
    assert (await configure(context=ctx(), action="add", city="上海"))["enabled"]
    await service.tick()
    await weather.Weather(service.path, service.bot_provider).tick()
    bot.call_api.assert_awaited_once()
    assert bot.call_api.await_args.kwargs["group_id"] == 1
    assert weather.forecast.await_count == 2
    service.record.assert_awaited_once()
    assert not (await configure(context=ctx(), action="disable"))["enabled"]
    monkeypatch.setattr(weather, "now", lambda: datetime(2026, 12, 13, 9, 0))
    await service.tick()
    bot.call_api.assert_awaited_once()


async def test_remove_city_by_name_only_when_unambiguous(service):
    configure = service.configure
    for city in ["甲省 同名市", "乙省 同名市"]:
        await configure(context=ctx(), action="add", city=city)
    await configure(context=ctx(), action="enable")
    assert "error" in await configure(context=ctx(), action="remove", city="同名")
    result = await configure(context=ctx(), action="remove", city="同名", region="甲省")
    assert result["cities"] == ["乙省 同名市"] and result["enabled"]
    assert not (await configure(context=ctx(), action="remove", city="同名"))["enabled"]


async def test_skip_late_and_recheck_during_fetch(service, monkeypatch):
    await service.configure(context=ctx(), action="add", city="杭州")
    await service.configure(context=ctx(), action="enable")
    monkeypatch.setattr(weather, "now", lambda: datetime(2026, 12, 12, 9, 1))
    await service.tick()
    weather.forecast.assert_not_called()
    async def cancel(*args):
        await service.configure(context=ctx(), action="remove", city="杭州")
        return "晴"
    monkeypatch.setattr(weather, "now", lambda: datetime(2026, 12, 13, 9, 0))
    monkeypatch.setattr(weather, "forecast", cancel)
    await service.tick()
    service.bot_provider("9").call_api.assert_not_called()
    assert not (await service.configure(context=ctx(), action="status"))["enabled"]


async def test_ambiguous_and_private(service, monkeypatch):
    monkeypatch.setattr(weather, "lookup", AsyncMock(return_value={"甲": [], "乙": []}))
    assert "candidates" in await service.configure(context=ctx(), action="add", city="同名")
    assert "error" in await service.configure(context=replace(ctx(), conversation_type="private"), action="enable")
    assert not service.path.exists()
