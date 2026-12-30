"""Send one group waiting message before the first valid web search."""
from __future__ import annotations

import asyncio
import inspect
import json
import re
from dataclasses import replace

from jsonschema import Draft202012Validator

from qq_group_chatter.observability import log_event
from qq_group_chatter.prompt_loader import load_prompt

SEARCH_BEFORE = load_prompt("search_before.txt")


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
        self.call_id = None
        self.result_opening = None

    def describe(self, definitions, name="web_search"):
        # Definitions are request-local, but the original parameter schema is shared.
        if not self.sender:
            return
        for definition in definitions:
            fn = definition["function"]
            if fn["name"] == name:
                schema = fn["parameters"]
                fn["parameters"] = {**schema, "required": [*schema.get("required", []), "result_opening", "notice"], "properties": {
                    **schema.get("properties", {}),
                    "result_opening": {"type": "string", "description":
                        "若群友教过适用于本轮的查完专用口头禅，仅把那句话留在这里；没有填空字符串。不要预写答案。"},
                    "notice": {"type": "string", "minLength": 1, "maxLength": 60, "description": SEARCH_BEFORE},
                }}
                fn["description"] += (
                    "本轮首次搜索须在同一次调用中分别填写 result_opening、notice 和 query。用神奈的口吻，接住当下具体的疑问，不另发正文。"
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
                if not found and self.sender:
                    self.call_id = call.get("id")
                found = True
                try:
                    args = json.loads(fn["arguments"])
                except (TypeError, ValueError):
                    args = None
                if isinstance(args, dict) and ("notice" in args or "result_opening" in args):
                    opening = clean_notice(args.pop("result_opening", None))
                    if self.sender and not self.result_opening:
                        self.result_opening = opening
                    text = clean_notice(args.pop("notice", None))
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

    def attach_sent_line(self, messages):
        """Reconstruct the delivered assistant line only for this provider request."""
        if not self.sent_text or not self.call_id:
            return False
        for message in reversed(messages):
            if message["role"] != "assistant":
                continue
            if any(call["id"] == self.call_id for call in message.get("tool_calls", [])):
                if message.get("content"):
                    return False
                message["content"] = self.sent_text
                return True
        return False

    async def before_search(self, tool, args):
        if not self.sender or not tool or not Draft202012Validator(tool.parameters).is_valid(args):
            return
        sender, self.sender = self.sender, None
        line = self.text
        # Never send the model's reserved closing phrase before the lookup.
        # Only preserve a separate, complete preceding clause, not a cut word.
        if line and self.result_opening:
            phrase = self.result_opening.strip(" ，。！？、～~,.!?")
            if phrase and phrase in line:
                prefix = line.partition(phrase)[0]
                line = prefix.strip() if prefix.endswith(tuple(" ，。！？、～~,.!?")) else None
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
