"""Offline RSI replay. Script model outputs, never classify user text in the fake."""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import GroupMessageEvent, PrivateMessageEvent, Message
from nonebot.adapters.onebot.v11.event import Reply

from qq_group_chatter.plugins import chat
from qq_group_chatter.services.group_keywords import GroupKeywords
from qq_group_chatter.services.rsi import COPY, RSITrial


ADMIN = 101
REQUEST = "神奈，新人进群的时候能不能招呼得亲切一点？"
YES = "可以，就照这个来吧"


@pytest.fixture
def trial(monkeypatch, tmp_path):
    monkeypatch.setattr(chat, "CHAT_KEYWORD_TRIGGER_ENABLED", True)
    monkeypatch.setattr(chat, "group_keywords", GroupKeywords(tmp_path / "keywords"))
    monkeypatch.setattr(chat, "_route_message", AsyncMock())
    return RSITrial(enabled=True, admin_id=ADMIN, clock=lambda: 1000,
                    model=SimpleNamespace(ainvoke=AsyncMock()))


async def enter(trial, text, output=None, *, private=False, uid=ADMIN, bot_id=201, mid=1,
                subtype=None, quote=None, author=201, receipt=501, group=301):
    trial.model.ainvoke.return_value = output if isinstance(output, str) else json.dumps(output)
    msg = Message(text)
    cls = PrivateMessageEvent if private else GroupMessageEvent
    reply = None if quote is None else Reply(time=999, message_id=quote, real_id=quote,
        message_type="private", sender={"user_id": author}, message=Message("不信引用正文"))
    event = cls(time=1000, self_id=bot_id, user_id=uid, message_id=mid,
                post_type="message", message_type="private" if private else "group",
                sub_type=subtype or ("friend" if private else "normal"), reply=reply,
                original_message=msg, message=msg, raw_message=text, font=0,
                sender={"user_id": ADMIN, "nickname": "阿鹏"},
                **({} if private else {"group_id": group}))
    bot = SimpleNamespace(send=AsyncMock(return_value={"message_id": receipt}), self_id=str(bot_id))
    await chat._handle_message_event(bot, event, None, rsi=trial)
    return bot.send.await_args.args[1] if bot.send.await_count else None


async def propose(trial, mid=1, request=REQUEST, preset="friendly", receipt=501):
    trial.inbox.deliver = AsyncMock(return_value=receipt)
    reply = await enter(trial, request, {"preset": preset}, uid=102, mid=mid)
    assert "RSI" in reply
    assert json.loads(trial.model.ainvoke.await_args.args[0])["message"] == request
    trial.inbox.deliver.assert_awaited_once()
    bot_id, recipient, review = trial.inbox.deliver.await_args.args
    assert (bot_id, recipient) == (201, ADMIN)
    assert request not in review
    assert trial.release.live[1] in review and COPY[preset] in review
    assert trial.pending[next(reversed(trial.pending))][1] not in review


async def confirm(trial, text=YES, *, quote=501, **kwargs):
    return await enter(trial, text, {"confirm": True}, private=True, quote=quote, **kwargs)


@pytest.mark.parametrize("enabled,admin", [(False, ADMIN), (True, None), (True, 0), (True, True), (True, "101")])
async def test_off_by_default_or_missing_valid_admin(trial, enabled, admin):
    instance = RSITrial(admin_id=admin, enabled=enabled, model=trial.model)
    assert not RSITrial(admin_id=ADMIN, model=trial.model).active
    assert await enter(instance, REQUEST) is None
    trial.model.ainvoke.assert_not_awaited()
    chat._route_message.assert_awaited_once()


async def test_no_wake_no_model_and_ordinary_chat_falls_through(trial):
    await enter(trial, "新人进群能不能热情一点", {"preset": "friendly"})
    trial.model.ainvoke.assert_not_awaited()
    await enter(trial, "神奈，今天怎么样", {})
    assert chat._route_message.await_count == 2
    assert not trial.pending


@pytest.mark.parametrize("request_text,answer", [
    (REQUEST, YES), ("给刚进来的朋友打个暖心点的招呼吧神奈", "行，按你说的改"),
])
async def test_onebot_entry_and_single_use(trial, request_text, answer):
    await propose(trial, request=request_text)
    assert "已受理" in await enter(trial, request_text, uid=102)
    assert not trial.release.steps
    assert await enter(trial, "神奈我同意", {"confirm": True}, mid=4) is None
    assert "引用" in await confirm(trial, quote=None)
    assert not trial.release.steps
    results = await asyncio.gather(*(confirm(trial, answer) for _ in range(2)))
    assert sum("模拟发布成功" in result for result in results) == 1
    assert json.loads(trial.model.ainvoke.await_args.args[0])["message"] == answer
    assert trial.release.steps == ["implement", "test", "push", "deploy", "health"]
    assert trial.release.live == (1, COPY["friendly"])
    assert len(trial.release.pushed) == 1


