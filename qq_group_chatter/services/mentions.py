"""QQ inline mentions shared by live and scheduled replies."""
import asyncio
import re

from qq_group_chatter.observability import record_error

AT = re.compile(r"\[at:([^\]\n]*)\]", re.IGNORECASE)


async def mention_error(bot, context, content):
    targets = AT.findall(content)
    if not targets:
        return None
    if context.conversation_type != "group" or not context.group_id:
        return "只能在群里@群友哦。"
    if any(not re.fullmatch(r"[1-9][0-9]{0,19}", uid) or uid == context.bot_user_id for uid in targets):
        return "没法这样@，你想喊哪位群友？"
    # The sender is already identified by this group's event.
    if set(targets) == {context.user_id}:
        return None
    try:
        members = await asyncio.wait_for(
            bot.call_api("get_group_member_list", group_id=int(context.group_id)), timeout=5)
        if set(targets).issubset({str(member["user_id"]) for member in members}):
            return None
    except Exception as exc:
        record_error("mention_lookup", exc)
        return "暂时查不到群成员，这次没能@到。"
    return "没在本群找到要喊的人，你能再确认一下吗？"


def mention_text(content):
    return AT.sub(r"[提及用户 QQ:\1]", content)


def render_mentions(paragraph):
    from nonebot.adapters.onebot.v11 import Message, MessageSegment

    message = Message()
    start = 0
    for match in AT.finditer(paragraph):
        if match.start() > start:
            message.append(MessageSegment.text(paragraph[start:match.start()]))
        message.append(MessageSegment.at(match[1]))
        start = match.end()
    if start < len(paragraph):
        message.append(MessageSegment.text(paragraph[start:]))
    return message
