"""Send one group waiting message before the first valid web search."""
from __future__ import annotations

import asyncio
import inspect
import json
import re
from dataclasses import replace

from jsonschema import Draft202012Validator

from qq_group_chatter.observability import log_event


def clean_notice(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 60 or re.search(
        r"[\x00-\x1f\[\]{}<>]|https?://|mcp__|web_search|web_fetch", text, re.I
    ):
        return None
    return text


class SearchNotice:
    def __init__(self, context, sender, user_message=""):
        self.sender = sender if getattr(context, "conversation_type", None) == "group" else None
        self.user_message = user_message
        self.text = None

    def fallback(self):
        # Quote only the public request. Search parameters can contain recalled context.
        topic = " ".join(self.user_message.split()).strip(" ，,：:！!？?")
        topic = topic.removeprefix("神奈").strip(" ，,：:！!？?")
        if len(topic) >= 4 and not re.search(
            r"https?://|www\.|\d{7,}|[\[\]{}<>@]|密码|令牌|token|api.?key", topic, re.I
        ):
            excerpt = topic[:24] + ("…" if len(topic) > 24 else "")
            return f"我先查查「{excerpt}」相关的资料喵。"
        return "我先查一下相关资料，等我一下喵。"

    def describe(self, definitions, name="web_search"):
        # Definitions are request-local, but the original parameter schema is shared.
        if not self.sender:
            return
        for definition in definitions:
            fn = definition["function"]
            if fn["name"] == name:
                schema = fn["parameters"]
                fn["parameters"] = {**schema, "properties": {
                    **schema.get("properties", {}),
                    "notice": {"type": "string", "description":
                        "若无法同时输出正文，在这里写本轮首次搜索前的简短等待语。"},
                }}
                fn["description"] += (
                    "本轮第一次调用时，在同一响应的正文中用神奈的口吻，结合当前话题自然地说一句简短的等待语。"
                    "无法同时输出正文时改填 notice，二选一。不要预告结论、暴露工具或复述参数，不要单独回复等待语。"
                )

    def prepare(self, reply, name="web_search"):
        # Remove display-only metadata before MCP validation, caching and history.
        self.text = None
        calls = []
        found = False
        for call in reply.tool_calls:
            fn = call["function"]
            if fn["name"] == name:
                found = True
                try:
                    args = json.loads(fn["arguments"])
                except (TypeError, ValueError):
                    args = None
                if isinstance(args, dict) and "notice" in args:
                    text = clean_notice(args.pop("notice"))
                    self.text = self.text or text
                    call = {**call, "function": {**fn, "arguments": json.dumps(args, ensure_ascii=False)}}
            calls.append(call)
        if not found:
            return reply
        self.text = clean_notice(reply.content) or self.text
        return replace(reply, content="" if self.sender else reply.content, tool_calls=calls)

    async def before_search(self, tool, args):
        if not self.sender or not tool or not Draft202012Validator(tool.parameters).is_valid(args):
            return
        sender, self.sender = self.sender, None
        text = self.text if self.text != args.get("query") else None
        try:
            async with asyncio.timeout(2):
                result = sender(text or self.fallback())
                if inspect.isawaitable(result):
                    await result
            log_event("search_notice_sent", mode="model" if text else "fallback")
        except Exception as exc:
            log_event("search_notice_failed", error_type=type(exc).__name__)
