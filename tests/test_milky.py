import asyncio
import os
from pathlib import Path
import secrets
import subprocess
import sys

from nonebot.adapters.onebot.v11 import MessageSegment
from qq_group_chatter.milky import incoming_event, message_id, outgoing_message, translate_api
from qq_group_chatter.services.mentions import render_mentions


def packet(scene="group"):
    return dict(event_type="message_receive", self_id=90, time=100,
                data=dict(message_scene=scene, message_seq=42, peer_id=12, sender_id=23, time=100,
                          group_member=dict(card="group member"), friend=dict(nickname="friend"),
                          segments=[dict(type="mention", data=dict(user_id=90)),
                                    dict(type="reply", data=dict(message_seq=40)),
                                    dict(type="image", data=dict(temp_url="https://example.org/image",
                                                                 sub_type="sticker"))]))


def test_event_conversion():
    from qq_group_chatter.plugins.chat import _context_from_event, _image_attachments_from_event
    event = incoming_event(packet())
    ctx = _context_from_event(event)
    assert ctx.conversation_id == "qq_group:12" and ctx.is_addressed_to_bot
    assert ctx.nickname == "group member"
    assert ctx.reply_to_message_id == str(message_id(40))
    assert _image_attachments_from_event(event)[0].is_sticker
    assert _image_attachments_from_event(event)[0].source_url == "https://example.org/image"
    private = _context_from_event(incoming_event(packet("friend")))
    assert private.conversation_id == "qq_private:23" and private.nickname == "friend"
    own = packet()
    own["data"]["sender_id"] = 90
    assert incoming_event(own) is None
    assert incoming_event({"event_type": "message_sent"}) is None


def test_media():
    image = MessageSegment.image(b"sample")
    image.data["sub_type"] = 1
    wire = outgoing_message([image, MessageSegment.face(13)])
    assert wire[0]["data"]["sub_type"] == "sticker" and wire[0]["data"]["uri"].startswith("base64://")
    assert wire[1]["data"]["face_id"] == "13"


async def test_calls():
    calls = []

    async def call(api, params):
        calls.append((api, params))
        if api == "get_group_member_list":
            return {"members": [{"user_id": 2, "shut_up_end_time": 9}]}
        return {"message_seq": 40}

    sent = await translate_api(call, "send_group_msg", dict(group_id=12, message=render_mentions("[at:2] hi")))
    assert sent["message_id"] == message_id(40)
    assert calls[-1][1]["message"][0] == {"type": "mention", "data": {"user_id": 2}}
    await translate_api(call, "send_private_msg", dict(user_id=2, message="hello"))
    assert calls[-1][0] == "send_private_message"
    roster = await translate_api(call, "get_group_member_list", dict(group_id=12))
    assert roster[0]["shut_up_timestamp"] == 9


async def test_group_tools():
    from types import SimpleNamespace
    from qq_group_chatter.services.group_tools import GroupTools

    async def call(api, params):
        if api == "get_group_member_info":
            return {"member": {"group_id": 12, "user_id": 23, "card": "member"}}
        if api == "get_user_profile":
            return {"level": 8, "bio": "profile"}
        if api == "get_group_announcements":
            return {"announcements": [dict(user_id=23, time=1, announcement_id="a", content="notice")]}
        if api == "get_group_essence_messages":
            return dict(is_end=params["page_index"] == 1, messages=[dict(
                message_seq=params["page_index"], sender_id=23, sender_name="s", message_time=1,
                operator_id=24, operator_name="op", operation_time=2,
                segments=[dict(type="text", data=dict(text="item"))])])
        raise AssertionError(api)

    async def api(action, **params):
        return await translate_api(call, action, params)

    tools = GroupTools(lambda _: SimpleNamespace(call_api=api))
    ctx = SimpleNamespace(conversation_type="group", group_id="12", bot_user_id="90")
    profile = await tools.query("get_group_member_info", ctx, user_id="23", include_profile=True)
    assert profile["long_nick"] == "profile" and profile["qq_level"] == 8
    assert (await tools.query("_get_group_notice", ctx))["items"][0]["message"]["text"] == "notice"
    assert (await tools.query("get_essence_msg_list", ctx))["total"] == 2
    assert (await tools.query("get_group_honor_info", ctx))["error"] == "unsupported_api"


def test_milky_loopback(tmp_path):
    # Run a real NoneBot driver and a fake gateway in an isolated interpreter.
    root = str(Path(__file__).resolve().parents[1])
    env = dict(os.environ, PYTHONPATH=root + os.pathsep + os.getenv("PYTHONPATH", ""))
    proc = subprocess.run([sys.executable, str(Path(__file__).resolve())], cwd=tmp_path,
                          env=env, capture_output=True, timeout=30)
    assert proc.returncode == 0


async def exercise():
    import nonebot
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route, WebSocketRoute
    from qq_group_chatter.agent.harness_bridge import LocalServer
    from qq_group_chatter.milky import MilkyAdapter
    from qq_group_chatter.onebot_local_reply import install_local_reply_handler
    import uvicorn

    key = secrets.token_hex()
    calls = []
    done = asyncio.Event()

    async def api(request):
        assert request.headers["authorization"] == "Bearer " + key
        name = request.path_params["name"]
        body = await request.json()
        calls.append((name, body))
        if name == "get_login_info":
            result = dict(uin=90, nickname="bot")
        else:
            result = dict(message_seq=11, time=100)
            done.set()
        return JSONResponse(dict(status="ok", retcode=0, data=result))

    async def events(ws):
        assert ws.headers["authorization"] == "Bearer " + key and not ws.query_params
        await ws.accept()
        await ws.send_json(packet())
        await ws.receive()

    app = Starlette(routes=[Route("/api/{name}", api, methods=["POST"]), WebSocketRoute("/event", events)])
    server = LocalServer(uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", log_level="error"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(.01)
    os.environ["MILKY_PORT"] = str(server.servers[0].sockets[0].getsockname()[1])
    os.environ["MILKY_ACCESS_TOKEN"] = key
    nonebot.init(driver="~fastapi+~httpx+~websockets", log_level="WARNING")
    driver = nonebot.get_driver()
    driver.register_adapter(MilkyAdapter)
    adapter = nonebot.get_adapter(MilkyAdapter)
    from nonebot.adapters.onebot.v11 import Bot, MessageEvent
    matcher = nonebot.on_message()

    async def lookup(*args):
        return None

    install_local_reply_handler(lookup)

    @matcher.handle()
    async def handle(bot: Bot, event: MessageEvent):
        assert event.to_me
        await bot.send(event, render_mentions("[at:23] hello"))

    try:
        await adapter._start_forward()
        await asyncio.wait_for(done.wait(), 6)
        assert [a for a, _ in calls] == ["get_login_info", "send_group_message"]
        assert calls[1][1]["group_id"] == 12 and calls[1][1]["message"][0]["type"] == "mention"
    finally:
        await adapter._stop()
        server.should_exit = True
        await task


if __name__ == "__main__":
    asyncio.run(exercise())
