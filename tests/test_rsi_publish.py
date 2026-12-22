"""Exercise the real sandbox and git transport with a temporary local bare remote."""
import asyncio
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message, PrivateMessageEvent
from nonebot.adapters.onebot.v11.event import Reply

from qq_group_chatter.agent.tools import ToolRegistry
from qq_group_chatter.models import build_group_conversation_context
from qq_group_chatter.plugins.chat import _handle_message_event
from qq_group_chatter.services.rsi_live import LiveRSI
from qq_group_chatter.services.rsi_publish import BRANCH, GitCatalog, RUNTIME

NOTE = dict(brief="帮大家算最大值和最小值相差多少。", background="便于比较",
            implementation="新增计算逻辑", impact="不改变存储", risks="覆盖空输入，失败回退")
FEATURE = {"name": "span", "description": "计算极差，空数组返回0", "cases": [
    {"input": {"numbers": [6, -4]}, "expected": "10"},
    {"input": {"numbers": []}, "expected": "0"}]}
GOOD = {"source": "def transform(data):\n    xs = data['numbers']\n    return str(max(xs)-min(xs)) if xs else '0'"}
BAD = {"source": "def transform(data):\n    return '0'"}
pytestmark = pytest.mark.skipif(not shutil.which("node") or not
    (RUNTIME.parent / "node_modules/@pydantic/monty").exists(), reason="npm ci in rsi-runtime required")


def fake_bot():
    async def api(name, **params):
        if name == "send_private_msg":
            assert params["user_id"] == 101 and params["auto_escape"]
            return {"message_id": 77}
        if name == "send_group_msg":
            assert params["group_id"] == 123 and params["auto_escape"]
            return {"message_id": 78}
        assert name == "get_status"
        return {"online": True, "good": True}
    return SimpleNamespace(self_id="201", call_api=AsyncMock(side_effect=api), send=AsyncMock())


@pytest.fixture
def live(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "--quiet", str(remote)], check=True)
    bot = fake_bot()
    model = SimpleNamespace(ainvoke=AsyncMock())
    return LiveRSI(101, model, tmp_path / "deploy", shutil.which("node"),
                   provider=lambda _: bot, git=GitCatalog(str(remote)))


async def submit(live):
    registry = ToolRegistry()
    for tool in live.tools():
        registry.register(tool)
    ctx = build_group_conversation_context(group_id=123, bot_user_id=201, user_id=303,
          message_id=1, timestamp=1, nickname="member")
    result = await registry.call("rsi_propose", {"feature": FEATURE, "presentation": NOTE}, context=ctx)
    assert "私聊送达" in result["result"]
    assert "rsi_confirm" not in registry.tools
    return registry


async def reply(live, uid=101, text="按这版做吧"):
    event = PrivateMessageEvent(time=1, self_id=201, user_id=uid, message_id=2, post_type="message",
                message_type="private", sub_type="friend", original_message=Message(text),
                message=Message(text), raw_message=text, font=0, sender={"nickname": "owner"},
                reply=Reply(time=1, message_id=77, real_id=77, message_type="private",
                            sender={"user_id": 201}, message=Message("ignored")))
    bot = live.provider("201")
    await _handle_message_event(bot, event, SimpleNamespace(live_rsi=live, handle_message=AsyncMock(return_value=None)))
    return bot.send.await_args.args[-1] if bot.send.await_count else None


def head(live):
    return json.loads(subprocess.check_output(["git", "--git-dir", live.publisher.git.remote,
                                               "show", BRANCH + ":tools.json"]))


async def test_publish_repair_reload_and_update_rollback(live):
    registry = await submit(live)
    assert not await reply(live, uid=333)
    live.model.ainvoke.assert_not_awaited()
    live.model.ainvoke.side_effect = map(json.dumps, [{}, {"confirm": True}, BAD, GOOD])
    assert not await reply(live, text="先别改")
    assert "已通过" in await reply(live)
    assert "mismatch" in live.model.ainvoke.await_args.args[0]
    assert set(head(live)) == {"span"}
    assert await registry.call("rsi_run", {"name": "span", "data": {"numbers": [5, 23, -6]}}) == {"result": "29"}
    restart = LiveRSI(101, live.model, live.publisher.path.parent, shutil.which("node"),
                      provider=live.provider, git=live.publisher.git)
    assert restart.publisher.catalog == head(live)
    old = head(live)
    restart.publisher.health = AsyncMock(return_value=False)
    await submit(restart)
    restart.model.ainvoke.side_effect = map(json.dumps, [{"confirm": True},
        {"source": GOOD["source"].replace("max(xs)-min(xs)", "abs(min(xs)-max(xs))")}])
    assert "回退" in await reply(restart)
    assert head(live) == restart.publisher.catalog == old
    assert not restart.publisher.blocked


async def test_failing_tests_never_push(live):
    await submit(live)
    live.model.ainvoke.side_effect = map(json.dumps, [{"confirm": True}, BAD, BAD, BAD])
    assert "未推送" in await reply(live)
    assert not live.publisher.path.exists()
    assert live.model.ainvoke.await_count == 4
    assert not subprocess.check_output(["git", "--git-dir", live.publisher.git.remote, "branch"])


async def test_failed_push_preserves_catalog(live, monkeypatch):
    await submit(live)
    live.model.ainvoke.side_effect = map(json.dumps, [{"confirm": True}, GOOD])
    monkeypatch.setattr(live.publisher.git, "push", lambda *_: 1 / 0)
    assert "推送未确认" in await reply(live)
    assert live.publisher.blocked and not live.publisher.catalog


async def test_stale_revision_refused(live):
    await submit(live)
    live.publisher.revision = "changed"
    live.model.ainvoke.return_value = '{"confirm":true}'
    assert "基线" in await reply(live)
    assert live.model.ainvoke.await_count == 1


async def test_sandbox_no_host_files(live):
    from qq_group_chatter.services.rsi_publish import VerificationError
    with pytest.raises(VerificationError):
        await live.publisher.sandbox.run("def transform(data):\n    return open('run.mjs').read()", [{}])


@pytest.mark.parametrize("enabled,admin,active", [
    ("false", "101", False), ("true", "0", False), ("true", "101", True)])
def test_real_application_wiring(tmp_path, monkeypatch, enabled, admin, active):
    from qq_group_chatter.app import create_default_application, NoopMem0Client
    monkeypatch.chdir(tmp_path)
    for key, value in {"MEM0_DIR": str(tmp_path), "WEB_SEARCH_ENABLED": "false",
                       "STICKERS_ENABLED": "false", "RSI_ENABLED": enabled, "RSI_ADMIN_QQ": admin,
                       "RSI_NODE": shutil.which("node")}.items():
        monkeypatch.setenv(key, value)
    app = create_default_application(chat_llm=AsyncMock(), planner_llm=AsyncMock(),
                                     mem0_client=NoopMem0Client())
    assert hasattr(app.orchestrator, "live_rsi") == active
    assert ("rsi_propose" in app.tools.tools) == active
    assert ("rsi_run" in app.tools.tools) == active
    assert "rsi_confirm" not in app.tools.tools
