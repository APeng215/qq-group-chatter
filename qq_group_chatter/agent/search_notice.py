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
    def __init__(self, context, sender):
        self.sender = sender if getattr(context, "conversation_type", None) == "group" else None
        self.text = None
        self.sent_text = None

    def describe(self, definitions, name="web_search"):
        # Definitions are request-local, but the original parameter schema is shared.
        if not self.sender:
            return
        for definition in definitions:
            fn = definition["function"]
            if fn["name"] == name:
                schema = fn["parameters"]
                fn["parameters"] = {**schema, "required": [*schema.get("required", []), "notice"], "properties": {
                    **schema.get("properties", {}),
                    "notice": {"type": "string", "minLength": 1, "maxLength": 60, "description":
                        "本轮首次搜索前给群友的一句接话，像平时聊天一样短，顺着话题说。"},
                }}
                fn["description"] += (
                    "本轮首次搜索须在同一次调用中填写 notice 和 query。用神奈的口吻，接住当下具体的疑问，不另发正文。"
                    "能说短就说短，别套用客服话术，别照念问题，别硬加称呼或语气词。不要预告结论或单独回复等待语。"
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
            # Strip only a verbatim, complete standalone sentence. A shared
            # subject or leading clause may be essential to the answer.
            if self.sent_text and not calls and reply.content:
                answer = reply.content.lstrip()
                if answer.startswith(self.sent_text):
                    rest = answer[len(self.sent_text):]
                    if rest.strip() and (self.sent_text.endswith(("。", "！", "？", "!", "?")) or rest.startswith("\n")):
                        return replace(reply, content=rest.lstrip())
            return reply
        self.text = self.text or clean_notice(reply.content)
        return replace(reply, content="" if self.sender else reply.content, tool_calls=calls)

    async def before_search(self, tool, args):
        if not self.sender or not tool or not Draft202012Validator(tool.parameters).is_valid(args):
            return
        sender, self.sender = self.sender, None
        line = self.text
        if not line or line.strip() == str(args.get("query", "")).strip():
            log_event("search_notice_skipped", mode="missing_or_invalid")
            return
        try:
            async with asyncio.timeout(2):
                result = sender(line)
                if inspect.isawaitable(result):
                    await result
            self.sent_text = line
            log_event("search_notice_sent", mode="model")
        except Exception as exc:
            log_event("search_notice_failed", error_type=type(exc).__name__)
