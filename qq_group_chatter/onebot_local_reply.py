"""Replace OneBot's implicit get_msg lookup with local-only reply handling."""
from importlib import import_module


def install_local_reply_handler(lookup):
    # The adapter hardcodes its Bot class and exposes no reply lookup hook.
    # Replace only this preprocessing function; keep all other adapter behavior.
    module = import_module("nonebot.adapters.onebot.v11.bot")

    async def check_reply(bot, event):
        reply = getattr(event, "reply", None)
        sender = getattr(reply, "sender", None)
        if sender and str(sender.user_id) == str(event.self_id):
            event.to_me = True
        for segment in event.message:
            if segment.type != "reply":
                continue
            message_id = str(segment.data.get("id", ""))
            conversation_id = (f"qq_group:{event.group_id}" if event.message_type == "group"
                               else f"qq_private:{event.user_id}")
            message = await lookup(conversation_id, message_id)
            if message is not None and message.user_id == str(event.self_id):
                event.to_me = True
            # Leave reply segments intact for the project's parser. Never get_msg.

    module._check_reply = check_reply
