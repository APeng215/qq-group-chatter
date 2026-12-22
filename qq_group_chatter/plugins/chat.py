from __future__ import annotations

import asyncio
import re
from contextlib import nullcontext
from dataclasses import replace
from time import time, perf_counter
from uuid import uuid4
from qq_group_chatter.services.mentions import AT, mention_error, mention_text, render_mentions
from qq_group_chatter.services.group_keywords import KEYWORD_ENABLED as CHAT_KEYWORD_TRIGGER_ENABLED, group_keywords
from qq_group_chatter.models import PendingAssistantReply, ImageAttachment, QuotedMessage
from qq_group_chatter.observability import case_context, conversation_log_fields, hash_identifier, log_event, record_error
from qq_group_chatter.orchestrator import ChatOrchestrator


try:
    from nonebot import get_driver, on_message
    from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageEvent, PrivateMessageEvent
except Exception:  # pragma: no cover - lets service tests run without adapter setup
    get_driver = None
    on_message = None
    Bot = object
    MessageEvent = object
    GroupMessageEvent = object
    PrivateMessageEvent = object


orchestrator: ChatOrchestrator | None = None


def setup_orchestrator(instance: ChatOrchestrator) -> None:
    global orchestrator
    orchestrator = instance


if on_message is not None:
    matcher = on_message(priority=50, block=False)

    @matcher.handle()
    async def handle_nonebot_message(bot: Bot, event: MessageEvent) -> None:
        if orchestrator is None:
            return
        await _handle_message_event(bot, event, orchestrator)


async def _handle_message_event(bot: Bot, event: MessageEvent, orchestrator: ChatOrchestrator,
                                *, rsi=None) -> None:
    text = _message_text_from_event(event)
    if not should_record_message(event, text):
        return
    live = getattr(orchestrator, "live_rsi", None)
    if (live and isinstance(event, (PrivateMessageEvent, GroupMessageEvent))
            and should_reply_to_message(event) and await live.handle_confirmation(bot, event, text)):
        return
    # Only offline replay passes an RSI instance. Reuse normal wake-up checks.
    if rsi is not None and rsi.active and should_reply_to_message(event):
        if (event.self_id == int(bot.self_id)
                and isinstance(event, (GroupMessageEvent, PrivateMessageEvent))
                and all(segment.type in {"text", "reply", "at"} for segment in event.original_message)):
            if isinstance(event, GroupMessageEvent) and event.message_type == "group":
                answer = await rsi.request(event, text)
                if answer:
                    await bot.send(event, answer)
                    return
            elif (isinstance(event, PrivateMessageEvent) and event.message_type == "private"
                  and not hasattr(event, "group_id") and event.user_id == rsi.admin_id
                  and event.sub_type == "friend"):
                if await rsi.private(bot, event, text):
                    return
    context = _context_from_event(event)
    if context is None:
        return
    context = replace(context, round_id=uuid4().hex)
    with case_context(**conversation_log_fields(context)):
        start = perf_counter()
        try:
            await _route_message(bot, event, context, text, orchestrator)
        except Exception as exc:
            log_event("message_finished", result="error", error_type=type(exc).__name__,
                      duration_ms=round((perf_counter() - start) * 1000, 2))
            raise
        log_event("message_finished", result="ok", duration_ms=round((perf_counter() - start) * 1000, 2))


_reply_locks = {}


async def _route_message(bot, event, context, text, orchestrator):
    if hasattr(orchestrator, "resolve_context"):
        context = await orchestrator.resolve_context(context)
    repeat = getattr(orchestrator, "group_repeat", None) if context.conversation_type == "group" else None
    addressed = should_reply_to_message(event) or context.is_addressed_to_bot
    log_event("message_route", route="chat" if addressed else "observe", keyword=bool(context.wake_keyword),
              quoted=bool(context.reply_to_message_id), mentions=len(context.mentioned_user_ids),
              images=len(_image_attachments_from_event(event)))
    if addressed:
        if repeat:
            repeat.reset(context)
        key = (context.bot_user_id, context.conversation_id)
        queued = perf_counter()
        async with _reply_locks.setdefault(key, asyncio.Lock()):
            log_event("reply_lock", duration_ms=round((perf_counter()-queued)*1000, 2))
            await _handle_regular_chat(bot, event, context, text, orchestrator)
        return

    attachments = _image_attachments_from_event(event)
    chain = repeat.chain(context) if repeat else None
    # Keep arrival order even when one of the messages has to download an image.
    async with chain.lock if chain else nullcontext():
        recorded = await orchestrator.record_user_message(context=context, user_message=text,
            **({"attachments": attachments} if attachments else {}))
        if not chain or not recorded:
            return
        segments = getattr(event, "original_message", None) or getattr(event, "message", None) or []
        try:
            message = repeat.match(chain, context, segments, recorded.attachments)
        except Exception as exc:
            repeat.reset(context)
            record_error("group_repeat_prepare", exc)
            return
    if message is not None:
        try:
            result = await bot.send(event, message)
        except Exception as exc:
            record_error("group_repeat_send", exc)
            return
        log_event("repeat_sent")
        await orchestrator.record_sent_message(context=context, content=text,
            message_id=_optional_event_text(_segment_value(result, "message_id")))


