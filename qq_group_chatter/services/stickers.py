"""Per-group sticker collection. No image data goes into conversation memory."""
from __future__ import annotations

import asyncio
import json
import hashlib
import heapq
import math
from types import SimpleNamespace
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
    def __init__(self, path, images, history, llm, embedder, *, auto=True, limit=0):
        self.path = Path(path)
        self.images, self.history, self.llm, self.embedder = images, history, llm, embedder
        self.auto, self.limit = auto, max(0, limit)
        self.queue = asyncio.Queue()
        self.worker = None
        self.pending = set()


    def db(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=1, isolation_level=None)
        db.execute("""CREATE TABLE IF NOT EXISTS stickers(
            room TEXT, hash TEXT, mime TEXT, picture BLOB, meaning TEXT, vector TEXT,
            seen INTEGER, learned REAL, sent REAL DEFAULT 0, PRIMARY KEY(room,hash))""")
        db.execute("CREATE INDEX IF NOT EXISTS stickers_room ON stickers(room)")
        db.execute("""CREATE TABLE IF NOT EXISTS learning(
            room TEXT, conversation TEXT, mid TEXT, hash TEXT, PRIMARY KEY(room,mid,hash))""")
        db.execute("""CREATE TABLE IF NOT EXISTS learned_context(
            room TEXT, hash TEXT, digest TEXT, PRIMARY KEY(room,hash))""")
        return closing(db)

    def backlog(self):
        with self.db() as db:
            return db.execute("SELECT * FROM learning ORDER BY rowid").fetchall()

    def enqueue(self, row):
        if row not in self.pending:
            self.pending.add(row)
            self.queue.put_nowait(row)


    async def start(self):
        if self.auto and self.worker is None:
            for row in await asyncio.to_thread(self.backlog):
                self.enqueue(row)
            self.worker = asyncio.create_task(self.run())

    async def stop(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            self.worker = None

    def store_jobs(self, rows):
        with self.db() as db:
            db.executemany("INSERT OR IGNORE INTO learning VALUES(?,?,?,?)", rows)

    def jobs(self, context, message):
        room = scope(context)
        if not room or not self.auto or not self.images.enabled:
            return []
        return [(room, message.conversation_id, str(message.message_id), a.resource_id)
                for a in message.attachments if a.is_sticker and a.status == "ready" and a.resource_id]

    def observe(self, context, message):
        rows = self.jobs(context, message)
        if rows:
            self.store_jobs(rows)
            for row in rows:
                self.enqueue(row)

    async def observe_async(self, context, message):
        rows = self.jobs(context, message)
        if rows:
            try:
                await asyncio.to_thread(self.store_jobs, rows)
            except Exception as exc:
                record_error("sticker_enqueue", exc)
            for row in rows:
                self.enqueue(row)

    def finish(self, row):
        with self.db() as db:
            db.execute("DELETE FROM learning WHERE room=? AND mid=? AND hash=?", (row[0], row[2], row[3]))

    async def run(self):
        while True:
            row = await self.queue.get()
            room, conversation, mid, rid = row
            try:
                msg = await self.history.get_message(conversation, mid)
                if msg is None:
                    # The short-term text may age out while a large queue drains.
                    msg = SimpleNamespace(message_id=mid, timestamp=0, content="",
                                          attachments=[SimpleNamespace(resource_id=rid)])
                attachment = next((a for a in msg.attachments if a.resource_id == rid), None)
                if attachment:
                    bot, group = room.split(":")
                    ctx = SimpleNamespace(conversation_type="group", conversation_id=conversation,
                                          bot_user_id=bot, group_id=group)
                    await asyncio.sleep(max(0, min(5, msg.timestamp + 5 - time())))
                    async with asyncio.timeout(45):
                        result = await self.learn(ctx, msg, attachment)
                        if result.get("error") == "没拿到原图":
                            record_error("sticker_reference_expired", LookupError())
                else:
                    record_error("sticker_reference_expired", LookupError())
                await asyncio.to_thread(self.finish, row)
            except Exception as exc:
                # Retain the durable reference for restart, never spin on a failing model.
                record_error("sticker_learn", exc)
            finally:
                self.pending.discard(row)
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
        nearby = await self.nearby(ctx, msg)
        digest = hashlib.sha256(json.dumps(nearby).encode()).hexdigest()
        with self.db() as db:
            old = db.execute("SELECT meaning,learned FROM stickers WHERE room=? AND hash=?", (room,rid)).fetchone()
            if old and not hint and db.execute(
                    "SELECT 1 FROM learned_context WHERE room=? AND hash=? AND digest=?",
                    (room, rid, digest)).fetchone():
                db.execute("UPDATE stickers SET seen=seen+1 WHERE room=? AND hash=?", (room,rid))
                return {"saved": True, "existing": True}
            if self.limit and not old and db.execute("SELECT count(*) FROM stickers WHERE room=?", (room,)).fetchone()[0] >= self.limit:
                return {"error": "这个群的表情收藏已满"}
        resource = self.images.read_resource(rid) if rid else None
        if not resource:
            return {"error": "没拿到原图"}
        picture = VisualImage(rid, resource[1], resource[0])
        result = await self.understand("learn", {"附近对话": nearby,
            "群友说明": hint, "原有理解": old[0] if old else ""}, [picture])
        meaning = result.get("meaning")
        if result.get("safe") is not True or not isinstance(meaning, str) or not meaning.strip():
            return {"error": "这张不适合当作群表情收藏"}
        meaning = meaning[:400]
        vector = await self.vector(meaning)
        with self.db() as db:
            if self.limit and not old and db.execute("SELECT count(*) FROM stickers WHERE room=?", (room,)).fetchone()[0] >= self.limit:
                return {"error": "这个群的表情收藏已满"}
            current = db.execute("SELECT meaning,learned FROM stickers WHERE room=? AND hash=?", (room,rid)).fetchone()
            if not hint and current != old:
                return {"saved": False, "changed_during_learning": True}
            db.execute("""INSERT INTO stickers(room,hash,mime,picture,meaning,vector,seen,learned)
                VALUES(?,?,?,?,?,?,1,?) ON CONFLICT(room,hash) DO UPDATE SET
                meaning=excluded.meaning,vector=excluded.vector,seen=seen+1,learned=excluded.learned""",
                (room,rid,picture.media_type,picture.data,meaning,json.dumps(vector),time()))
            db.execute("INSERT OR REPLACE INTO learned_context VALUES(?,?,?)", (room, rid, digest))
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

    async def inventory(self, *, context, offset=0):
        room = scope(context)
        if not room or not self.images.enabled:
            return {"error": "当前无法使用群表情"}
        return await asyncio.to_thread(self._inventory, room, offset)

    def _inventory(self, room, offset):
        with self.db() as db:
            total = db.execute("SELECT count(*) FROM stickers WHERE room=?", (room,)).fetchone()[0]
            rows = db.execute("SELECT rowid,meaning FROM stickers WHERE room=? ORDER BY rowid LIMIT 64 OFFSET ?", (room,offset))
            items = [{"id": key, "meaning": meaning} for key, meaning in rows]
        return {"total": total, "items": items, "next_offset": offset+64 if offset+64 < total else None}

    def picture(self, room, key):
        with self.db() as db:
            return db.execute("SELECT picture FROM stickers WHERE room=? AND rowid=?", (room, key)).fetchone()[0]

    def candidate_page(self, room, query):
        # Keep only a page of best matches, including unindexed legacy rows
        # when there are not enough scored candidates.
        def score(row):
            try:
                values = json.loads(row[2])
                if len(values) == len(query):
                    return sum(a*b for a,b in zip(values,query)) / (math.hypot(*values) or 1)
            except (TypeError, ValueError):
                pass
            return -math.inf

        with self.db() as db:
            rows = db.execute("SELECT rowid,meaning,vector FROM stickers WHERE room=?", (room,))
            best = heapq.nlargest(64, rows, key=score)
            return [{"id": k, "meaning": meaning} for k,meaning,_ in best]

    def keys(self, room):
        with self.db() as db:
            return {r[0] for r in db.execute("SELECT rowid FROM stickers WHERE room=?", (room,))}

    async def react(self, *, context, fallback, intent="", caption="", ids=None, send_all=False):
        room = scope(context)
        if not room or not self.images.enabled:
            return {"available": False}
        available = await asyncio.to_thread(self.keys, room)
        if send_all:
            ids = sorted(available)
        elif ids is None and available:
            msg = await self.history.get_message(context.conversation_id, context.message_id)
            catalog = await self.inventory(context=context)
            candidates = catalog["items"]
            if catalog["next_offset"] is not None:
                try:
                    vector = await self.vector(intent or caption or (msg.content if msg else "表情"))
                    candidates = await asyncio.to_thread(self.candidate_page, room, vector)
                except Exception as exc:
                    record_error("sticker_rank", exc)
            result = await self.understand("choose", {"当前发言": msg.content if msg else "",
                "想表达": intent, "配文": caption, "本群收藏": candidates}, [])
            ids = result.get("ids")
            if not ids and catalog["next_offset"] is not None:
                return {"available": False, "message": "候选未选中，仍可用 sticker_list 翻查全库。"}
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
            tool("sticker_list", "查询本群表情库存、编号和含义，按 next_offset 续查。编号仅用于选图。", {"offset":{"type":"integer","minimum":0}}, [], self.inventory),
            tool("sticker_react", "把表情加入本轮回复。按 sticker_list 的 ids 顺序选图，或 send_all=true 发全部；也可只写 intent 让模型按语境选。可继续选图或使用其他工具。fallback 是所有图片发送失败时的文字。",
                 {"intent":text,"caption":text,"fallback":text,"send_all":{"type":"boolean"},
                  "ids":{"type":"array","items":{"type":"integer"},"minItems":1}}, ["fallback"], self.react),
        ]