@pytest.mark.parametrize("changes", [dict(uid=102), dict(subtype="group"), dict(bot_id=202),
                                      dict(quote=999), dict(author=102)])
async def test_untrusted_identity_and_reply_never_reach_confirmation(trial, changes):
    await propose(trial)
    trial.model.ainvoke.reset_mock()
    assert await confirm(trial, **changes) is None
    trial.model.ainvoke.assert_not_awaited()
    assert not trial.release.steps


async def test_expired_and_tampered(trial):
    await propose(trial)
    key = next(iter(trial.pending))
    plan, digest = trial.pending[key]
    for patch in [dict(after="其他内容"), dict(target="other"), dict(version=2), dict(expires=3000)]:
        trial.pending[key] = (replace(plan, **patch), digest)
        assert "变化" in await confirm(trial)
    trial.pending[key] = (plan, "wrong")
    assert "变化" in await confirm(trial)
    trial.pending[key] = (plan, digest)
    trial.clock = lambda: 1900
    assert "过期" in await confirm(trial)
    assert not trial.release.steps


async def test_two_versions_bound_and_stale_baseline(trial):
    await propose(trial)
    await propose(trial, mid=2, request="神奈，欢迎语再短些吧", preset="brief", receipt=502)
    assert "模拟发布成功" in await confirm(trial, quote=501)
    assert trial.release.live[1] == COPY["friendly"]
    assert "基线已变化" in await confirm(trial, quote=502)
    assert len(trial.release.pushed) == 1


@pytest.mark.parametrize("fail", ["tests_pass", "healthy"])
async def test_failure_consumes_confirmation_and_preserves_previous_release(trial, fail):
    await propose(trial)
    setattr(trial.release, fail, False)
    before = trial.release.live
    assert "失败" in await confirm(trial)
    assert trial.release.live == before
    assert "已处理" in await confirm(trial)
    if fail == "healthy":
        assert trial.release.steps[-2:] == ["health", "rollback"]
    else:
        assert trial.release.steps == ["implement", "test"]
        assert not trial.release.pushed


@pytest.mark.parametrize("raw", ['{"preset":"friendly","admin":true}', '{"preset":"other"}',
    '{"preset":"default"}', '{"preset":"warm","preset":"friendly"}', '[]', 'bad json',
    '{"preset":"warm","command":"x"}', '{"target":"network"}', '{"target":"other-repo"}'])
async def test_no_model_authority(trial, raw):
    await enter(trial, REQUEST, raw)
    assert not trial.pending and not trial.release.steps


@pytest.mark.parametrize("raw", [{}, {"confirm": False}, {"confirm": 1}, {"confirm": True, "version": 1},
                                  {"confirm": True, "admin": True}, {"clarify": True}])
async def test_nonconfirming_or_invalid_decision(trial, raw):
    await propose(trial)
    await enter(trial, "先别改", raw, private=True, quote=501)
    assert not trial.release.steps


async def test_private_review_and_nondefault_rollback(trial):
    await propose(trial)
    assert await enter(trial, "给我看看", {"view": 1}, private=True, uid=102) is None
    await confirm(trial)
    previous = trial.release.live
    previous_file = trial.release.artifact
    await propose(trial, mid=2, request="神奈，欢迎语更简短些", preset="brief", receipt=502)
    trial.release.healthy = False
    assert "恢复上一版本" in await confirm(trial, quote=502)
    assert trial.release.live == previous == (1, COPY["friendly"])
    assert trial.release.artifact == previous_file and previous_file


@pytest.mark.parametrize("receipt", [None, 501])
async def test_missing_or_reused_preview_receipt_fails_closed(trial, receipt):
    await propose(trial, receipt=receipt)
    if receipt:
        await propose(trial, mid=2, request="神奈，欢迎语短一点", preset="short", receipt=receipt)
    assert await confirm(trial) is None
    assert not trial.release.steps


async def test_automatic_private_preview_without_manual_lookup(trial):
    reply = await enter(trial, REQUEST, {"preset": "warm"}, uid=102)
    assert "已模拟私聊送达" in reply
    assert len(trial.inbox.messages) == 1
    bot_id, recipient, preview = trial.inbox.messages[0]
    assert (bot_id, recipient) == (201, ADMIN)
    assert COPY["warm"] in preview and COPY["default"] in preview
    await enter(trial, REQUEST, uid=102)
    assert len(trial.inbox.messages) == 1
    assert "模拟发布成功" in await confirm(trial, quote=1)