def _context_from_event(event) -> ConversationContext | None:
    from qq_group_chatter.models import (
        build_group_conversation_context,
        build_private_conversation_context,
    )

    timestamp = float(getattr(event, "time", time()))
    message_id = str(getattr(event, "message_id", ""))
    reply_to_message_id = _reply_to_message_id_from_event(event)
    user_id = str(getattr(event, "user_id", ""))
    bot_user_id = _optional_event_text(getattr(event, "self_id", None))
    sender = getattr(event, "sender", None)
    nickname = _sender_text(sender, "nickname")

    if GroupMessageEvent is not object and isinstance(event, GroupMessageEvent):
        display_name = _sender_text(sender, "card") or nickname
        return _enrich_context(build_group_conversation_context(
            group_id=getattr(event, "group_id"),
            user_id=user_id,
            message_id=message_id,
            nickname=display_name,
            timestamp=timestamp,
            is_addressed_to_bot=_is_addressed_to_bot(event),
            reply_to_message_id=reply_to_message_id,
            bot_user_id=bot_user_id,
            bot_nickname="神奈",
        ), event)
    if PrivateMessageEvent is not object and isinstance(event, PrivateMessageEvent):
        return _enrich_context(build_private_conversation_context(
            user_id=user_id,
            message_id=message_id,
            nickname=nickname,
            timestamp=timestamp,
            is_addressed_to_bot=True,
            reply_to_message_id=reply_to_message_id,
            bot_user_id=bot_user_id,
            bot_nickname="神奈",
        ), event)
    return None


def _enrich_context(context, event):
    mentions = []
    for segment in getattr(event, "original_message", None) or getattr(event, "message", None) or []:
        if _segment_value(segment, "type") == "at":
            uid = str(_segment_value(_segment_value(segment, "data") or {}, "qq") or "")
            if uid.isdecimal() and uid not in mentions:
                mentions.append(uid)
    reply = getattr(event, "reply", None)
    quote = None
    if reply is not None and context.reply_to_message_id:
        message = _segment_value(reply, "message")
        sender = _segment_value(reply, "sender")
        if message is not None:
            quote = QuotedMessage(context.reply_to_message_id, _segments_text(message),
                _optional_event_text(_segment_value(sender, "user_id")),
                _optional_event_text(_segment_value(sender, "card") or _segment_value(sender, "nickname")))
    if context.conversation_type == "group" and CHAT_KEYWORD_TRIGGER_ENABLED:
        text, word = _keyword_match(event)
        if word and word != "卫戍集结":
            bare = text.strip(" ，。！？、,.!?~～…") == word.strip(" ，。！？、,.!?~～…")
            context = replace(context, wake_keyword=word, keyword_only=bare)
    return replace(context, mentioned_user_ids=mentions, quoted_message=quote)


