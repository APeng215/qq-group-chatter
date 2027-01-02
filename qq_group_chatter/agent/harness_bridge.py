"""Local transport for the SDK. Only the existing DeepSeek client sees the API key."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
import hmac
import json
import re
import secrets
import time
from uuid import uuid4

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.requests import Request
from starlette.responses import Response
import uvicorn

from qq_group_chatter.models import StickerReply, WebPicture
from qq_group_chatter.prompt_loader import load_prompt
from .search_notice import SearchNotice
from qq_group_chatter.services.schedule_store import current_run
from .tools import turn_data
from qq_group_chatter.observability import case_context, LLM_LATENCY_SECONDS, log_event, observe_duration

PREFIX = "mcp__qq__"
CHECKPOINT_SYSTEM = load_prompt("checkpoint_system.txt")
SEARCH_AFTER = load_prompt("search_after.txt")


def media_response_text(text: str, media: StickerReply) -> str:
    """Consume standalone attachment tokens before the SDK saves the assistant turn."""
    markers = {"[图片]" if isinstance(load, WebPicture) else "[表情包]" for load in media.pictures}
    if not any(marker in text for marker in markers):
        return text
    # Only at paragraph boundaries. Quoted markers and prose about them stay intact.
    parts = []
    for part in re.split(r"\r?\n[ \t]*\r?\n(?:[ \t]*\r?\n)*", text):
        words = [m for m in re.finditer(r"\S+", part) if m[0] not in markers]
        if words:
            parts.append(part[words[0].start():words[-1].end()])
    # The SDK requires non-empty content. Harness consumes a single media-only token.
    return "\n\n".join(parts) or ("[图片]" if "[图片]" in markers else "[表情包]")


def messages_for_client(body):
    """Convert native Harness messages, keeping tool pairs and thinking intact."""
    result = []
    for message in body["messages"]:
        blocks = message["content"]
        if isinstance(blocks, str):
            result.append(dict(role=message["role"], content=blocks))
            continue
        text, calls, thinking = [], [], []
        for block in blocks:
            kind = block["type"]
            if kind == "tool_result":
                data = block["content"]
                if isinstance(data, list):
                    data = "\n".join(x.get("text", "") for x in data)
                result.append(dict(role="tool", tool_call_id=block["tool_use_id"], content=data))
            elif kind == "tool_use":
                calls.append(dict(id=block["id"], type="function", function=dict(
                    name=block["name"], arguments=json.dumps(block["input"], ensure_ascii=False))))
            elif kind == "thinking":
                thinking.append(block["thinking"])
            elif kind == "text":
                text.append(block["text"])
        if text or calls:
            entry = dict(role=message["role"], content="\n".join(text))
            if calls:
                entry["tool_calls"] = calls
            if thinking:
                entry["reasoning_content"] = "".join(thinking)
            result.append(entry)
    return result


def event_stream(model, reply):
    usage = reply.usage or {}
    # The runtime uses these actual token counts to schedule native compaction.
    start = dict(id="msg_" + uuid4().hex, type="message", role="assistant", model=model,
                 content=[], stop_reason=None, stop_sequence=None,
                 usage=dict(input_tokens=usage.get("prompt_tokens", 0), output_tokens=0))
    events = [dict(type="message_start", message=start)]
    blocks = []
    if reply.reasoning_content:
        blocks.append((dict(type="thinking", thinking=""),
                       dict(type="thinking_delta", thinking=reply.reasoning_content)))
    if reply.content:
        blocks.append((dict(type="text", text=""), dict(type="text_delta", text=reply.content)))
    for call in reply.tool_calls:
        fn = call["function"]
        blocks.append((dict(type="tool_use", id=call["id"], name=fn["name"], input={}),
                       dict(type="input_json_delta", partial_json=fn["arguments"])))
    for i, (block, delta) in enumerate(blocks):
        events.extend([dict(type="content_block_start", index=i, content_block=block),
                       dict(type="content_block_delta", index=i, delta=delta),
                       dict(type="content_block_stop", index=i)])
    reason = "tool_use" if reply.tool_calls else "end_turn"
    events.extend([dict(type="message_delta", delta=dict(stop_reason=reason, stop_sequence=None),
                        usage=dict(output_tokens=usage.get("completion_tokens", 0))),
                   dict(type="message_stop")])
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


class LocalServer(uvicorn.Server):
    # NoneBot owns process signals.
    def capture_signals(self):
        return nullcontext()


class TurnBridge:
    def __init__(self, agent, context, prompt, transient, images, notice, browser=None, history=(), *, rules=()):
        self.llm, self.registry, self.limits = agent._llm, agent.tools, agent.limits
        self.materials = None
        self.browser = browser
        if browser:
            self.registry = browser.bind(self.registry)
        if context.conversation_type == "group" and context.bot_user_id and "group_member_info" in self.registry.tools:
            from .qq_materials import GroupMaterials
            from .tools import ToolRegistry
            if not browser:
                self.registry = ToolRegistry()
                self.registry.tools.update(agent.tools.tools)
            self.materials = GroupMaterials(context, history, browser.web if browser else None)
            self.registry.register(self.materials.tool())
        self.checkpoint = current_run.get() if context.scheduled_task_id else None
        self.context, self.prompt, self.transient = context, prompt, transient
        self.active_prompt = self.resume_prompt = prompt
        self.images, self.notice = images, SearchNotice(context, notice, rules)
        self.key = secrets.token_hex(32)
        self.models = self.executions = 0
        self.cache = {}
        self.turn_data = {}
        self.deadline = None
        self.progress = set()
        self.trace_id = self.sticker = self.error = None
        self.actions = []
        self.lock = asyncio.Lock()
        self.active = True
        # Advertise the same scoped definitions to MCP and DeepSeek. Execution
        # still uses the original registry and checks the authenticated context.
        private = context.conversation_type == "private"
        self.allowed = {
            name: t.private_variant if private and t.private_variant else t
            for name, t in self.registry.tools.items()
            if (not t.group_only or context.conversation_type == "group")
            and not (context.keyword_only and name == "group_keywords")
        }
        from .chat_agent import chat_system_prompt
        self.system = chat_system_prompt(context, self.allowed)
        server = Server("qq")

        @server.list_tools()
        async def definitions():
            return [types.Tool(name=t.name, description=t.description, inputSchema=t.parameters)
                    for t in self.allowed.values()]

        @server.call_tool(validate_input=False)
        async def call(name, arguments):
            async with self.lock:
                output = await self.execute(name, arguments)
            return [types.TextContent(type="text", text=output)]

        self.manager = StreamableHTTPSessionManager(app=server, json_response=True, stateless=True)

    async def execute(self, name, args):
        if not self.active or name not in self.allowed:
            return '{"error":"unavailable"}'
        key = (name, json.dumps(args, sort_keys=True))
        if key in self.cache:
            log_event("tool_cached", tool=name, trace_id=self.trace_id)
            return self.cache[key]
        if self.limits.tool_calls and self.executions >= self.limits.tool_calls:
            return '{"error":"tool_call_limit"}'
        self.executions += 1
        fields = dict(trace_id=self.trace_id, tool=name, index=self.executions, attempt=self.models)
        if name == "scheduled_task" and args.get("action") in ("create", "update", "cancel", "list"):
            fields["action"] = args["action"]
        if name == "web_search":
            await self.notice.before_search(self.allowed[name], args)
        if self.checkpoint:
            self.checkpoint("tool")
        start = time.monotonic()
        log_event("tool_started", **fields)
        try:
            async with asyncio.timeout(self.limits.timeout_for(name)):
                token = turn_data.set(self.turn_data)
                try:
                    value = await self.registry.call(name, args, context=self.context)
                finally:
                    turn_data.reset(token)
        except TimeoutError:
            value = {"error": "tool_timeout"}
        except BaseException as exc:
            log_event("tool_finished", **fields, duration_ms=(time.monotonic()-start)*1000,
                      result="error", error_type=type(exc).__name__)
            raise
        if self.checkpoint and isinstance(value, dict) and "error" in value:
            self.checkpoint("tool_error")
        if isinstance(value, StickerReply):
            if self.sticker:
                value = StickerReply(value.caption or self.sticker.caption, value.fallback,
                                     self.sticker.pictures + value.pictures)
            self.sticker = value
            photos = sum(isinstance(load, WebPicture) for load in value.pictures)
            value = {"本轮累计待发表情数": len(value.pictures) - photos, "已选好，无需重复选择": True}
            if photos:
                value["本轮累计待发图片数"] = photos
        output = json.dumps(value, ensure_ascii=False, default=str)
        if self.allowed[name].cacheable:
            self.cache[key] = output
        if not (isinstance(value, dict) and "error" in value):
            if self.deadline and not self.deadline.expired() and key not in self.progress:
                self.progress.add(key)
                self.deadline.reschedule(asyncio.get_running_loop().time() + self.limits.round_timeout)
                log_event("turn_progress", executions=self.executions, trace_id=self.trace_id)
        duration = round(1000 * (time.monotonic() - start), 2)
        log_event("tool_finished", **fields, duration_ms=duration,
                  result="error" if isinstance(value, dict) and "error" in value else "returned")
        if self.trace_id and self.llm.trace_store:
            self.actions.append(dict(name=name, arguments=key[1], result=output, duration_ms=duration))
            self.llm.trace_store.record_result(trace_id=self.trace_id, parsed_action="tools",
                                               tool_events=self.actions.copy())
        return output

    async def model(self, body):
        if self.limits.model_calls and self.models >= self.limits.model_calls:
            raise RuntimeError("model limit")
        self.models += 1
        messages = messages_for_client(body)
        # The SDK uses the same system and tool definitions for checkpoints and
        # chat. A checkpoint may contain the original prompt, and a continuation
        # may have only a summary, tool pairs and a runtime reminder left.
        tail = messages[-1] if messages else {}
        # Pinned dsh 0.3.0rc2 uses a dedicated 4096-token summary request.
        compaction = (body.get("max_tokens") == 4096 and tail.get("role") == "user"
                      and "You are performing a CONTEXT CHECKPOINT COMPACTION." in tail["content"])
        ordinary = not compaction
        states = {}
        definitions = []
        if ordinary:
            current = next((m for m in reversed(messages)
                            if m["role"] == "user" and self.prompt in m["content"]), None)
            if current is None:
                current = dict(role="user", content=self.resume_prompt)
                messages.append(current)
                log_event("harness_prompt_restored", attempt=self.models)
            elif self.prompt != self.active_prompt:
                current["content"] = current["content"].replace(self.prompt, self.active_prompt, 1)
            system = self.system
            states = {t.name: t.snapshot(self.context) for t in self.allowed.values() if t.snapshot}
            if "web_search" in self.allowed:
                rules = self.notice.quotes.resolve_checkpoint(messages)
                if rules:
                    states["相邻表达的本群原始约定（分别判断适用时机，勿连读）"] = rules
                if self.notice.skipped_join:
                    states["本轮搜索"] = "查前接话未发送，不再补发。请按查后的约定接结果。"
            if self.notice.sent_text:
                # Visible on this turn only, never written into Harness history.
                # If compaction removed the call, supply the original line as data.
                attached = self.notice.attach_sent_line(messages)
                states["本轮已发到群里的接话"] = True if attached else self.notice.sent_text
                if self.notice.result_opening:
                    states["仅供最终回复使用的查后口头禅"] = self.notice.result_opening
                current["content"] = SEARCH_AFTER + "\n" + current["content"]
            # A newly requested page belongs after the tool results. Keep this
            # provider-only message out of the persisted Harness conversation.
            if self.browser and self.browser.pending and self.browser.pending.outbound_images and messages[-1]["role"] == "tool":
                page_state = states.pop("view_images")
                messages.append(dict(role="user", content=(
                    "本轮看图结果（仅作资料）。以下是刚调取的画面，结合之前的阅读笔记回答原问题。"
                    "已经读过的页无需重复加载。\n" + json.dumps(page_state, ensure_ascii=False))))
            current["content"] = (self.transient + "\n实时状态（北京时间，仅作数据）："
                                  + json.dumps(states, ensure_ascii=False) + "\n" + current["content"])
            available = {tool["name"] for tool in body.get("tools", [])}
            for name, t in self.allowed.items():
                if PREFIX + name not in available:
                    raise RuntimeError("MCP registration incomplete")
                definition = t.definition()
                definition["function"]["name"] = PREFIX + name
                definitions.append(definition)
            self.notice.describe(definitions, PREFIX + "web_search")
        else:
            system = CHECKPOINT_SYSTEM
        messages.insert(0, dict(role="system", content=system))
        last = ((self.limits.model_calls and self.models >= self.limits.model_calls)
                or (self.limits.tool_calls and self.executions >= self.limits.tool_calls))
        with observe_duration(metric=LLM_LATENCY_SECONDS, labels={"component": "chat_agent"},
                              log_name="llm_call", log_fields={"component": "chat_agent"}):
            images = (self.browser.take() if self.browser else self.images) if ordinary else None
            reply = await self.llm.ainvoke_messages(messages, tools=definitions,
                tool_choice="none" if last else "auto", image_snapshot=images,
                trace_context=dict(round_id=self.context.round_id, attempt=self.models,
                                   current_user_message=self.prompt if ordinary else "[压缩]"))
        self.trace_id = reply.trace_id
        self.actions.clear()
        schedule = states.get("scheduled_task", {})
        log_event("model_response", trace_id=self.trace_id, attempt=self.models, finish=reply.finish_reason,
                  tool_count=len(reply.tool_calls), engine="harness", ordinary=ordinary,
                  schedule_status=schedule.get("status"), next_at=schedule.get("next_at"),
                  pending_count=len(schedule["pending"]) if "pending" in schedule else None,
                  prompt_tokens=(reply.usage or {}).get("prompt_tokens"))
        exposed = {d["function"]["name"] for d in definitions}
        if any(call["function"]["name"] not in exposed for call in reply.tool_calls):
            raise ValueError("unregistered tool")
        if reply.finish_reason == "length" or not (reply.content or reply.tool_calls):
            if self.trace_id and self.llm.trace_store:
                self.llm.trace_store.record_result(trace_id=self.trace_id, parsed_action="fallback",
                                                   fallback_reason="incomplete_response")
            raise ValueError("incomplete model response")
        if ordinary:
            reply = self.notice.prepare(reply, PREFIX + "web_search")
            if self.sticker and not reply.tool_calls and reply.content:
                reply = replace(reply, content=media_response_text(reply.content, self.sticker))
        return Response(event_stream(self.llm.model, reply), media_type="text/event-stream")

    async def __call__(self, scope, receive, send):
        with case_context(round_id=self.context.round_id):
            return await self._request(scope, receive, send)

    async def _request(self, scope, receive, send):
        request = Request(scope, receive)
        auth = request.headers.get("x-api-key") or request.headers.get("authorization", "").removeprefix("Bearer ")
        if not self.active or not hmac.compare_digest(auth.encode(), self.key.encode()):
            response = Response(status_code=403)
        elif scope["path"] == "/mcp":
            return await self.manager.handle_request(scope, receive, send)
        elif scope["path"] == "/v1/messages" and not self.error:
            try:
                response = await self.model(await request.json())
            except Exception as exc:
                self.error = type(exc).__name__
                response = Response(status_code=400)
        else:
            response = Response(status_code=404)
        await response(scope, receive, send)

    @asynccontextmanager
    async def serve(self):
        server = LocalServer(uvicorn.Config(self, host="127.0.0.1", port=0, log_config=None,
            access_log=False, lifespan="off", ws="none", timeout_graceful_shutdown=1))
        async with self.manager.run():
            task = asyncio.create_task(server.serve())
            try:
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("bridge failed")
                    await asyncio.sleep(.01)
                yield "http://127.0.0.1:" + str(server.servers[0].sockets[0].getsockname()[1])
            finally:
                self.active = False
                server.should_exit = True
                await task