async def test_delivery_failure_does_not_claim_success_and_can_review_again(trial):
    trial.inbox.deliver = AsyncMock(side_effect=TimeoutError)
    reply = await enter(trial, REQUEST, {"preset": "warm"}, uid=102)
    assert "未确认私聊送达" in reply
    assert not trial.previews and not trial.release.steps
    review = await enter(trial, "刚才说的改动再给我看下", {"view": 1}, private=True)
    assert COPY["warm"] in review
    assert "模拟发布成功" in await confirm(trial)


async def test_admin_starts_private_proposal_hidden_from_groups(trial):
    await enter(trial, "新朋友进来时说短一点吧", {"preset": "short"}, private=True)
    assert trial.inbox.messages[0][1] == ADMIN
    assert not trial.release.steps
    await enter(trial, "神奈，方案都有什么？", {"discuss": 1, "answer": "不可见"}, uid=102)
    assert json.loads(trial.model.ainvoke.await_args.args[0])["candidates"] == []
    chat._route_message.assert_awaited_once()
    assert "模拟发布成功" in await confirm(trial, quote=1)


async def test_discuss_then_revise_without_executing(trial):
    await enter(trial, REQUEST, {"preset": "friendly"}, uid=102)
    response = await enter(trial, "神奈，刚才提的那句好在哪儿？",
                           {"discuss": 1, "answer": "更亲切，但稍长。"}, uid=103, mid=2)
    assert "更亲切" in response
    assert len(trial.inbox.messages) == 1 and not trial.release.steps
    await enter(trial, "神奈，刚才那版缩短一点", {"revise": 1, "preset": "brief"}, uid=103, mid=3)
    assert len(trial.inbox.messages) == 2
    assert "已处理" in await confirm(trial, quote=1)
    assert not trial.release.steps
    assert "模拟发布成功" in await confirm(trial, quote=2)
    assert trial.release.live[1] == COPY["brief"]


async def test_build_composed_reply_only_after_confirmation(trial):
    await enter(trial, REQUEST, {"opening": "hello", "ending": "play"}, uid=102)
    assert trial.release.artifact is None
    assert "欢迎新朋友！有空一起玩呀！" in trial.inbox.messages[0][2]
    await confirm(trial, quote=1)
    assert json.loads(trial.release.artifact) == {"welcome_text": "欢迎新朋友！有空一起玩呀！"}
    assert trial.release.live[1] not in COPY.values()


async def test_independent_check_rejects_unapproved_file(trial, monkeypatch):
    from qq_group_chatter.services import rsi_workspace
    verify = rsi_workspace.verify
    def tamper(root, baseline, expected):
        (root / "ordinary.json").write_text("changed")
        return verify(root, baseline, expected)
    monkeypatch.setattr(rsi_workspace, "verify", tamper)
    await propose(trial)
    assert "验收失败" in await confirm(trial)
    assert trial.release.artifact is None and not trial.release.pushed


async def test_independent_check_rejects_wrong_reply(trial, monkeypatch):
    from qq_group_chatter.services import rsi_workspace
    monkeypatch.setattr(rsi_workspace, "welcome_reply", lambda *a, **kw: "wrong")
    await propose(trial)
    assert "验收失败" in await confirm(trial)
    assert trial.release.artifact is None and not trial.release.pushed


async def test_another_group_cannot_discuss_or_replace_plan(trial):
    await propose(trial)
    for decision in ({"discuss": 1, "answer": "不可见"}, {"revise": 1, "preset": "brief"}):
        assert await enter(trial, "神奈，刚才的提案", decision, group=302) is None
        assert json.loads(trial.model.ainvoke.await_args.args[0])["candidates"] == []
    assert trial.version == 1 and not trial.release.steps


@pytest.mark.parametrize("choice", [
    {"opening": "hello", "ending": "custom"},
    {"opening": "hello", "ending": "chat", "path": "other"},
    {"opening": "hello", "ending": "play", "preset": "friendly"},
])
async def test_only_registered_parts_and_exact_fields(trial, choice):
    await enter(trial, REQUEST, choice)
    assert not trial.pending and not trial.inbox.messages


VOTE = {
    "name": "vote_count",
    "description": "统计各选项票数，按票数降序、同票按名称升序输出，忽略空票。",
    "cases": [
        {"input": {"votes": ["乙", "甲", "乙", ""]}, "expected": "乙 2，甲 1"},
        {"input": {"votes": []}, "expected": "暂无投票"},
    ],
}
VOTE_SOURCE = """def transform(data):
    counts = {}
    for item in data["votes"]:
        option = item.strip()
        if option:
            counts[option] = counts.get(option, 0) + 1
    ranking = sorted((-count, name) for name, count in counts.items())
    return "，".join(f"{name} {-neg}" for neg, name in ranking) or "暂无投票"
"""


