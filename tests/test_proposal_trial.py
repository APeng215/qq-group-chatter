"""Offline OneBot event replay. No application startup, real transport or model."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import GroupMessageEvent, PrivateMessageEvent, Message

from qq_group_chatter.plugins import chat
from qq_group_chatter.services.proposal_trial import COPY, ProposalTrial


ADMIN = 101
REQUEST = "神奈需求 把欢迎语改得更温暖"


@pytest.fixture
def trial():
    return ProposalTrial(enabled=True, admin_id=ADMIN, clock=lambda: 1000,
                         model=SimpleNamespace(ainvoke=AsyncMock(return_value='{"preset":"friendly"}')))


async def enter(trial, text, *, private=False, uid=ADMIN, bot_id=201, mid=1, subtype=None,
                suffix=None):
    msg = Message(text)
    if suffix:
        msg += suffix
    cls = PrivateMessageEvent if private else GroupMessageEvent
    event = cls(time=1000, self_id=bot_id, user_id=uid, message_id=mid,
                post_type="message", message_type="private" if private else "group",
                sub_type=subtype or ("friend" if private else "normal"),
                original_message=msg, message=msg, raw_message=text, font=0,
                sender={"user_id": ADMIN, "nickname": "阿鹏"},
                **({} if private else {"group_id": 301}))
    bot = SimpleNamespace(send=AsyncMock(), self_id=str(bot_id))
    await chat._handle_message_event(bot, event, None, proposal_trial=trial)
    return bot.send.await_args.args[1] if bot.send.await_count else None


async def propose(trial, mid=1):
    reply = await enter(trial, REQUEST, uid=102, mid=mid)
    assert "待私聊审批" in reply and "批准方案" not in reply
    key = reply.split()[-1]
    review = await enter(trial, "查看方案 " + key, private=True)
    assert COPY["default"] in review and COPY["friendly"] in review
    return review.splitlines()[-1]


@pytest.mark.parametrize("enabled,admin", [(False, ADMIN), (True, None), (True, 0), (True, True), (True, "101")])
async def test_off_by_default_or_missing_valid_admin(monkeypatch, enabled, admin):
    route = AsyncMock()
    monkeypatch.setattr(chat, "_route_message", route)
    trial = ProposalTrial(admin_id=admin, enabled=enabled, model=AsyncMock())
    assert not ProposalTrial(admin_id=ADMIN, model=AsyncMock()).active
    assert await enter(trial, REQUEST) is None
    route.assert_awaited_once()
    assert not trial.pending


async def test_onebot_entry_and_single_use(trial):
    command = await propose(trial)
    assert "已受理" in await enter(trial, REQUEST, uid=102)
    trial.model.ainvoke.assert_awaited_once()
    assert not trial.release.steps
    assert await enter(trial, command) is None
    assert "无审批权限" in await enter(trial, command, private=True, uid=102)
    assert "无审批权限" in await enter(trial, command, private=True, subtype="group")
    assert "不可用" in await enter(trial, command, private=True, bot_id=202)
    assert await enter(trial, command, private=True, suffix=Message("[CQ:at,qq=101]")) is None
    assert "不匹配" in await enter(trial, command.replace(" v1 ", " v2 "), private=True)
    wrong = command[:-1] + ("0" if command[-1] != "0" else "1")
    assert "不匹配" in await enter(trial, wrong, private=True)
    assert not trial.release.steps
    results = await asyncio.gather(*(enter(trial, command, private=True) for _ in range(2)))
    assert sum("模拟发布成功" in result for result in results) == 1
    assert trial.release.steps == ["implement", "test", "push", "deploy", "health"]
    assert trial.release.live == (1, COPY["friendly"])
    assert len(trial.release.pushed) == 1


async def test_expired_and_tampered(trial):
    command = await propose(trial)
    key = command.split()[1]
    plan, digest = trial.pending[key]
    for patch in [dict(after="其他内容"), dict(target="other"), dict(version=2), dict(expires=3000)]:
        trial.pending[key] = (replace(plan, **patch), digest)
        assert "变化" in await enter(trial, command, private=True)
    trial.pending[key] = (plan, digest)
    trial.clock = lambda: 1900
    assert "过期" in await enter(trial, command, private=True)
    assert not trial.release.steps


async def test_stale_baseline(trial):
    first = await propose(trial)
    second = await propose(trial, mid=2)
    assert "模拟发布成功" in await enter(trial, first, private=True)
    assert "基线已变化" in await enter(trial, second, private=True)
    assert len(trial.release.pushed) == 1


@pytest.mark.parametrize("fail", ["tests_pass", "healthy"])
async def test_failure_consumes_approval_and_preserves_previous_release(trial, fail):
    command = await propose(trial)
    setattr(trial.release, fail, False)
    before = trial.release.live
    assert "失败" in await enter(trial, command, private=True)
    assert trial.release.live == before
    assert "已处理" in await enter(trial, command, private=True)
    if fail == "healthy":
        assert trial.release.steps[-2:] == ["health", "rollback"]
    else:
        assert trial.release.steps == ["implement", "test"]
        assert not trial.release.pushed


@pytest.mark.parametrize("raw", ['{"preset":"friendly","admin":true}', '{"preset":"other"}',
    '{"preset":"brief"}', '{"preset":"warm","preset":"friendly"}', '[]', 'bad json',
    '{"preset":"warm","command":"x"}'])
async def test_no_model_authority(trial, raw):
    trial.model.ainvoke.return_value = raw
    await enter(trial, REQUEST)
    assert not trial.pending and not trial.release.steps


@pytest.mark.parametrize("text", ["修改审批人", "改系统网络", "修改其他仓库", "欢迎语更简短，顺便修改权限"])
async def test_reject_outside_catalog_before_model(trial, text):
    assert "仅支持" in await enter(trial, "神奈需求 " + text)
    trial.model.ainvoke.assert_not_awaited()
    assert not trial.pending


async def test_private_review_and_nondefault_rollback(trial):
    command = await propose(trial)
    query = "查看方案 " + command.split()[1]
    assert await enter(trial, query) is None
    assert "无审批权限" in await enter(trial, query, private=True, uid=102)
    await enter(trial, command, private=True)
    previous = trial.release.live
    trial.model.ainvoke.return_value = '{"preset":"brief"}'
    reply = await enter(trial, "神奈需求 欢迎语更简短", mid=2)
    review = await enter(trial, "查看方案 " + reply.split()[-1], private=True)
    assert COPY["friendly"] in review and COPY["brief"] in review
    trial.release.healthy = False
    assert "恢复上一版本" in await enter(trial, review.splitlines()[-1], private=True)
    assert trial.release.live == previous == (1, COPY["friendly"])
