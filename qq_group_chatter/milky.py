"""Translate the Milky wire protocol at the boundary of the existing QQ plugin."""
from __future__ import annotations

import asyncio
import json

from nonebot.adapters.milky import Adapter
from nonebot.adapters.milky.config import ClientInfo
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message, MessageSegment, PrivateMessageEvent
from nonebot.drivers import Request

from qq_group_chatter.agent.tools import setting
from qq_group_chatter.observability import log_event, record_error


def message_id(seq):
    # Milky sequences are scoped by peer. Avoid collisions with old OneBot IDs.
    return (1 << 64) + int(seq)


def incoming_segment(segment):
    kind, data = segment["type"], segment.get("data") or {}
    if kind == "mention":
        return MessageSegment.at(data["user_id"])
    if kind == "mention_all":
        return MessageSegment.at("all")
    if kind == "reply":
        return MessageSegment.reply(message_id(data["message_seq"]))
    if kind == "face":
        return MessageSegment.face(data["face_id"])
    if kind == "image":
        return MessageSegment("image", dict(url=data.get("temp_url"), file=data.get("resource_id"),
                                            sub_type=int(data.get("sub_type") == "sticker")))
    return MessageSegment(kind, data)


def incoming_event(packet):
    if packet.get("event_type") != "message_receive":
        return None
    data = packet["data"]
    scene = data["message_scene"]
    if scene not in ("group", "friend", "temp") or int(data["sender_id"]) == int(packet["self_id"]):
        return None
    group = scene == "group"
    sender = (data.get("group_member") if group else data.get("friend")) or {}
    msg = Message([incoming_segment(s) for s in data["segments"]])
    event = GroupMessageEvent if group else PrivateMessageEvent
    return event(time=data["time"], self_id=packet["self_id"], post_type="message",
                 message_type="group" if group else "private",
                 sub_type="normal" if group else ("friend" if scene == "friend" else "group"),
                 user_id=data["sender_id"], message_id=message_id(data["message_seq"]),
                 message=msg, original_message=msg.copy(), raw_message="", font=0,
                 sender=dict(user_id=data["sender_id"], nickname=sender.get("nickname"),
                             card=sender.get("card")),
                 **({"group_id": data["peer_id"]} if group else {}))


def outgoing_message(message):
    if isinstance(message, str):
        message = [MessageSegment.text(message)]
    if isinstance(message, (dict, MessageSegment)):
        message = [message]
    result = []
    for segment in message:
        if isinstance(segment, dict):
            kind, data = segment["type"], segment["data"]
        else:
            kind, data = segment.type, segment.data
        if kind == "text":
            payload = {"text": data["text"]}
        elif kind == "at":
            kind, payload = "mention", {"user_id": int(data["qq"])}
        elif kind == "face":
            payload = {"face_id": str(data["id"]), "is_large": False}
        elif kind == "image" and str(data.get("file")).startswith("base64://"):
            payload = {"uri": data["file"], "sub_type": "sticker" if str(data.get("sub_type")) == "1" else "normal"}
        else:
            raise ValueError("Unsupported QQ message segment")
        result.append({"type": kind, "data": payload})
    return result


def member(data):
    result = dict(data)
    if "shut_up_end_time" in data:
        result["shut_up_timestamp"] = data["shut_up_end_time"] or 0
    return result


async def translate_api(call, action, params):
    if action in ("send_msg", "send_group_msg", "send_private_msg"):
        group = action == "send_group_msg" or (action == "send_msg" and params.get("message_type") == "group")
        key = "group_id" if group else "user_id"
        response = await call("send_group_message" if group else "send_private_message",
                              {key: int(params[key]), "message": outgoing_message(params["message"])})
        return {"message_id": message_id(response["message_seq"])}
    if action == "get_group_info":
        return (await call(action, params))["group"]
    if action == "get_group_member_list":
        return [member(m) for m in (await call(action, params))["members"]]
    if action == "get_group_member_info":
        return member((await call(action, params))["member"])
    if action == "get_stranger_info":
        profile = await call("get_user_profile", {"user_id": params["user_id"]})
        return {**profile, "user_id": params["user_id"], "long_nick": profile.get("bio"),
                "qqLevel": profile.get("level")}
    if action == "_get_group_notice":
        announcements = (await call("get_group_announcements", params))["announcements"]
        return [dict(sender_id=a["user_id"], publish_time=a["time"], notice_id=a["announcement_id"],
                     message={"text": a["content"]}) for a in announcements]
    if action == "get_essence_msg_list":
        items, page = [], 0
        while True:
            response = await call("get_group_essence_messages", dict(params, page_index=page, page_size=20))
            for m in response["messages"]:
                items.append(dict(message_id=message_id(m["message_seq"]), sender_id=m["sender_id"],
                    sender_nick=m["sender_name"], sender_time=m["message_time"], operator_id=m["operator_id"],
                    operator_nick=m["operator_name"], operator_time=m["operation_time"], content=m["segments"]))
            if response["is_end"] or not response["messages"]:
                return items
            page += 1
    raise NotImplementedError("API unavailable on Milky")


class MilkyAdapter(Adapter):
    """Reuse the Milky HTTP client and lifecycle, keeping the local OneBot event contract."""

    def _setup(self):
        port = int(setting("MILKY_PORT", "3010"))
        token = setting("MILKY_ACCESS_TOKEN", "")
        if not token or not 1 <= port <= 65535:
            raise ValueError("Milky needs a valid port and MILKY_ACCESS_TOKEN")
        self.client = ClientInfo(host="127.0.0.1", port=port, access_token=token)
        self.milky_config.milky_clients = [self.client]
        self.milky_config.milky_webhook = None
        super()._setup()

    async def _call_api(self, bot, api, **data):
        async def call(action, params):
            return await self.call_http(self.client, action, params)

        if self.bots.get(bot.self_id) is not bot:
            raise ConnectionError("Milky disconnected")
        return await translate_api(call, api, data)

    async def _dispatch(self, bot, event):
        try:
            await bot.handle_event(event)
        except Exception as exc:
            record_error("milky_dispatch", exc)

    async def ws_connect(self, client: ClientInfo):
        # Never include a token in the URL or raw event payloads in reconnect logs.
        headers = {"Authorization": f"Bearer {client.access_token}"} if client.access_token else {}
        request = Request("GET", f"ws://{client.host}:{client.port}/event", headers=headers, timeout=30)
        while True:
            try:
                async with self.websocket(request) as ws:
                    info = await self.call_http(client, "get_login_info")
                    uid = int(info["uin"])
                    if uid <= 0:
                        raise ConnectionError("Milky offline")
                    bot = Bot(self, str(uid))
                    self.bot_connect(bot)
                    try:
                        while True:
                            raw = await ws.receive()
                            try:
                                packet = json.loads(raw)
                                if int(packet["self_id"]) != uid:
                                    continue
                                if packet["event_type"] == "bot_offline":
                                    log_event("milky_offline")
                                    break
                                event = incoming_event(packet)
                            except (KeyError, ValueError, TypeError, AttributeError) as exc:
                                record_error("milky_event", exc)
                                continue
                            if event is not None:
                                task = asyncio.create_task(self._dispatch(bot, event))
                                self.tasks.add(task)
                                task.add_done_callback(self.tasks.discard)
                    finally:
                        self.bot_disconnect(bot)
            except Exception as exc:
                record_error("milky_connection", exc)
            await asyncio.sleep(3)
