"""Transient OneBot repeat chains, isolated by bot and group."""
import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
from hashlib import sha256

from nonebot.adapters.onebot.v11 import Message, MessageSegment


@dataclass
class Chain:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    fingerprint: bytes | None = None
    speakers: set[str] = field(default_factory=set)
    repeated: bool = False


class GroupRepeat:
    def __init__(self, images, threshold=3):
        self.images = images
        self.threshold = threshold
        self.chains = defaultdict(Chain)

    @staticmethod
    def _scope(context):
        return context.bot_user_id, context.group_id

    def reset(self, context):
        self.chains.pop(self._scope(context), None)

    def chain(self, context):
        return self.chains[self._scope(context)]

    def match(self, chain, context, segments, attachments):
        if self.chains.get(self._scope(context)) is not chain:
            return None
        parts = self._parts(segments, attachments) if not context.reply_to_message_id else None
        fingerprint = sha256(repr(parts).encode()).digest() if parts else None
        if fingerprint != chain.fingerprint:
            chain.fingerprint = fingerprint
            chain.speakers.clear()
            chain.repeated = False
        if not parts or chain.repeated:
            return None
        chain.speakers.add(context.user_id)
        if len(chain.speakers) < self.threshold:
            return None

        # Reserve before sending: QQ might accept the message even on timeout.
        chain.repeated = True
        message = Message()
        for kind, value in parts:
            if kind == "text":
                message.append(MessageSegment.text(value))
            elif kind == "face":
                message.append(MessageSegment.face(int(value)))
            else:
                cached = self.images.read_resource(value)
                if not cached:
                    return None
                image = MessageSegment.image(cached[0])
                if kind == "sticker":
                    image.data["sub_type"] = 1
                message.append(image)
        return message

    @staticmethod
    def _parts(segments, attachments):
        images = iter(attachments)
        parts = []
        for segment in segments:
            if isinstance(segment, dict):
                kind, data = segment.get("type"), segment.get("data") or {}
            else:
                kind, data = segment.type, segment.data
            if kind == "text":
                value = data.get("text", "")
                if not value:
                    continue
                if parts and parts[-1][0] == "text":
                    value = parts.pop()[1] + value
            elif kind == "face":
                value = str(data.get("id", ""))
                if not value.isdecimal():
                    return None
            elif kind == "image":
                image = next(images, None)
                if not image or image.status != "ready" or not image.resource_id:
                    return None
                value = image.resource_id
                kind = "sticker" if image.is_sticker else "image"
            else:
                return None
            parts.append((kind, value))
        return parts
