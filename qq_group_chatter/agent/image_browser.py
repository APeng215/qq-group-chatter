"""Request-local image selection for one chat turn, shared by both engines."""
from __future__ import annotations

from qq_group_chatter.agent.tools import AgentTool, ToolRegistry
from qq_group_chatter.models import ChatMessage, ConversationContext, ImageSnapshot
from qq_group_chatter.services.image_understanding import ImageUnderstandingService
from qq_group_chatter.time_utils import format_time_text


class ImageBrowser:
    def __init__(self, service: ImageUnderstandingService, context: ConversationContext,
                 messages: list[ChatMessage]):
        self.service = service
        self.context = context
        self.messages = {m.message_id: m for m in messages
                         if m.conversation_id == context.conversation_id and m.message_id
                         and m.role == "user" and m.attachments}
        self.pending: ImageSnapshot | None = None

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
            f"按消息和原位置查看或重看图片，下一次推理可见。本批最多 {self.service.max_images} 张。"
            "多页任务逐批看全，切换前用 notes 保存已读页的题号、答案或要点。不要向用户播报。",
            {"type": "object", "properties": {
                "items": {"type": "array", "minItems": 1, "items": {
                    "type": "object", "properties": {
                        "message_id": {"type": "string", "description": "消息ID，或 current（当前）、quoted（直接引用）"},
                        "position": {"type": "integer", "minimum": 1, "description": "原消息中的图片位置，从1开始"}},
                    "required": ["message_id", "position"], "additionalProperties": False}},
                "notes": {"type": "string", "description": "前一批的阅读笔记，不含隐私或原图编码"}},
             "required": ["items"], "additionalProperties": False},
            self.view_images, cacheable=False, snapshot=self.state))
        return registry

    @staticmethod
    def describe(message: ChatMessage) -> dict:
        return {"message_id": message.message_id, "sender": message.nickname or message.user_id,
                "time": format_time_text(message.timestamp),
                "positions": [a.position for a in message.attachments]}

    def state(self, context: ConversationContext) -> dict:
        state = {}
        for label, mid in (("current", context.message_id), ("quoted", context.reply_to_message_id)):
            if mid in self.messages:
                state[label] = self.describe(self.messages[mid])
        if self.pending and self.pending.outbound_images:
            state["本次实际附图"] = [
                {"图": index, "message_id": a["message_id"], "position": a["position"]}
                for a in self.pending.attachments if (index := self.pending.sent_index(a)) is not None]
        return state

    async def list_images(self, offset: int = 0) -> dict:
        messages = list(reversed(self.messages.values()))
        page = messages[offset:offset + 20]
        return {"messages": [self.describe(m) for m in page],
                "next_offset": offset + len(page) if offset + len(page) < len(messages) else None}

    async def view_images(self, items: list[dict], notes: str | None = None) -> dict:
        # Notes stay in the assistant tool call, never in shared memory or the cache.
        if self.pending is None:
            self.pending = ImageSnapshot(enabled=self.service.enabled, max_images=self.service.max_images)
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
        return {"items": results, "remaining_slots": self.service.max_images - len(self.pending.images)}

    def take(self) -> ImageSnapshot | None:
        snapshot, self.pending = self.pending, None
        return snapshot