def _optional_event_text(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _sender_text(sender, field: str) -> str | None:
    if sender is None:
        return None
    value = getattr(sender, field, None)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _message_text_from_event(event) -> str:
    segments = getattr(event, "original_message", None) or getattr(event, "message", None)
    if segments is None:
        text = str(event.get_plaintext()).strip()
        return text or _bare_mention_text(event)

    text = _segments_text(segments, bot_user_id=str(getattr(event, "self_id", "")))
    if text:
        return text
    if _reply_to_message_id_from_event(event):
        return "[引用了一条消息，未附文字]"
    return _bare_mention_text(event)


def _segments_text(segments, *, bot_user_id=None) -> str:
    parts: list[str] = []
    for segment in segments:
        segment_type = _segment_value(segment, "type")
        data = _segment_value(segment, "data") or {}
        if segment_type == "text":
            text = _segment_value(data, "text")
            if text is not None and str(text).strip():
                parts.append(str(text).strip())
        elif segment_type == "image":
            parts.append("[图片]")
        elif segment_type == "at":
            uid = str(_segment_value(data, "qq") or "")
            if uid == bot_user_id:
                continue
            if uid == "all":
                parts.append("[提及全体成员]")
            elif uid.isdecimal():
                parts.append(f"[提及用户 QQ:{uid}]")
        elif segment_type == "reply":
            continue
        else:
            kind = {"record": "语音", "video": "视频", "file": "文件", "forward": "合并转发",
                    "json": "卡片", "xml": "卡片", "face": "QQ表情"}.get(segment_type, "非文字消息")
            parts.append(f"[{kind}：内容未读取]")
    return " ".join(parts).strip()


def _keyword_match(event):
    segments = getattr(event, "original_message", None) or getattr(event, "message", None) or []
    text = "".join(str(_segment_value(_segment_value(s, "data") or {}, "text") or "")
                   for s in segments if _segment_value(s, "type") == "text").strip()
    if "卫戍集结" in text:
        return text, "卫戍集结"
    try:
        words = group_keywords.words(getattr(event, "self_id", None), getattr(event, "group_id", None))
    except (OSError, ValueError) as exc:
        record_error("group_keywords_read", exc)
        words = []
    return text, max((w for w in words if w in text), key=len, default=None)


def _is_addressed_to_bot(event) -> bool:
    original = getattr(event, "original_message", None)
    original_text, keyword = _keyword_match(event)
    if keyword == "卫戍集结":
        return True
    if keyword and CHAT_KEYWORD_TRIGGER_ENABLED:
        return True
    if bool(getattr(event, "to_me", False)):
        if not keyword and "神奈" not in original_text:
            return True
        # Nickname preprocessing also sets to_me. Recover actual mentions
        # from the original event and actual replies from normalized reply.
        reply = getattr(event, "reply", None)
        sender = _segment_value(reply, "sender") if reply is not None else None
        if sender and str(_segment_value(sender, "user_id")) == str(getattr(event, "self_id", "")):
            return True
    self_id = _optional_event_text(getattr(event, "self_id", None))
    if self_id is None:
        return False
    # The adapter may leave a mention in the middle of the message without
    # setting to_me; inspect every segment, but never treat @all as a bot mention.
    for segment in (list(getattr(event, "message", None) or []) + list(original or [])):
        if _segment_value(segment, "type") != "at":
            continue
        data = _segment_value(segment, "data") or {}
        target = _optional_event_text(_segment_value(data, "qq"))
        if target != "all" and target == self_id:
            return True
    return False


def _bare_mention_text(event) -> str:
    # OneBot can strip the leading bot mention before our handler sees it.
    # Preserve the action as text so the orchestrator does not drop it as empty.
    if getattr(event, "message_type", None) == "group" and _is_addressed_to_bot(event):
        return "[用户仅提及了神奈，未附文字]"
    return ""


def _reply_to_message_id_from_event(event) -> str | None:
    # OneBot preprocessing extracts the reply and removes its message segment.
    reply = getattr(event, "reply", None)
    if reply is not None:
        message_id = _optional_event_text(_segment_value(reply, "message_id"))
        if message_id is not None:
            return message_id
    segments = getattr(event, "message", None)
    if segments is None:
        return None
    for segment in segments:
        if _segment_value(segment, "type") != "reply":
            continue
        data = _segment_value(segment, "data") or {}
        message_id = _segment_value(data, "id")
        if message_id is None:
            continue
        text = str(message_id).strip()
        if text:
            return text
    return None


def _image_attachments_from_event(event) -> list[ImageAttachment]:
    attachments = []
    for segment in getattr(event, "message", None) or []:
        if _segment_value(segment, "type") == "image":
            data = _segment_value(segment, "data") or {}
            attachments.append(ImageAttachment(
                position=len(attachments) + 1,
                source_url=_optional_event_text(_segment_value(data, "url")),
                file=_optional_event_text(_segment_value(data, "file")),
                is_sticker=str(_segment_value(data, "sub_type")) == "1",
            ))
    return attachments


def _segment_value(segment, field: str):
    if isinstance(segment, dict):
        return segment.get(field)
    return getattr(segment, field, None)


def should_handle_message(event, text: str) -> bool:
    return should_record_message(event, text) and should_reply_to_message(event)


def should_record_message(event, text: str) -> bool:
    if not text.strip():
        return False

    user_id = str(getattr(event, "user_id", ""))
    self_id = str(getattr(event, "self_id", ""))
    if self_id and user_id == self_id:
        return False

    return True


def should_reply_to_message(event) -> bool:
    message_type = getattr(event, "message_type", None)
    if message_type == "group" and not _is_addressed_to_bot(event):
        return False

    return True


async def _send_reply_and_record(
    bot,
    event,
    reply: PendingAssistantReply,
    orchestrator: ChatOrchestrator,
) -> None:
    error = await mention_error(bot, reply.context, reply.content)
    if error:
        reply = replace(reply, content=error, sticker=None)
    paragraphs = [part.strip() for part in re.split(r"\r?\n[ \t]*\r?\n(?:[ \t]*\r?\n)*", reply.content) if part.strip()]
    # Record the complete reply once, only after all paragraphs were sent.
    send_result = None
    sent_text = ""
    try:
        for index, paragraph in enumerate(paragraphs):
            if index:
                await asyncio.sleep(1)
            targets = list(dict.fromkeys(AT.findall(paragraph)))
            message = render_mentions(paragraph) if targets else paragraph
            send_start = perf_counter()
            send_result = await bot.send(event, message)
            log_event("reply_part_sent", part=index + 1, mentions=len(targets),
                      duration_ms=(perf_counter()-send_start)*1000,
                      sent_id_hash=hash_identifier(_segment_value(send_result, "message_id")))
            if hasattr(orchestrator, "record_sent_message"):
                await orchestrator.record_sent_message(context=reply.context, content=mention_text(paragraph),
                    **({"mentioned_user_ids": targets} if targets else {}),
                    message_id=_optional_event_text(_segment_value(send_result, "message_id")))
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
                    image = MessageSegment.image(load())
                    if not photo:
                        image.data["sub_type"] = 1
                    send_result = await bot.send(event, image)
                except Exception as exc:
                    failed_photos += int(photo)
                    record_error("image_send" if photo else "sticker_send", exc)
                    continue
                log_event("image_sent" if photo else "sticker_sent", index=len(sent)+1)
                sent.append("[图片]" if photo else "[表情包]")
                await orchestrator.record_sent_message(context=reply.context, content=sent[-1],
                    message_id=_optional_event_text(_segment_value(send_result, "message_id")))
            if failed_photos or (not sent and not paragraphs):
                sent.append(f"有{failed_photos}张图片没发出去。" if failed_photos else reply.sticker.fallback)
                send_result = await bot.send(event, sent[-1])
                await orchestrator.record_sent_message(context=reply.context, content=sent[-1],
                    message_id=_optional_event_text(_segment_value(send_result, "message_id")))
            sent_text = "\n".join(sent)
            reply = replace(reply, sticker=None, content="\n".join(filter(None, [reply.content, sent_text])))
    except Exception as exc:
        record_error("send_reply", exc)
        raise
    log_event("reply_sent", paragraphs=len(paragraphs), sticker=sent_text.startswith("[表情包]"))
    if AT.search(reply.content):
        reply = replace(reply, content=mention_text(reply.content))

    async def on_memory_error_notice(notice_text: str) -> None:
        await bot.send(event, notice_text)

    notice = await orchestrator.record_assistant_reply(
        reply,
        on_memory_error_notice=on_memory_error_notice,
        **({"already_recorded": True} if hasattr(orchestrator, "record_sent_message") else {}),
        message_id=_optional_event_text(
            _segment_value(send_result, "message_id")
        ),
    )
    if notice:
        try:
            await bot.send(event, notice)
        except Exception as exc:
            record_error("memory_error_notice_send", exc)


async def _handle_regular_chat(
    bot,
    event,
    context,
    text: str,
    orchestrator: ChatOrchestrator,
) -> None:
    attachments = _image_attachments_from_event(event)
    async def send_search_notice(text: str) -> None:
        await bot.send(event, text)

    reply = await orchestrator.handle_message(
        context=context,
        on_search_start=send_search_notice if context.conversation_type == "group" else None,
        user_message=text,
        **({"attachments": attachments} if attachments else {}),
    )
    if reply:
        await _send_reply_and_record(bot, event, reply, orchestrator)
