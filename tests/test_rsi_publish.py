"""Shared OneBot fixtures for the unified RSI workflow."""
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message, PrivateMessageEvent
from nonebot.adapters.onebot.v11.event import Reply

from qq_group_chatter.plugins.chat import _handle_message_event
from qq_group_chatter.services.rsi import RSI

NOTE = dict(brief="帮大家算最大值和最小值相差多少。", background="便于比较",
            implementation="新增计算逻辑", impact="不改变存储", risks="覆盖空输入，失败回退")
FEATURE = {"name": "极差", "description": "增加计算极差工具，空数组返回0", "acceptance": ["输入 1、3 输出 2"]}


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
    service = RSI(101, model, tmp_path / "deploy", provider=lambda _: bot,
                  logs=tmp_path, trace=tmp_path / "trace.db")
    service.remote = str(remote)
    return service


async def reply(live, uid=101, text="按这版做吧"):
    event = PrivateMessageEvent(time=1, self_id=201, user_id=uid, message_id=2, post_type="message",
                message_type="private", sub_type="friend", original_message=Message(text),
                message=Message(text), raw_message=text, font=0, sender={"nickname": "owner"},
                reply=Reply(time=1, message_id=77, real_id=77, message_type="private",
                            sender={"user_id": 201}, message=Message("ignored")))
    bot = live.provider("201")
    await _handle_message_event(bot, event, SimpleNamespace(live_rsi=live, handle_message=AsyncMock(return_value=None)))
    return bot.send.await_args.args[-1] if bot.send.await_count else None
