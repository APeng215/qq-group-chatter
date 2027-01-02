"""One durable SDK session per QQ conversation. No persistent child processes."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from hashlib import sha256
import json
import logging
import os
import tempfile
from contextlib import AsyncExitStack, nullcontext
import re
from pathlib import Path
from uuid import uuid4

from deepseek_harness import DeepSeekHarness

from qq_group_chatter.models import ImageSnapshot
from qq_group_chatter.observability import log_event
from qq_group_chatter.services.mentions import mention_text
from qq_group_chatter.time_utils import current_time_text
from .chat_agent import (ChatReplyDecision, _format_addressed_to_bot,
    _format_conversation_archive, _format_current_speaker, _format_current_user_message,
    _format_memory_warning, _format_quoted_message, _format_short_term_history)
from .harness_bridge import TurnBridge

PATCH = """- id: persistent-bash
  disabled: true
- id: persistent-pwsh
  disabled: true
- id: tool-fs
  disabled: true
- id: session-log-deepseek
  config:
    enabled: false
- id: plugin-package-inventory-deepseek
  disabled: true
- id: compaction-basic
  config:
    thresholdRatio: 0.09
    retainTokens: 8000
    headroomTokens: 8192
- insert:
    - id: qq-mcp
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: qq
        transport: streamable-http
        url: !!js process.env.QQ_MCP_URL
        headers:
          Authorization: !!js process.env.QQ_MCP_AUTH
