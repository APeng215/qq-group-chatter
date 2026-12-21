"""Conversation-scoped scheduled replies, persisted separately from chat memory."""
from __future__ import annotations

import asyncio
from collections import deque
import json
import os
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from qq_group_chatter.agent.limits import AgentLimits
from qq_group_chatter.services.scheduled_generation import generate_task_text
from qq_group_chatter.agent.tools import AgentTool, ToolRegistry, setting
from qq_group_chatter.models import build_group_conversation_context, build_private_conversation_context
from qq_group_chatter.observability import case_context, hash_identifier, log_event, record_error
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
        self.waiting = set()
        self.recent = {}
        self.slots = asyncio.Semaphore(4)

    def tool(self):
        return AgentTool("scheduled_task",
            "实际设置或修改报时、提醒、到时创作与查询。每条任务独立，按事项、对象和时间选 id。口头答应不能生效。create 必填 text 和时间。"
            "at 是北京时间 YYYY-MM-DD HH:MM，delay_minutes 是从现在起几分钟，二选一。"
            "repeat 默认 once，daily 每天，weekly 每周。mode 默认 reminder（text 是到点原样发出的自然话语），"
            "generate 表示到时才创作或查询，text 写清独立任务和地点等必要条件。"
            "群里提醒本人可用 mention_me=true。提醒其他群友时先确认身份，在 text 中写 [at:实际QQ号]，可多人，届时真实@。"
            "群内所有人共享任务，私聊独立。list 查看当前会话全部待办。update 修改、cancel 取消，均需 list 返回的 id。"
            "update 只传要改的字段，默认保留原提醒对象。改对象用含新[at:QQ号]的 text，改为提醒当前发言者用 mention_me=true，取消所有提及用 mention_me=false。",
            {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["create", "list", "update", "cancel"]},
                "id": {"type": "string", "pattern": "^[a-f0-9]{12}$"},
                "at": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$"},
                "delay_minutes": {"type": "integer", "minimum": 1, "maximum": 525600},
                "repeat": {"type": "string", "enum": ["once", "daily", "weekly"]},
                "mode": {"type": "string", "enum": ["reminder", "generate"]},
                "text": {"type": "string", "minLength": 1, "maxLength": 500, "pattern": r"\S"},
                "mention_me": {"type": "boolean"}},
             "required": ["action"], "additionalProperties": False},
            self.configure, requires_context=True, cacheable=False, snapshot=self.snapshot)

    @staticmethod
    def _scope_key(scope):
        bot, group, creator = scope
        return (bot, group, None if group else creator)

    def _visible(self, jobs, scope):
        key = self._scope_key(scope)
        return {k: job for k, job in jobs.items() if self._scope_key(job["scope"]) == key}

    @staticmethod
    def _summary(key, job):
        targets = list(job.get("targets", []))
        if job["mention_me"]:
            targets.insert(0, job["scope"][2])
        return {"id": key, "at": job["at"], "repeat": job["repeat"], "mode": job["mode"],
                "text": mention_text(job["text"]), "targets": targets, "creator_user_id": job["scope"][2]}

    def snapshot(self, context):
        if (not context or not context.bot_user_id or not context.user_id or
                (context.conversation_type == "group" and not context.group_id)):
            return {"status": "unavailable"}
        scope = [context.bot_user_id, context.group_id if context.conversation_type == "group" else None,
                 context.user_id]
        try:
            visible = self._visible(self.read(), scope)
            pending = [self._summary(key, job) for key, job in
                       sorted(visible.items(), key=lambda pair: pair[1]["at"])]
            recent = list(self.recent.get(self._scope_key(scope), ()))
            return {"status": "ok", "pending": pending, "next_at": pending[0]["at"] if pending else None,
                    "recent_since_start": recent}
        except Exception as exc:
            record_error("scheduled_snapshot", exc)
            return {"status": "unavailable"}

    def _remember_delivery(self, key, job, due, status):
        log_event("task_delivery", due=due.isoformat(), result=status)
        recent = self.recent.setdefault(self._scope_key(job["scope"]), deque(maxlen=5))
        recent.append(dict(self._summary(key, job), at=due.isoformat(timespec="seconds"),
                           observed_at=now().isoformat(timespec="seconds"), status=status))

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
                        repeat=None, mode=None, text=None, mention_me=None):
        def reject(reason, error, **extra):
            log_event("task_rejected", reason=reason)
            return {"error": error, **extra}

        if not context or not context.bot_user_id or not context.user_id:
            return reject("missing_context", "missing_context")
        group = context.group_id if context.conversation_type == "group" else None
        if context.conversation_type == "group" and not group:
            return reject("missing_group", "missing_group")
        scope = [context.bot_user_id, group, context.user_id]
        # Keep the third field as the original creator for existing reminders.
        # In private chats it also identifies the destination.
        jobs = self.read()
        visible = self._visible(jobs, scope)
        if action == "list":
            log_event("task_list", count=len(visible))
            return {"tasks": [dict(id=key, creator_user_id=job["scope"][2],
                                   **{k: v for k, v in job.items() if k != "scope"})
                              for key, job in sorted(visible.items(), key=lambda item: item[1]["at"])]}
        if action in ("update", "cancel") and id not in visible:
            return reject("not_found", "not_found", message="没有找到这条待办，可能已经执行。")
        if action == "cancel":
            del jobs[id]
            self.write(jobs)
            log_event("task_changed", action="cancel", task_id=id, previous_at=visible[id]["at"])
            return {"cancelled": True}

        old = visible[id] if action == "update" else None
        job = old.copy() if old else dict(scope=scope, repeat="once", mode="reminder", mention_me=False)
        if at is not None and delay_minutes is not None:
            return reject("conflicting_times", "请只指定一个时间。")
        if at is not None or delay_minutes is not None:
            try:
                due = (datetime.strptime(at, TIME_FORMAT).replace(tzinfo=LOCAL_TIMEZONE) if at is not None
                       else datetime.fromtimestamp(context.timestamp, LOCAL_TIMEZONE) + timedelta(minutes=delay_minutes))
            except ValueError:
                return reject("invalid_time", "日期或时间无效，请确认。")
            if due <= now():
                return reject("past_time", "这个时间已经过去，请确认未来的时间。")
            job["at"] = due.isoformat(timespec="seconds")
        if repeat is not None:
            job["repeat"] = repeat
        if mode is not None:
            job["mode"] = mode
        if text is not None:
            job["text"] = text.strip()
        if not job.get("text") or "at" not in job:
            return reject("missing_time_or_text", "请确认具体时间和要做的事。")

        targets = list(dict.fromkeys(AT.findall(text or "")))
        if targets:
            if not group:
                return reject("private_mention", "只能在群里@群友。")
            error = await mention_error(self.bot_provider(context.bot_user_id), context, text)
            if error:
                return reject("mention_lookup", error)
            # Other members may have changed this or another job during lookup.
            jobs = self.read()
            if old and jobs.get(id) != old:
                return reject("changed", "任务已经变化，请重新查看。")
        if targets or mention_me is not None:
            job.pop("targets", None)
            job["mention_me"] = False
            if not targets:
                job["text"] = AT.sub("", job["text"]).strip()
            if group and mention_me and context.user_id not in targets:
                if job["scope"][2] == context.user_id:
                    job["mention_me"] = True
                else:
                    targets.insert(0, context.user_id)
            if targets:
                job["targets"] = targets
        if job["mode"] == "generate":
            job["text"] = AT.sub("", job["text"]).strip()
        if not job["text"]:
            return reject("empty_text", "到时要给对方说什么？")

        if old:
            if old != job:
                jobs[id] = job
                self.write(jobs)
            log_event("task_changed", action="update", task_id=id, previous_at=old["at"],
                      at=job["at"], repeat=job["repeat"], changed=old != job,
                      changed_fields=sorted(k for k in old.keys() | job.keys() if old.get(k) != job.get(k)))
            return {"updated": old != job, "id": id, "at": job["at"], "repeat": job["repeat"]}
        for key, previous in jobs.items():
            if previous == job:
                log_event("task_changed", action="create", task_id=key, changed=False, at=job["at"])
                return {"created": False, "id": key, "at": job["at"], "repeat": job["repeat"]}
        key = uuid4().hex[:12]
        jobs[key] = job
        self.write(jobs)
        log_event("task_changed", action="create", task_id=key, changed=True, at=job["at"],
                  repeat=job["repeat"], mode=job["mode"], targets=len(job.get("targets", [])) + int(job["mention_me"]))
        return {"created": True, "id": key, "at": job["at"], "repeat": job["repeat"]}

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
        initial = True
        while True:
            try:
                current = now()
                jobs = self.read()
                if initial:
                    initial = False
                    for key, job in jobs.items():
                        log_event("task_loaded", task_id=key, at=job["at"], mode=job["mode"],
                                  repeat=job["repeat"], **self._log_scope(job))
                self.waiting.intersection_update(jobs)
                for key, job in jobs.items():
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
        log_event("task_reserved", next_at=jobs[key]["at"] if interval else None)
        return True

    async def compose(self, job, context):
        if job["mode"] == "reminder":
            return job["text"]
        try:
            return await generate_task_text(self.llm, self.read_tools, AgentLimits.from_env(),
                system_prompt=TASK_PROMPT, context=context,
                prompt=f"北京时间 {now():{TIME_FORMAT}}，会话类型 {context.conversation_type}\n约定的任务：{job['text']}")
        except Exception as exc:
            record_error("scheduled_compose", exc)
            return "到约好的时间啦，不过这次我没能准备好答案。"

    @staticmethod
    def _log_scope(job):
        bot_id, group, owner = job["scope"]
        conversation = f"qq_group:{group}" if group else f"qq_private:{owner}"
        return dict(conversation_id_hash=hash_identifier(conversation), bot_id_hash=hash_identifier(bot_id))

    async def deliver(self, key, job):
        with case_context(round_id=uuid4().hex, task_id=key, source="scheduler", **self._log_scope(job)) as fields:
            await self._deliver(key, job, fields["round_id"])

    async def _deliver(self, key, job, round_id):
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
                    if self.reserve(key, job, current):
                        self._remember_delivery(key, job, due, "skipped_expired")
                    return
                bot_id, group, owner = job["scope"]
                try:
                    bot = self.bot_provider(bot_id)
                except KeyError:
                    if key not in self.waiting:
                        log_event("task_waiting_for_bot", due=due.isoformat())
                        self.waiting.add(key)
                    return
                self.waiting.discard(key)
                log_event("task_started", due=due.isoformat(), mode=job["mode"],
                          delay_seconds=round((current - due).total_seconds(), 2))
                args = dict(user_id=owner, bot_user_id=bot_id, nickname=None,
                            message_id="", timestamp=current.timestamp())
                context = (build_group_conversation_context(group_id=group, **args) if group
                           else build_private_conversation_context(**args))
                context = replace(context, round_id=round_id)
                text = await self.compose(job, context)
                targets = job.get("targets", [])
                if job["mode"] == "generate":
                    # Only the original request can choose recipients, never a web page.
                    text = AT.sub("", text).strip() or "到约好的时间啦。"
                # A text-only edit may omit the original inline tags.
                inline = AT.findall(text)
                prefix = " ".join(f"[at:{uid}]" for uid in targets if uid not in inline)
                if prefix:
                    text = f"{prefix} {text}"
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
                    log_event("task_delivery", result="changed_or_cancelled")
                    return
                try:
                    async with asyncio.timeout(15):
                        if group:
                            result = await bot.call_api("send_group_msg", group_id=int(group), message=message)
                        else:
                            result = await bot.call_api("send_private_msg", user_id=int(owner), message=message)
                except Exception:
                    self._remember_delivery(key, job, due, "send_unconfirmed")
                    raise
                with case_context(sent_id_hash=hash_identifier(result.get("message_id") if isinstance(result, dict) else None),
                                  mentions=len(mentions)):
                    self._remember_delivery(key, job, due, "sent")
                await self.record(context=context, content=text, mentioned_user_ids=mentions,
                    message_id=result.get("message_id") if isinstance(result, dict) else None)
            except Exception as exc:
                record_error("scheduled_delivery", exc)
