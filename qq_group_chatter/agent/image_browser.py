"""Request-local image selection for one chat turn, with a bounded initial preview."""
from __future__ import annotations

import json
from datetime import datetime

from qq_group_chatter.agent.tools import AgentTool, ToolRegistry
from qq_group_chatter.models import ChatMessage, ConversationContext, ImageSnapshot
from qq_group_chatter.services.image_understanding import ImageUnderstandingService
from qq_group_chatter.observability import hash_identifier, log_event
from qq_group_chatter.time_utils import LOCAL_TIMEZONE


class ImageBrowser:
    def __init__(self, service: ImageUnderstandingService, context: ConversationContext,
                 messages: list[ChatMessage]):
        self.service = service
        self.context = context
        self.messages = {m.message_id: m for m in sorted(messages, key=lambda m: m.timestamp)
                         if m.conversation_id == context.conversation_id and m.message_id
                         and m.role == "user" and m.attachments}
        self.web = None
        self.requested = False
        self.notes: list[str] = []
        self.pending: ImageSnapshot | None = None

    def prime(self) -> None:
        """Attach the most recent available images once, preserving page order."""
        preview = ImageSnapshot(enabled=self.service.enabled, max_images=self.service.max_images)
        priority = (self.context.message_id, self.context.reply_to_message_id)
        for mid in dict.fromkeys((*priority, *reversed(self.messages))):
            message = self.messages.get(mid)
            if not message:
                continue
            for attachment in message.attachments:
                self.service.append_image(preview, message, attachment, self.context)
                if preview.images:
                    self.pending = preview
                if len(preview.images) >= preview.max_images:
                    return

    def bind(self, base: ToolRegistry) -> ToolRegistry:
        # Only the tool map is local. The application's existing MCP clients stay open.
        registry = ToolRegistry()
        registry.tools.update(base.tools)
        registry.register(AgentTool(
            "list_images", "按新到旧列出本会话缓存图片的来源和位置，不加载画面。要找之前、跨消息的图片时用。",
            {"type": "object", "properties": {"offset": {"type": "integer", "minimum": 0}},
             "additionalProperties": False}, self.list_images))
        registry.register(AgentTool(
            "view_images",
            "按消息和原位置查看或重看图片，下一次推理可见。一次可选任意多张。"
            "多页任务要看全，切换前用 notes 保存已读页的题号、答案或要点。不要向用户播报。",
            {"type": "object", "properties": {
                "items": {"type": "array", "minItems": 1, "items": {
                    "type": "object", "properties": {
                        "message_id": {"type": "string", "description": "消息ID，或 current（当前）、quoted（直接引用）"},
                        "position": {"type": "integer", "minimum": 1, "description": "原消息中的图片位置，从1开始"}},
                    "required": ["message_id", "position"], "additionalProperties": False}},
                "notes": {"type": "string", "description": "前一批的阅读笔记，不含隐私或原图编码"}},
             "required": ["items"], "additionalProperties": False},
            self.view_images, cacheable=False, snapshot=self.state))
        if self.service.enabled and ("web_search" in base.tools or "group_member_info" in base.tools):
            from .web_pictures import WebPictures
            self.web = WebPictures(self, base.tools.get("web_search"))
            self.web.register(registry)
        return registry

    async def close(self):
        if self.web:
            await self.web.close()

    @staticmethod
    def source(message: ChatMessage) -> dict:
        try:
            sent = datetime.fromtimestamp(message.timestamp, LOCAL_TIMEZONE) if message.timestamp > 0 else None
        except (OverflowError, ValueError, OSError):
            sent = None
        return {"message_id": message.message_id, "sender": message.nickname or message.user_id,
                "time": sent.isoformat(timespec="seconds") if sent else "未知"}

    @classmethod
    def describe(cls, message: ChatMessage) -> dict:
        return {**cls.source(message), "positions": [a.position for a in message.attachments]}

    def state(self, context: ConversationContext) -> dict:
        state = {"本轮阅读笔记": self.notes.copy()} if self.notes else {}
        for label, mid in (("current", context.message_id), ("quoted", context.reply_to_message_id)):
            if mid in self.messages:
                state[label] = self.describe(self.messages[mid])
        if self.pending and self.pending.outbound_images:
            sources = dict.fromkeys(a["message_id"] for a in self.pending.attachments
                                    if self.pending.sent_index(a) is not None)
            history = [self.describe(self.messages[mid]) for mid in sources
                       if mid not in (context.message_id, context.reply_to_message_id)]
            if history:
                state["历史附图来源"] = history
            state["本次实际附图"] = [
                {"图": index, "message_id": a["message_id"], "position": a["position"]}
                for a in self.pending.attachments if (index := self.pending.sent_index(a)) is not None]
            web_labels = [label for i, label in self.pending.image_labels.items()
                          if i <= len(self.pending.outbound_images)]
            if web_labels:
                state["本次网络附图"] = web_labels
        return state

    async def list_images(self, offset: int = 0) -> dict:
        messages = list(reversed(self.messages.values()))
        page = messages[offset:offset + 20]
        return {"messages": [self.describe(m) for m in page],
                "next_offset": offset + len(page) if offset + len(page) < len(messages) else None}

    async def view_images(self, items: list[dict], notes: str | None = None) -> dict:
        self.requested = True
        if notes and notes not in self.notes:
            self.notes.append(notes)
        if self.pending is None:
            self.pending = ImageSnapshot(enabled=self.service.enabled, max_images=0)
        self.pending.max_images += len(items)
        results = []
        aliases = {"current": self.context.message_id, "quoted": self.context.reply_to_message_id}
        for item in items:
            mid = aliases.get(item["message_id"], item["message_id"])
            message = self.messages.get(mid)
            position = item["position"]
            attachments = message.attachments if message else ()
            attachment = next((a for a in attachments if a.position == position), None)
            if attachment is None:
                results.append({**item, "status": "not_found"})
                continue
            self.service.append_image(self.pending, message, attachment, self.context)
            entry = self.pending.attachments[-1]
            results.append({"message_id": mid, "position": position, "status": entry["status"]})
        return {"items": results}

    def take(self) -> ImageSnapshot | None:
        snapshot, self.pending = self.pending, None
        if snapshot:
            # One resource may have been sent in several distinct QQ messages.
            sources = {}
            for entry in snapshot.attachments:
                index = snapshot.sent_index(entry)
                if index is None:
                    continue
                mid = entry["message_id"]
                msg = self.messages[mid]
                origin = self.source(msg)
                origin["position"] = entry["position"]
                origin["来源"] = ("当前消息" if mid == self.context.message_id else
                                  "直接引用" if mid == self.context.reply_to_message_id else "历史消息")
                log_event("image_selected", source_message_hash=hash_identifier(mid),
                          sender_hash=hash_identifier(msg.user_id),
                          origin="current" if mid == self.context.message_id else
                                 "quoted" if mid == self.context.reply_to_message_id else "history",
                          sent_at=origin["time"], index=index, position=entry["position"],
                          mode="requested" if self.requested else "preview", status=entry["status"])
                sources.setdefault(index, {})[(mid, entry["position"])] = origin
            for index, origins in sources.items():
                records = sorted(origins.values(), key=lambda item: item["time"])
                snapshot.image_labels[index] = (
                    f"图{index} 原消息（time 为北京时间发送时间）"
                    + json.dumps(records, ensure_ascii=False))
        return snapshot
