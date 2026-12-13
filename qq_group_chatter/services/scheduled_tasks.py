"""User-owned scheduled replies, persisted separately from chat memory."""
from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from qq_group_chatter.agent.tool_loop import AgentLimits, run_tools
from qq_group_chatter.agent.tools import AgentTool, ToolRegistry, setting
from qq_group_chatter.models import build_group_conversation_context, build_private_conversation_context
from qq_group_chatter.observability import record_error
from qq_group_chatter.prompt_loader import load_prompt
from qq_group_chatter.services.group_tools import _get_bot
from qq_group_chatter.services.mentions import AT, mention_error, mention_text, render_mentions
from qq_group_chatter.time_utils import LOCAL_TIMEZONE, TIME_FORMAT

TASK_PROMPT = load_prompt("scheduled_reply.txt")
GRACE = timedelta(hours=1)
INTERVALS = {"daily": timedelta(days=1), "weekly": timedelta(days=7)}


def now():
    return datetime.now(LOCAL_TIMEZONE)


class ScheduledTasks:
    def __init__(self, *, llm, tools, record_sent_message, path=None, bot_provider=_get_bot):
        self.path = Path(path or setting("SCHEDULED_TASKS_PATH", ".mem0/scheduled-tasks.json"))
        self.bot_provider = bot_provider
        self.record = record_sent_message
        self.llm = llm
        # Delayed instructions must never gain access to writes or external plugins.
        self.read_tools = ToolRegistry()
        for name in ("web_search", "web_fetch", "group_info", "group_honors", "group_notices", "group_essences"):
            if name in tools.tools:
                self.read_tools.register(tools.tools[name])
        self.worker = None
        self.running = {}
        self.slots = asyncio.Semaphore(4)

    def tool(self):
        return AgentTool("scheduled_task",
            "在当前会话安排未来发消息、提醒或到时回答问题。create 必填 text 和时间。"
            "at 是北京时间 YYYY-MM-DD HH:MM，delay_minutes 是从现在起几分钟，二选一。"
            "repeat 默认 once，daily 每天，weekly 每周。mode 默认 reminder（text 是到点原样发出的自然话语），"
            "generate 表示到时才创作或查询，text 写清独立任务和地点等必要条件。"
            "群里提醒本人可用 mention_me=true。提醒其他群友时先确认身份，在 text 中写 [at:实际QQ号]，可多人，届时真实@。list 查看自己的待办，cancel 用 list 返回的 id 取消一条。",
            {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["create", "list", "cancel"]},
                "id": {"type": "string", "pattern": "^[a-f0-9]{12}$"},
                "at": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$"},
                "delay_minutes": {"type": "integer", "minimum": 1, "maximum": 525600},
                "repeat": {"type": "string", "enum": ["once", "daily", "weekly"]},
                "mode": {"type": "string", "enum": ["reminder", "generate"]},
                "text": {"type": "string", "minLength": 1, "maxLength": 500, "pattern": r"\S"},
                "mention_me": {"type": "boolean"}},
             "required": ["action"], "additionalProperties": False},
            self.configure, requires_context=True, cacheable=False)

    def read(self):
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def write(self, jobs):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(jobs, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, self.path)

    async def configure(self, *, context, action, id=None, at=None, delay_minutes=None,
                        repeat="once", mode="reminder", text="", mention_me=False):
        if not context or not context.bot_user_id or not context.user_id:
            return {"error": "missing_context"}
        if context.conversation_type == "group" and not context.group_id:
            return {"error": "missing_group"}
        scope = [context.bot_user_id, context.group_id, context.user_id]
        # Resolve before reading the file: another task can change it during the lookup.
        targets = []
        if action == "create" and AT.search(text):
            if not context.group_id:
                return {"error": "只能在群里@群友。"}
            targets = list(dict.fromkeys(AT.findall(text)))
            error = await mention_error(self.bot_provider(context.bot_user_id), context, text)
            if error:
                return {"error": error}
            if context.user_id in targets:
                mention_me = False
        jobs = self.read()
        mine = {key: job for key, job in jobs.items() if job["scope"] == scope}
        if action == "list":
            return {"tasks": [dict(id=key, **{k: v for k, v in job.items() if k != "scope"})
                              for key, job in sorted(mine.items(), key=lambda item: item[1]["at"])]}
        if action == "cancel":
            if id not in mine:
                return {"error": "not_found", "message": "没有找到这条待办，可能已经执行。"}
            del jobs[id]
            self.write(jobs)
            return {"cancelled": True}
        if not text.strip() or (at is None) == (delay_minutes is None):
            return {"error": "请确认具体时间和要做的事。"}
        current = now()
        try:
            due = (datetime.strptime(at, TIME_FORMAT).replace(tzinfo=LOCAL_TIMEZONE) if at is not None
                   else datetime.fromtimestamp(context.timestamp, LOCAL_TIMEZONE) + timedelta(minutes=delay_minutes))
        except ValueError:
            return {"error": "日期或时间无效，请确认。"}
        if due <= current:
            return {"error": "这个时间已经过去，请确认未来的时间。"}
        job = dict(scope=scope, at=due.isoformat(timespec="seconds"), repeat=repeat,
                   mode=mode, text=text.strip(), mention_me=bool(context.group_id and mention_me))
        if targets:
            job["targets"] = targets
            if mode == "generate":
                job["text"] = AT.sub("", text).strip()
                if not job["text"]:
                    return {"error": "到时要给对方说什么？"}
        for key, previous in mine.items():
            if previous == job:
                return {"created": False, "id": key, "at": job["at"], "repeat": repeat}
        key = uuid4().hex[:12]
        jobs[key] = job
        self.write(jobs)
        return {"created": True, "id": key, "at": job["at"], "repeat": repeat}

    async def start(self):
        if self.worker is None:
            self.worker = asyncio.create_task(self.run())

    async def stop(self):
        tasks = list(self.running.values())
        if self.worker:
            tasks.append(self.worker)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.worker = None
        self.running.clear()

    async def run(self):
        while True:
            try:
                current = now()
                for key, job in self.read().items():
                    if key not in self.running and datetime.fromisoformat(job["at"]) <= current:
                        task = asyncio.create_task(self.deliver(key, job))
                        self.running[key] = task
                        task.add_done_callback(lambda _, k=key: self.running.pop(k, None))
            except Exception as exc:
                record_error("scheduled_tick", exc)
            await asyncio.sleep(2)

    def reserve(self, key, job, current):
        # No await between rechecking cancellation and reserving this occurrence.
        jobs = self.read()
        if jobs.get(key) != job:
            return False
        interval = INTERVALS.get(job["repeat"])
        if interval:
            due = datetime.fromisoformat(job["at"])
            following = due + interval * ((current - due) // interval + 1)
            jobs[key]["at"] = following.isoformat(timespec="seconds")
        else:
            del jobs[key]
        self.write(jobs)
        return True

    async def compose(self, job, context):
        if job["mode"] == "reminder":
            return job["text"]
        try:
            return await run_tools(self.llm, self.read_tools, AgentLimits.from_env(),
                system_prompt=TASK_PROMPT, context=context,
                prompt=f"北京时间 {now():{TIME_FORMAT}}，会话类型 {context.conversation_type}\n约定的任务：{job['text']}")
        except Exception as exc:
            record_error("scheduled_compose", exc)
            return "到约好的时间啦，不过这次我没能准备好答案。"

    async def deliver(self, key, job):
        async with self.slots:
            try:
                current = now()
                due = datetime.fromisoformat(job["at"])
                if due > current:
                    return
                interval = INTERVALS.get(job["repeat"])
                if interval:
                    due += interval * ((current - due) // interval)
                if current - due > GRACE:
                    self.reserve(key, job, current)
                    return
                bot_id, group, owner = job["scope"]
                try:
                    bot = self.bot_provider(bot_id)
                except KeyError:
                    return  # OneBot has not reconnected yet.
                args = dict(user_id=owner, bot_user_id=bot_id, nickname=None,
                            message_id="", timestamp=current.timestamp())
                context = (build_group_conversation_context(group_id=group, **args) if group
                           else build_private_conversation_context(**args))
                context = replace(context, round_id=uuid4().hex)
                text = await self.compose(job, context)
                targets = job.get("targets", [])
                if job["mode"] == "generate":
                    # Only the original request can choose recipients, never a web page.
                    text = AT.sub("", text).strip() or "到约好的时间啦。"
                    prefix = " ".join(f"[at:{uid}]" for uid in targets)
                    text = f"{prefix} {text}".strip()
                mentions = []
                if group and targets:
                    mentions = list(targets)
                    message = [{"type": segment.type, "data": segment.data}
                               for segment in render_mentions(text)]
                    text = mention_text(text)
                else:
                    message = [{"type": "text", "data": {"text": text}}]
                if group and job["mention_me"]:
                    mentions.insert(0, owner)
                    if message[0]["type"] == "text":
                        message[0]["data"]["text"] = " " + message[0]["data"]["text"]
                    else:
                        message.insert(0, {"type": "text", "data": {"text": " "}})
                    message.insert(0, {"type": "at", "data": {"qq": owner}})
                    text = f"[提及用户 QQ:{owner}] " + text
                # A send timeout does not imply QQ rejected the message.
                if not self.reserve(key, job, now()):
                    return
                async with asyncio.timeout(15):
                    if group:
                        result = await bot.call_api("send_group_msg", group_id=int(group), message=message)
                    else:
                        result = await bot.call_api("send_private_msg", user_id=int(owner), message=message)
                await self.record(context=context, content=text, mentioned_user_ids=mentions,
                    message_id=result.get("message_id") if isinstance(result, dict) else None)
            except Exception as exc:
                record_error("scheduled_delivery", exc)
