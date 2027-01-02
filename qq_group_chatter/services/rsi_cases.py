"""Resolve a real OneBot receipt locally. Never expose a trace reader to chat."""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import re
import sqlite3
import time

from ..agent.tools import AgentTool
from ..observability import hash_identifier
from ..telemetry import project as safe_fields
from .mac_queue import RESULTS
from .rsi_live import DELIVERY

KINDS = {"reply_part_sent", "search_notice_sent", "image_sent", "sticker_sent", "repeat_sent"}
EMPTY = {"type": "object", "properties": {}, "additionalProperties": False}


def reader(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2))


def historical(logs, sent):
    # Older text receipts predate the telemetry projection. Filter before parsing.
    for path in logs.glob("cases*.jsonl"):
        with path.open("rb") as stream:
            for line in stream:
                if sent.encode() in line:
                    try:
                        row = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(row, dict) and row.get("sent_id_hash") == sent:
                        yield row


def inspect_receipt(logs, trace, ctx):
    quote = ctx.quoted_message
    if not (quote and quote.user_id == ctx.bot_user_id and quote.message_id == ctx.reply_to_message_id):
        return None
    sent = hash_identifier(quote.message_id)

    def matches(rows):
        return {(r["round_id"], r["event"], r.get("part") or r.get("index")): r for r in rows
                if r.get("event") in KINDS and re.fullmatch("[a-f0-9]{32}", r.get("round_id") or "")
                and r.get("bot_id_hash") == hash_identifier(ctx.bot_user_id)
                and r.get("conversation_id_hash") == hash_identifier(ctx.conversation_id)}

    with reader(logs / "observability.sqlite3") as db:
        rows = db.execute("SELECT data FROM events WHERE json_extract(data,'$.sent_id_hash')=?", (sent,))
        receipts = matches(json.loads(data) for data, in rows)
        if not receipts:
            receipts = matches(historical(logs, sent))
        if len(receipts) != 1:
            return None
        (rid, kind, part), receipt = receipts.popitem()
        events = [safe_fields(json.loads(data)) for data, in db.execute(
            "SELECT data FROM events WHERE round_id=? ORDER BY t,id", (rid,))]
    counts = Counter(e["event"] for e in events if "event" in e)
    tools = Counter((e.get("tool"), e.get("result")) for e in events if e.get("event") == "tool_finished")
    result = dict(round=rid, receipt=sent, kind=kind, part=part, revision=safe_fields(receipt).get("revision"),
                  sent={k: counts[k] for k in sorted(KINDS) if counts[k]},
                  tools=[dict(name=n, result=r, count=c) for (n, r), c in tools.items()],
                  errors=sorted({e["error_type"] for e in events if e.get("error_type")}),
                  model_calls=sum(e.get("event") == "model_started" and e.get("component") == "chat_agent" for e in events))
    # Compare just the quoted text, never return prompts, reasoning, tool arguments or other messages.
    if trace and trace.is_file() and quote.content:
        try:
            with reader(trace) as db:
                calls, found = db.execute("""SELECT count(*),max(instr(metadata->>'$.response_text',?)>0)
                    FROM traces WHERE metadata->>'$.round_id'=? AND metadata->>'$.component'='chat_agent'""",
                    (quote.content, rid)).fetchone()
            if calls and found is not None:
                result.update(retained_calls=calls, quote_in_retained_model_text=bool(found))
        except sqlite3.Error:
            pass  # Optional trace retention is independent from receipt attribution.
    return result


