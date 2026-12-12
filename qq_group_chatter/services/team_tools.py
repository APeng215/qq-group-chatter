"""Persistent, per-group recruitment lists, separate from inferred memories."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from time import monotonic

from qq_group_chatter.agent.tools import AgentTool, setting
from qq_group_chatter.services.group_tools import _get_bot
from qq_group_chatter.observability import record_error


class TeamTools:
    def __init__(self, path=None, bot_provider=None, record_sent_message=None):
        self.path = Path(path or setting("TEAM_ROSTER_PATH", ".mem0/team-rosters.json"))
        self.bot_provider = bot_provider or _get_bot
        self.lock = asyncio.Lock()
        self.last_attempt = {}
        self.record_sent_message = record_sent_message

    def tools(self):
        return [
            AgentTool("weishu_roster", "下次卫戍叫上谁、以后不用喊谁、平时一起玩的有谁。区分长期约定和这局临时来不了。changed=false 表示名单没变，别说刚刚加上或移除。仅在用户明确要求时增删；先搜索群成员确认QQ号，重名先询问。名单不是长期记忆。",
                {"type": "object", "properties": {
                    "action": {"type": "string", "enum": ["list", "add", "remove"]},
                    "user_id": {"type": "string", "pattern": "^[0-9]+$", "maxLength": 20}},
                 "required": ["action"], "additionalProperties": False}, self.roster, requires_context=True, cacheable=False),
            AgentTool("weishu_summon", "仅当本轮用户明确要求召集卫戍协议队友时调用。向当前群发送真正的@消息；每次召集仅调用一次，不自动重试。成功只表示已喊人，不代表有人答应来。若有人没喊到，简短说明。不要再发一遍召集文字。",
                {"type": "object", "properties": {}, "additionalProperties": False}, self.summon, requires_context=True),
        ]

    @staticmethod
    def _scope(context):
        if context is None or getattr(context, "conversation_type", None) != "group":
            return None
        if not context.group_id or not context.bot_user_id:
            return None
        return str(context.group_id)

    def _read(self):
        if not self.path.exists():
            return {}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or any(not isinstance(v, dict) for v in data.values()):
            raise ValueError("Invalid team roster file")
        return data

    def _write(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, self.path)

    async def roster(self, *, context, action, user_id=None):
        group = self._scope(context)
        if group is None:
            return {"error": "group_only"}
        if action != "list" and user_id is None:
            return {"error": "user_id_required", "message": "先查找并确认目标成员。"}
        async with self.lock:
            data = self._read()
            members = data.get(group, {})
            previous = members.get(user_id)
            if action == "add":
                if user_id == str(context.bot_user_id):
                    return {"error": "cannot_add_bot"}
                bot = self.bot_provider(context.bot_user_id)
                available = await bot.call_api("get_group_member_list", group_id=int(group))
                member = next((m for m in available if str(m.get("user_id")) == user_id), None)
                if member is None:
                    return {"error": "not_a_group_member"}
                if len(members) >= 20 and user_id not in members:
                    return {"error": "roster_full", "message": "每群名单最多20人。"}
                members[user_id] = str(member.get("card") or member.get("nickname") or user_id)[:200]
            elif action == "remove":
                members.pop(user_id, None)
            if action != "list":
                data[group] = members
                self._write(data)
            change = {}
            if action != "list":
                change = {"changed": (previous is None) if action == "add" else (previous is not None),
                          "nickname": members.get(user_id, previous)}
            return {**change, "members": [{"user_id": uid, "nickname": name} for uid, name in members.items()],
                    "total": len(members), "action": action}

    async def summon(self, *, context):
        group = self._scope(context)
        if group is None:
            return {"error": "group_only"}
        async with self.lock:
            members = self._read().get(group, {})
            if not members:
                return {"error": "empty_roster", "message": "名单为空，请先让用户指定队友并添加。"}
            now = monotonic()
            if now - self.last_attempt.get(group, float("-inf")) < 60:
                return {"error": "cooldown", "message": "本群刚尝试过召集，请60秒后再试，避免重复@。"}
            bot = self.bot_provider(context.bot_user_id)
            available = await bot.call_api("get_group_member_list", group_id=int(group))
            present = {str(m["user_id"]) for m in available}
            targets = [uid for uid in members if uid in present and uid != str(context.bot_user_id)]
            skipped = [uid for uid in members if uid not in targets]
            if not targets:
                return {"error": "no_available_members", "skipped_user_ids": skipped}
            message = []
            for uid in targets:
                message.extend([{"type": "at", "data": {"qq": uid}}, {"type": "text", "data": {"text": " "}}])
            invitation = "卫戍协议开一局？有空的来呀～"
            message.append({"type": "text", "data": {"text": invitation}})
            # Mark before sending: a timeout may mean QQ accepted the message.
            self.last_attempt[group] = now
            result = await bot.call_api("send_group_msg", group_id=int(group), message=message)
            recording_failed = False
            if self.record_sent_message is not None:
                try:
                    await self.record_sent_message(context=context,
                        content=" ".join(f"[提及用户 QQ:{uid}]" for uid in targets) + " " + invitation,
                        message_id=result.get("message_id") if isinstance(result, dict) else None,
                        mentioned_user_ids=targets)
                except Exception as exc:
                    record_error("team_message_record", exc)
                    recording_failed = True
            return {"sent": True, "mentioned_user_ids": targets,
                    "skipped_names": [members[uid] for uid in skipped], "skipped_user_ids": skipped,
                    "recording_failed": recording_failed,
                    "message_id": result.get("message_id") if isinstance(result, dict) else None}
