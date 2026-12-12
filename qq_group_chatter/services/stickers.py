"""Per-group sticker collection. No image data goes into conversation memory."""
from __future__ import annotations

import asyncio
import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path
from time import time

from qq_group_chatter.agent.tools import AgentTool
from qq_group_chatter.models import ImageSnapshot, VisualImage, StickerReply
from qq_group_chatter.observability import record_error
from qq_group_chatter.prompt_loader import load_prompt


def scope(context):
    if context.conversation_type == "group" and context.bot_user_id and context.group_id:
        return f"{context.bot_user_id}:{context.group_id}"


def similarity(a, b):
    if len(a) != len(b):
        return -1
    return sum(x*y for x, y in zip(a, b)) / max(math.hypot(*a)*math.hypot(*b), 1e-9)


class Stickers:
    def __init__(self, path, images, history, llm, embedder, *, auto=True, limit=500):
        self.path = Path(path)
        self.images, self.history, self.llm, self.embedder = images, history, llm, embedder
        self.auto, self.limit = auto, max(1, limit)
        self.queue = asyncio.Queue(maxsize=32)
        self.worker = None
        self.pending = set()
        self.rejected = {}

    def db(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=1, isolation_level=None)
        db.execute("""CREATE TABLE IF NOT EXISTS stickers(
            room TEXT, hash TEXT, mime TEXT, picture BLOB, meaning TEXT, vector TEXT,
            seen INTEGER, learned REAL, sent REAL DEFAULT 0, PRIMARY KEY(room,hash))""")
        return closing(db)

    async def start(self):
        if self.auto and self.worker is None:
            self.worker = asyncio.create_task(self.run())

    async def stop(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            self.worker = None

    def observe(self, context, message):
        room = scope(context)
        if not room or not self.auto or not self.images.enabled:
            return
        for a in message.attachments:
            key = (room, a.resource_id)
            if a.is_sticker and a.status == "ready" and key not in self.pending and not self.queue.full():
                self.pending.add(key)
                self.queue.put_nowait((context, message, a))

    async def run(self):
        while True:
            ctx, msg, attachment = await self.queue.get()
            try:
                # Give the next couple of messages a chance to clarify the joke.
                await asyncio.sleep(max(0, min(5, msg.timestamp + 5 - time())))
                async with asyncio.timeout(45):
                    key = (scope(ctx), attachment.resource_id)
                    if self.rejected.get(key, 0) < time():
                        result = await self.learn(ctx, msg, attachment)
                        if "error" in result:
                            if len(self.rejected) >= 1000:
                                self.rejected.pop(next(iter(self.rejected)))
                            self.rejected[key] = time() + 3600
            except Exception as exc:
                record_error("sticker_learn", exc)
            finally:
                self.pending.discard((scope(ctx), attachment.resource_id))
                self.queue.task_done()

    async def understand(self, operation, data, pictures):
        snapshot = ImageSnapshot(enabled=True, max_images=self.images.max_images, images=pictures,
            attachments=[{"resource_id": p.resource_id, "input_index": i, "status": "sent"}
                         for i, p in enumerate(pictures, 1)])
        raw = await self.llm.ainvoke(json.dumps(data, ensure_ascii=False),
            system_prompt=load_prompt(f"sticker_{operation}.txt"), image_snapshot=snapshot,
            response_format={"type": "json_object"}, trace_context={"component": "stickers", "operation": operation})
        return json.loads(raw)

    async def vector(self, text):
        return [float(x) for x in await asyncio.to_thread(self.embedder.embed, text)]

    async def nearby(self, ctx, msg):
        history = await self.history.get_recent(ctx.conversation_id, 100)
        index = next((i for i, m in enumerate(history) if m.message_id == msg.message_id), None)
        if index is None:
            return [msg.content[:250]]
        return [m.content[:250] for m in history[max(0, index-5):index+3]
                if abs(m.timestamp-msg.timestamp) <= 600]

    async def learn(self, ctx, msg, a, hint=""):
        room, rid = scope(ctx), a.resource_id
        with self.db() as db:
            old = db.execute("SELECT meaning,learned FROM stickers WHERE room=? AND hash=?", (room,rid)).fetchone()
            if old and not hint and time()-old[1] < 3600:
                db.execute("UPDATE stickers SET seen=seen+1 WHERE room=? AND hash=?", (room,rid))
                return {"saved": True, "existing": True}
            if not old and db.execute("SELECT count(*) FROM stickers WHERE room=?", (room,)).fetchone()[0] >= self.limit:
                return {"error": "这个群的表情收藏已满"}
        resource = self.images.read_resource(rid) if rid else None
        if not resource:
            return {"error": "没拿到原图"}
        picture = VisualImage(rid, resource[1], resource[0])
        result = await self.understand("learn", {"附近对话": await self.nearby(ctx, msg),
            "群友说明": hint, "原有理解": old[0] if old else ""}, [picture])
        meaning = result.get("meaning")
        if result.get("safe") is not True or not isinstance(meaning, str) or not meaning.strip():
            return {"error": "这张不适合当作群表情收藏"}
        meaning = meaning[:400]
        vector = await self.vector(meaning)
        with self.db() as db:
            if not old and db.execute("SELECT count(*) FROM stickers WHERE room=?", (room,)).fetchone()[0] >= self.limit:
                return {"error": "这个群的表情收藏已满"}
            db.execute("""INSERT INTO stickers(room,hash,mime,picture,meaning,vector,seen,learned)
                VALUES(?,?,?,?,?,?,1,?) ON CONFLICT(room,hash) DO UPDATE SET
                meaning=excluded.meaning,vector=excluded.vector,seen=seen+1,learned=excluded.learned""",
                (room,rid,picture.media_type,picture.data,meaning,json.dumps(vector),time()))
        return {"saved": True, "meaning": meaning}

    async def collect(self, *, context, hint="", position=None):
        if not scope(context) or not self.images.enabled:
            return {"error": "当前无法收藏群表情"}
        msg = await self.history.get_message(context.conversation_id, context.message_id)
        if (not msg or not msg.attachments) and context.reply_to_message_id:
            msg = await self.history.get_message(context.conversation_id, context.reply_to_message_id)
        if not msg or not msg.attachments:
            return {"error": "请发来或引用要收藏的图"}
        if len(msg.attachments) > 1 and position is None:
            return {"error": "有多张图，请确认要哪张"}
        a = next((a for a in msg.attachments if a.position == (position or 1)), None)
        if not a or a.status != "ready":
            return {"error": "没拿到这张图"}
        return await self.learn(context, msg, a, hint)

    async def react(self, *, context, intent, fallback, caption=""):
        room = scope(context)
        if not room or not self.images.enabled or not fallback.strip():
            return {"error": "请只用文字回答"}
        with self.db() as db:
            rows = db.execute("SELECT hash,meaning,vector,seen,learned,sent FROM stickers WHERE room=?", (room,)).fetchall()
        eligible = [r for r in rows if time()-r[4] > 120 and time()-r[5] > 3600]
        if not eligible or any(time()-r[5] < 180 for r in rows):
            return {"available": False}
        msg = await self.history.get_message(context.conversation_id, context.message_id)
        if not msg:
            return {"available": False}
        nearby = await self.nearby(context, msg)
        recent = await self.history.get_recent(context.conversation_id, 12)
        exclude = {a.resource_id for m in recent if time()-m.timestamp < 600 for a in m.attachments}
        query = await self.vector(intent + " " + msg.content[:200])
        eligible = [r for r in eligible if r[0] not in exclude]
        eligible.sort(key=lambda r: similarity(query,json.loads(r[2])) + min(r[3],10)*0.003, reverse=True)
        choices = eligible[:min(5,self.images.max_images)]
        if not choices:
            return {"available": False}
        with self.db() as db:
            pictures = [VisualImage(r[0], *db.execute("SELECT mime,picture FROM stickers WHERE room=? AND hash=?",
                        (room,r[0])).fetchone()) for r in choices]
        result = await self.understand("choose", {"附近对话": nearby, "当前发言": msg.content[:500],
            "想表达": intent, "配文": caption, "候选含义": [r[1] for r in choices]}, pictures)
        index = result.get("choice")
        if type(index) is not int or not 1 <= index <= len(choices):
            return {"available": False}
        pic = pictures[index-1]
        latest = await self.history.get_recent(context.conversation_id, 12)
        if any(a.resource_id == pic.resource_id for m in latest if time()-m.timestamp < 600 for a in m.attachments):
            return {"available": False}
        with self.db() as db:
            # Reserve before returning to the sender, including concurrent replies.
            stamp = time()
            updated = db.execute("""UPDATE stickers SET sent=? WHERE room=? AND hash=? AND sent<?
                AND NOT EXISTS (SELECT 1 FROM stickers WHERE room=? AND sent>?)""",
                (stamp,room,pic.resource_id,stamp-3600,room,stamp-180))
            if not updated.rowcount:
                return {"available": False}
        return StickerReply(caption.strip(), fallback.strip(), pic.data)

    def tools(self):
        def tool(name, desc, props, required, handler):
            return AgentTool(name, desc, {"type":"object", "properties":props, "required":required,
                "additionalProperties":False}, handler, requires_context=True, cacheable=False)
        text = {"type":"string", "minLength":1, "maxLength":300, "pattern":r"\S"}
        return [
            tool("sticker_collect", "仅群友明确让你收藏或教你用表情时，收藏随本条发来或直接引用的图片。hint 填群友教的用法，position 是原消息内从1起的位置。不要猜选历史图片。",
                 {"hint":text,"position":{"type":"integer","minimum":1}}, [], self.collect),
            tool("sticker_react", "仅轻松玩梗时偶尔用本群表情接话，严肃、求助、伤心、办事时不用。单独作为最后一步调用。intent 写情绪和接梗意图，caption 可选，省略则只发图，fallback 必填发送失败时的自然文字回复。没合适的就直接用文字，不重试也不解释选图。",
                 {"intent":text,"caption":text,"fallback":text}, ["intent","fallback"], self.react),
        ]