class BadCases:
    def __init__(self, live, logs=Path("logs"), trace=None):
        self.live, self.logs, self.trace = live, logs, trace
        self.discussions = {}

    def scope(self, ctx):
        if ctx.scheduled_task_id or not ctx.bot_user_id:
            return None
        if ctx.conversation_type != "group" and int(ctx.user_id) != self.live.admin_id:
            return None
        return ctx.bot_user_id, ctx.conversation_id, ctx.user_id

    def active(self, ctx):
        deadline, case = self.discussions.get(self.scope(ctx), (0, None))
        if deadline > self.live.clock() and (not ctx.reply_to_message_id or
                (ctx.quoted_message and ctx.quoted_message.user_id == ctx.bot_user_id
                 and ctx.quoted_message.message_id == ctx.reply_to_message_id
                 and hash_identifier(ctx.reply_to_message_id) == case["receipt"])):
            return case

    async def inspect(self, *, context):
        scope = self.scope(context)
        if not scope:
            return {"error": "unavailable"}
        now = self.live.clock()
        self.discussions = {k: v for k, v in self.discussions.items() if v[0] > now}
        if context.reply_to_message_id:
            self.discussions.pop(scope, None)
            case = await asyncio.to_thread(inspect_receipt, self.logs, self.trace, context)
        else:
            case = self.active(context)
        if not case:
            return {"error": "请直接引用本会话中神奈发出的出错回复，无法唯一定位。"}
        self.discussions[scope] = (now + 900, case)
        return case

    def plans(self, context):
        return [p for p in self.live.visible(context) if p.target == "project" and p.feature.case]

    def snapshot(self, ctx):
        if not self.scope(ctx):
            return {}
        return {"已定位": bool(self.active(ctx)),
                "待确认": [dict(version=p.version, brief=p.presentation.brief) for p in self.plans(ctx)]}

    async def submit(self, *, context, project, presentation, revise=None):
        if not self.scope(context):
            return {"error": "unavailable"}
        case = self.active(context)
        if revise is not None:
            plan = next((p for p in self.plans(context) if p.version == revise), None)
            if not plan:
                return {"error": "unknown_version"}
            evidence = plan.feature.case
            if context.reply_to_message_id:
                private = context.conversation_type == "private"
                bindings = self.live.previews if private else self.live.group_previews
                recipient = self.live.admin_id if private else int(context.group_id)
                ref = bindings.get((plan.bot, recipient, int(context.reply_to_message_id)))
                if not case and ref != (plan.id, plan.version, plan.digest()):
                    return {"error": "wrong_reference"}
            if case and json.loads(evidence)["round"] != case["round"]:
                return {"error": "different_case"}
        elif case:
            evidence = json.dumps(case, ensure_ascii=False, separators=(",", ":"))
            for plan in self.plans(context):
                if json.loads(plan.feature.case)["round"] == case["round"] and json.loads(plan.feature.case)["receipt"] == case["receipt"]:
                    return {"error": "已有待确认方案，修改请用 revise", "version": plan.version}
        else:
            return {"error": "inspect_reply_required"}
        return await self.live.propose(context=context, project=dict(project, case=evidence),
                                       presentation=presentation, revise=revise)

    def history(self, ctx, offset):
        with reader(self.live.delivery.queue.path) as db:
            return db.execute("""SELECT version, state, expires, result, body->>'$.published',
                body->>'$.spec.name' FROM jobs WHERE bot=? AND owner=? AND body->>'$.spec.case' IS NOT NULL
                AND (? OR body->>'$.group_hash'=?) ORDER BY rowid DESC LIMIT 11 OFFSET ?""",
                (int(ctx.bot_user_id), self.live.admin_id, ctx.conversation_type == "private",
                 hash_identifier(ctx.group_id), offset)).fetchall()

    async def status(self, *, context, offset=0):
        if not self.scope(context):
            return {"error": "unavailable"}
        rows = await asyncio.to_thread(self.history, context, offset)
        items = []
        for version, state, expires, result, pushed, name in rows[:10]:
            stage = ("补丁已推送，等待上线核验" if pushed else "已通过测试，待推送" if state == "prepared"
                     else "执行中" if expires > time.time() else "等待 Mac 领取")
            items.append(dict(version=version, name=name, status=RESULTS[result] if result else stage))
        return {**self.snapshot(context), "已确认": items, "next_offset": offset+10 if len(rows) > 10 else None}

    def tools(self):
        yield AgentTool("inspect_reply", "核对本次引用的神奈异常回复及当轮执行记录，后续可接着讨论。"
                        "只作诊断，不代表同意修改。", EMPTY, self.inspect, requires_context=True, cacheable=False)
        template = next(t for t in self.live.tools() if t.name == "rsi_project")
        yield replace(template, name="submit_fix", execute=self.submit, snapshot=self.snapshot,
                      description="只为已定位的异常回复提修复方案。project 描述合成复现场景、实际与预期、"
                      "验收条件，禁止真实聊天、个人信息、凭据、命令或权限系统网络变更。修改传 revise。" + DELIVERY)
        yield AgentTool("fix_status", "查询本会话修复进展，负责人私聊可查全部，更多用 next_offset 续查。",
                        dict(EMPTY, properties={"offset": {"type": "integer", "minimum": 0}}),
                        self.status, requires_context=True, cacheable=False)