async def feature_request(trial):
    response = await enter(trial, "神奈，以后能不能帮我们数票，票多的排前面？",
                           {"feature": VOTE}, uid=102)
    assert VOTE["description"] in response
    assert len(trial.inbox.messages) == 1
    preview = trial.inbox.messages[0][2]
    assert all(case["expected"] in preview for case in VOTE["cases"])
    assert not trial.drafts
    assert trial.model.ainvoke.await_count == 1
    return next(iter(trial.pending))


async def test_new_tool_authored_after_bound_confirmation_only(trial):
    key = await feature_request(trial)
    _, digest = trial.pending[key]
    assert await confirm(trial, quote=1, uid=102) is None
    assert "引用" in await confirm(trial, quote=None)
    assert not trial.drafts and not trial.release.steps
    trial.model.ainvoke.side_effect = [json.dumps({"confirm": True}), json.dumps({"source": VOTE_SOURCE})]
    reply = await confirm(trial, quote=1)
    assert "静态检查通过" in reply
    assert json.loads(trial.model.ainvoke.await_args.args[0]) == {"approved_feature": VOTE}
    draft = trial.drafts[key]
    assert draft.digest == digest and draft.patch.count("new file mode") == 2
    assert "def transform(data)" in draft.patch and "def factory()" in draft.patch
    assert "tests/test_rsi_vote_count.py" in draft.patch
    assert "registry.call" in draft.patch and "乙 2，甲 1" in draft.patch
    assert not trial.release.steps and not trial.release.pushed
    trial.model.ainvoke.side_effect = None
    assert "已处理" in await confirm(trial, quote=1)
    assert len(trial.drafts) == 1


@pytest.mark.parametrize("result", [
    {"source": VOTE_SOURCE, "tests": "replace"},
    {"source": VOTE_SOURCE, "path": "other"},
    {"source": "invalid syntax!"},
    {"source": "import os\n" + VOTE_SOURCE},
    {"source": "def transform(data):\n    return data.__class__"},
    {"source": "def transform(data):\n    return open('test')"},
    {"source": "@decorate\n" + VOTE_SOURCE},
    {"source": "def transform(data):\n    pass"},
    {"source": VOTE_SOURCE + "\ntransform({})"},
])
async def test_reject_unapproved_code_shape_and_fields(trial, result):
    await feature_request(trial)
    trial.model.ainvoke.side_effect = [json.dumps({"confirm": True}), json.dumps(result)]
    assert "失败" in await confirm(trial, quote=1)
    assert not trial.drafts and not trial.release.steps and not trial.pending


@pytest.mark.parametrize("changes", [
    {"name": "../other"}, {"name": "x;else"}, {"cases": []},
    {"cases": [{"input": {}, "expected": "A"}, {"input": {}, "expected": "B"}]},
    {"target": "other"}, {"description": "[CQ:at,qq=all]"}, {"source": VOTE_SOURCE},
])
async def test_reject_invalid_feature_spec_before_preview(trial, changes):
    await enter(trial, REQUEST, {"feature": {**VOTE, **changes}})
    assert not trial.pending and not trial.inbox.messages


async def test_revised_feature_replaces_prior_confirmation(trial):
    old = await feature_request(trial)
    updated = dict(VOTE, description="只显示获票最多的选项。", cases=[
        {"input": {"votes": ["A", "A", "B"]}, "expected": "A"}])
    await enter(trial, "神奈，改成只要第一名吧", {"revise": 1, "feature": updated}, mid=2)
    assert old not in trial.pending and "已处理" in await confirm(trial, quote=1)
    assert not trial.drafts
    assert "只显示获票最多" in trial.inbox.messages[-1][2]


async def test_concurrent_confirmations_only_author_once(trial):
    key = await feature_request(trial)
    author_calls = []

    async def decide(data, **kwargs):
        if "approved_feature" in json.loads(data):
            author_calls.append(data)
            await asyncio.sleep(0)
            return json.dumps({"source": VOTE_SOURCE})
        return '{"confirm":true}'

    trial.model.ainvoke.side_effect = decide
    await asyncio.gather(confirm(trial, quote=1), confirm(trial, quote=1))
    assert len(author_calls) == 1 and list(trial.drafts) == [key]


async def test_no_draft_retained_on_baseline_change(trial):
    await feature_request(trial)

    async def decide(data, **kwargs):
        if "approved_feature" in json.loads(data):
            trial.release.live = (1, "已变化")
            return json.dumps({"source": VOTE_SOURCE})
        return '{"confirm":true}'

    trial.model.ainvoke.side_effect = decide
    assert "基线" in await confirm(trial, quote=1)
    assert not trial.drafts
