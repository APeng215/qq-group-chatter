"""Shared OneBot paragraph, mention and media delivery for live and timed turns."""
import asyncio
from dataclasses import replace
import re
from time import perf_counter

from qq_group_chatter.observability import conversation_log_fields, hash_identifier, log_event, record_error
from qq_group_chatter.services.mentions import AT, mention_text, render_mentions


_locks = {}


def reply_lock(bot_id, conversation_id):
    return _locks.setdefault((bot_id, conversation_id), asyncio.Lock())


def receipt_fields(context, result):
    return dict(**conversation_log_fields(context), sent_id_hash=hash_identifier(_message_id(result)))


def _message_id(result):
    value = result.get("message_id") if isinstance(result, dict) else getattr(result, "message_id", None)
    return (str(value).strip() or None) if value is not None else None


async def send_parts(reply, orchestrator, send, *, on_media_error=None):
    paragraphs = [part.strip() for part in re.split(r"\r?\n[ \t]*\r?\n(?:[ \t]*\r?\n)*", reply.content) if part.strip()]
    # Only persist each part after its own send succeeds.
    send_result = None
    sent_text = ""
    try:
        for index, paragraph in enumerate(paragraphs):
            if index:
                await asyncio.sleep(1)
            targets = list(dict.fromkeys(AT.findall(paragraph)))
            message = render_mentions(paragraph) if targets else paragraph
            send_start = perf_counter()
            send_result = await send(message)
            log_event("reply_part_sent", part=index + 1, mentions=len(targets),
                      duration_ms=(perf_counter()-send_start)*1000,
                      **receipt_fields(reply.context, send_result))
            if hasattr(orchestrator, "record_sent_message"):
                await orchestrator.record_sent_message(context=reply.context, content=mention_text(paragraph),
                    **({"mentioned_user_ids": targets} if targets else {}),
                    message_id=_message_id(send_result))
        if reply.sticker:
            from nonebot.adapters.onebot.v11 import MessageSegment
            if paragraphs:
                await asyncio.sleep(1)
            sent = []
            from qq_group_chatter.models import WebPicture
            failed_photos = 0
            for load in reply.sticker.pictures:
                photo = isinstance(load, WebPicture)
                try:
                    image = MessageSegment.image(await asyncio.to_thread(load))
                    if not photo:
                        image.data["sub_type"] = 1
                    send_result = await send(image)
                except Exception as exc:
                    if on_media_error:
                        on_media_error()
                    failed_photos += int(photo)
                    record_error("image_send" if photo else "sticker_send", exc)
                    continue
                log_event("image_sent" if photo else "sticker_sent", index=len(sent)+1,
                          **receipt_fields(reply.context, send_result))
                sent.append("[图片]" if photo else "[表情包]")
                await orchestrator.record_sent_message(context=reply.context, content=sent[-1],
                    message_id=_message_id(send_result))
            if failed_photos or (not sent and not paragraphs):
                sent.append(f"有{failed_photos}张图片没发出去。" if failed_photos else reply.sticker.fallback)
                send_result = await send(sent[-1])
                log_event("reply_part_sent", part=len(paragraphs)+1, **receipt_fields(reply.context, send_result))
                await orchestrator.record_sent_message(context=reply.context, content=sent[-1],
                    message_id=_message_id(send_result))
            sent_text = "\n".join(sent)
            reply = replace(reply, sticker=None, content="\n".join(filter(None, [reply.content, sent_text])))
    except Exception as exc:
        record_error("send_reply", exc)
        raise
    log_event("reply_sent", paragraphs=len(paragraphs), sticker=sent_text.startswith("[表情包]"))
    if AT.search(reply.content):
        reply = replace(reply, content=mention_text(reply.content))

    return reply, send_result
