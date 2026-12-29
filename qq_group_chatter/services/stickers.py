"""Per-group sticker collection. No image data goes into conversation memory."""
from __future__ import annotations

import asyncio
import json
from functools import partial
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

    async def inventory(self, *, context):
        room = scope(context)
        if not room or not self.images.enabled:
            return {"error": "当前无法使用群表情"}
        with self.db() as db:
            rows = db.execute("SELECT rowid,meaning FROM stickers WHERE room=? ORDER BY rowid", (room,))
            items = [{"id": key, "meaning": meaning} for key, meaning in rows]
        return {"total": len(items), "items": items}

    def picture(self, room, key):
        with self.db() as db:
            return db.execute("SELECT picture FROM stickers WHERE room=? AND rowid=?", (room, key)).fetchone()[0]

    async def react(self, *, context, fallback, intent="", caption="", ids=None, send_all=False):
        catalog = await self.inventory(context=context)
        if not catalog.get("items"):
            return {"available": False}
        available = {item["id"] for item in catalog["items"]}
        if send_all:
            ids = [item["id"] for item in catalog["items"]]
        elif ids is None:
            msg = await self.history.get_message(context.conversation_id, context.message_id)
            result = await self.understand("choose", {"当前发言": msg.content if msg else "",
                "想表达": intent, "配文": caption, "本群收藏": catalog["items"]}, [])
            ids = result.get("ids")
        if not ids or not isinstance(ids, list) or any(type(i) is not int or i not in available for i in ids):
            return {"available": False}
        return StickerReply(caption.strip(), fallback.strip(),
                            tuple(partial(self.picture, scope(context), key) for key in ids))

    def tools(self):
        def tool(name, desc, props, required, handler):
            return AgentTool(name, desc, {"type":"object", "properties":props, "required":required,
                "additionalProperties":False}, handler, requires_context=True, group_only=True, cacheable=False)
        text = {"type":"string", "minLength":1, "maxLength":300, "pattern":r"\S"}
        return [
            tool("sticker_collect", "仅群友明确让你收藏或教你用表情时，收藏随本条发来或直接引用的图片。hint 填群友教的用法，position 是原消息内从1起的位置。不要猜选历史图片。",
                 {"hint":text,"position":{"type":"integer","minimum":1}}, [], self.collect),
            tool("sticker_list", "查询当前群表情库存总数及全部编号和含义。编号仅用于选图。", {}, [], self.inventory),
            tool("sticker_react", "把表情加入本轮回复。按 sticker_list 的 ids 顺序选图，或 send_all=true 发全部；也可只写 intent 让模型按语境选。可继续选图或使用其他工具。fallback 是所有图片发送失败时的文字。",
                 {"intent":text,"caption":text,"fallback":text,"send_all":{"type":"boolean"},
                  "ids":{"type":"array","items":{"type":"integer"},"minItems":1}}, ["fallback"], self.react),
        ]