"""

logging.getLogger("deepseek_harness.runtime").disabled = True


def digest(text):
    return sha256(text.encode()).hexdigest()


def history_anchor(item):
    return digest(str((item.role, item.message_id, item.timestamp, item.content)))


def delta(history, context, cursor):
    new = []
    for item in history:
        if item.role == "user" and item.message_id == context.message_id:
            break
        if ((item.role == "user" and digest(str(item.message_id)) == cursor.get("message"))
                or (cursor.get("anchor") and history_anchor(item) == cursor["anchor"])):
            new.clear()
        else:
            new.append(item)
    pending = list(cursor.get("parts", []))
    result = []
    for item in new:
        if pending and item.role == "assistant" and digest(item.content) == pending[0]:
            pending.pop(0)
        else:
            result.append(item)
    return result


def runtime_directory():
    # The Windows SDK loads a bundled native module relative to the process
    # drive. Keep the session cwd stable, even when data lives on another drive.
    if os.name != "nt":
        return nullcontext(None)
    return tempfile.TemporaryDirectory(prefix="qq-dsh-", dir=os.getenv("LOCALAPPDATA"))


class Harness:
    def __init__(self, history, root=".mem0/harness"):
        self.history = history
        self.root = Path(root).resolve()
        self.locks = {}

    async def reply(self, agent, context, user_message, long_term_memory, conversation_archive,
                    memory_warning, image_snapshot, on_search_start):
        key = digest(json.dumps([context.bot_user_id, context.conversation_id]))
        async with self.locks.setdefault(key, asyncio.Lock()):
            directory = self.root / key
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = directory / "cursor.json"
            cursor = json.loads(path.read_text("utf8")) if path.exists() else {}
            sid = cursor.get("session") or str(uuid4())
            history = await self.history.get_recent(context.conversation_id, limit=None)
            new = delta(history, context, cursor)
            browser = None
            if agent.image_service and agent.image_service.enabled:
                from .image_browser import ImageBrowser
                browser = ImageBrowser(agent.image_service, context, history)
                browser.prime()
                image_snapshot = None
            snapshot = image_snapshot or ImageSnapshot()
            archive = [replace(r, content=snapshot.render_content(r.content, r.message_id, archive=True, sent_only=True))
                       for r in conversation_archive or []]
            transient = "\n".join([long_term_memory.as_prompt_section(context),
                _format_conversation_archive(archive), _format_memory_warning(memory_warning)])
            sent_ids = {a["message_id"] for a in snapshot.attachments
                        if a.get("message_id") is not None and snapshot.sent_index(a) is not None}
            if sent_ids:
                sources = [replace(m, content=snapshot.render_content(m.content, m.message_id, sent_only=True))
                           for m in history if m.attachments and m.message_id in sent_ids]
                if sources:
                    transient += "\n本轮图片对应文本：" + _format_short_term_history(sources)
            lines = [
                f"conversation_type: {context.conversation_type}",
                "补充的历史消息（仅供参考）：" + _format_short_term_history(new) if new else "",
                "当前时间：" + current_time_text(),
                ("定时任务委托人：" if context.scheduled_task_id else "当前发言者：") + _format_current_speaker(context),
                "当前消息指向：" + _format_addressed_to_bot(context),
                _format_quoted_message(context, history),
                "定时执行记录：" + str(context.scheduled_task_id) if context.scheduled_task_id else
                "当前用户消息：" + _format_current_user_message(context, user_message)]
            prompt = "\n".join(lines)
            bridge = TurnBridge(agent, context, prompt, transient, image_snapshot, on_search_start,
                                browser, history, rules=long_term_memory.conversation_rules)
            # Only the active provider turn needs the executable instruction.
            if context.scheduled_task_id:
                lines[-1] = "当前定时触发：" + user_message
                bridge.active_prompt = "\n".join(lines)
            # Never replay the large backlog that triggered compaction.
            bridge.resume_prompt = "\n".join([lines[0], *lines[2:]])
            patch = directory / "qq.yml"
            patch.write_text(PATCH, encoding="utf8")
            async with AsyncExitStack() as stack:
                if bridge.materials:
                    stack.callback(bridge.materials.close)
                if browser:
                    stack.push_async_callback(browser.close)
                process_dir = stack.enter_context(runtime_directory())
                url = await stack.enter_async_context(bridge.serve())
                runtime = DeepSeekHarness(profile="sdk-minimal", model=agent._llm.model,
                    cwd=str(directory), runtime_cwd=process_dir,
                    dsh_home=str(directory / "home"), patches=(str(patch),),
                    base_url=url, api_key=bridge.key, request_timeout_seconds=agent.limits.round_timeout,
                    env={"DSH_SYSTEM_PROMPT": bridge.system, "QQ_MCP_URL": url + "/mcp",
                         "QQ_MCP_AUTH": "Bearer " + bridge.key})

                stage = "start"
                def run():
                    nonlocal stage
                    runtime.start()
                    stage = "session"
                    session = runtime.resume_session(sid) if cursor else runtime.start_session(sid)
                    stage = "turn"
                    return session.run(prompt, time_zone="Asia/Shanghai")

                try:
                    async with asyncio.timeout(agent.limits.round_timeout) as deadline:
                        bridge.deadline = deadline
                        result = await asyncio.to_thread(run)
                    stage = "result"
                    if result.finish_reason == "error":
                        # Classify locally. Never log SDK messages or session content.
                        if any(e.get("type") == "turn/end" and "koffi" in str(e.get("data"))
                               for e in result.events):
                            stage = "native_module"
                    answer = result.final_response or ""
                    if result.finish_reason != "completed" or not answer.strip() or bridge.error:
                        raise RuntimeError("incomplete turn")
                    if bridge.sticker and answer.strip() in {"[表情包]", "[图片]"}:
                        answer = bridge.sticker.caption
                    if discloses_tool(answer, bridge.allowed):
                        raise ValueError("tool disclosure")
                    parts = [digest(mention_text(p.strip())) for p in
                             re.split(r"\r?\n[ \t]*\r?\n(?:[ \t]*\r?\n)*", answer) if p.strip()]
                    tmp = path.with_suffix(".tmp")
                    # Timers have no user message in short-term memory. Resume after
                    # the actual last item observed, including intervening bystanders.
                    position = ({"anchor": history_anchor(history[-1]) if history else None}
                                if context.scheduled_task_id else {"message": digest(str(context.message_id))})
                    tmp.write_text(json.dumps(dict(session=sid, parts=parts, **position)), encoding="utf8")
                    tmp.replace(path)
                    log_event("agent_decision", decision="reply", trace_id=bridge.trace_id, executions=bridge.executions)
                    log_event("harness_turn", resumed=bool(cursor), appended=len(new), calls=bridge.models,
                              executions=bridge.executions, trace_id=bridge.trace_id,
                              compressed=any(e.get("type") == "compaction/end" for e in result.events))
                    if agent._llm.trace_store and bridge.trace_id:
                        agent._llm.trace_store.record_result(trace_id=bridge.trace_id,
                            parsed_action="reply", final_reply=answer)
                    return ChatReplyDecision(answer, bridge.sticker)
                except Exception as exc:
                    log_event("harness_failed", stage=stage, error_type=bridge.error or type(exc).__name__,
                              calls=bridge.models, executions=bridge.executions)
                    if context.scheduled_task_id:
                        raise
                    if bridge.sticker:
                        return ChatReplyDecision(bridge.sticker.caption, bridge.sticker)
                    return ChatReplyDecision("这次没能确认结果，先别当成办好了。")
                finally:
                    bridge.active = False
                    await asyncio.to_thread(runtime.close)


def discloses_tool(answer, allowed):
    return "mcp__qq__" in answer or any(name in answer for name in allowed
        if "_" in name and name not in ("web_search", "web_fetch"))
