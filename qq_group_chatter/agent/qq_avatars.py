"""Load QQ avatars into the current turn's existing picture preview and delivery pool."""
from __future__ import annotations

import asyncio
import re

from . import web_pictures


def fetch_avatar(target, number):
    host = "p.qlogo.cn" if target == "group" else "q1.qlogo.cn"
    for size in (640, 100):
        url = (f"https://{host}/gh/{number}/{number}/{size}" if target == "group"
               else f"https://{host}/g?b=qq&nk={number}&s={size}")
        try:
            _, _, data = web_pictures.get_public(url)
            return data, web_pictures.preview(data), host
        except Exception:
            continue
    return None


class AvatarViewer:
    def __init__(self, pictures, registry):
        self.pictures = pictures
        self.registry = registry

    async def view(self, target, user_id=None, query=None):
        ctx = self.pictures.owner.context
        if target in ("group", "member") and (ctx.conversation_type != "group" or not ctx.group_id):
            return {"error": "group_only"}
        if target == "member":
            if bool(user_id) == bool(query):
                return {"error": "choose_one_member"}
            if query:
                page = await self.registry.call("group_search_members", {"query": query.strip()}, context=ctx)
                if "error" in page:
                    return page
                if page.get("total") != 1:
                    return {"error": "ambiguous_member" if page.get("total") else "member_not_found",
                            "message": "请确认具体成员或让对方@一下。"}
                user_id = str(page["items"][0]["user_id"])
            member = await self.registry.call("group_member_info", {"user_id": user_id}, context=ctx)
            if str(member.get("user_id")) != user_id:
                return {"error": "member_not_confirmed"}
            number, label = user_id, "本群成员头像"
        else:
            if user_id is not None or query is not None:
                return {"error": "unexpected_member"}
            number, label = {"group": (ctx.group_id, "本群群头像"), "bot": (ctx.bot_user_id, "神奈自己的头像"),
                             "sender": (ctx.user_id, "当前发言者头像")}[target]
        if not re.fullmatch(r"[1-9][0-9]{0,19}", str(number)):
            return {"error": "identity_unavailable"}
        loaded = await asyncio.to_thread(fetch_avatar, target, number)
        if not loaded:
            return {"error": "avatar_unavailable", "message": "暂时没取到头像，不能凭空描述。"}
        result = self.pictures.attach(*loaded, label=label)
        return {**result, "target": target} if result else {"error": "picture_budget_exhausted"}
