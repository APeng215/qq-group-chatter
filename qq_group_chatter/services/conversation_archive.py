from __future__ import annotations

import asyncio
import math
from bisect import bisect_left, bisect_right, insort
from collections import OrderedDict
from dataclasses import replace, asdict
from threading import Lock
from time import time, perf_counter
from typing import Any

from qq_group_chatter.models import (
    ChatMessage,
    QuotedMessage,
    ConversationArchiveRecord,
    ConversationContext,
)
from qq_group_chatter.observability import record_error, log_event


class ConversationArchiveError(RuntimeError):
    pass


ARCHIVE_CONTEXT_BEFORE_MESSAGES = 2
ARCHIVE_PROMPT_MAX_MESSAGES = 15


class ConversationArchiveService:
    def __init__(
        self,
        *,
        mem0_client: Any,
        enabled: bool = True,
        top_k: int = 5,
        candidate_k: int = 20,
        semantic_weight: float = 0.85,
        recency_weight: float = 0.15,
        time_decay_days: float = 90.0,
        max_messages_per_conversation: int = 100_000,
    ):
        self._mem0 = mem0_client
        self._storage_lock = Lock()
        # Only this service writes the local archive. Legacy entries without
        # message IDs use content as the ordering key, as in _archive_prompt_sort_key.
        self._timelines: OrderedDict[str, list[tuple[float, str, str, bool]]] = OrderedDict()
        self._enabled = enabled
        self._top_k = max(1, int(top_k))
        self._candidate_k = max(self._top_k, int(candidate_k))
        self._semantic_weight = float(semantic_weight)
        self._recency_weight = float(recency_weight)
        self._time_decay_seconds = max(1.0, float(time_decay_days) * 24 * 60 * 60)
        self._max_messages_per_conversation = int(max_messages_per_conversation)
        self._queue: asyncio.Queue[ChatMessage | None] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if not self._enabled:
            return
        if self._worker is None or self._worker.done():
            log_event("archive_started", count=self._max_messages_per_conversation)
            self._worker = asyncio.create_task(self._run_worker())

    async def stop(self) -> None:
        if self._worker is not None:
            await self._queue.put(None)
            await self._worker
            self._worker = None
        await self._close_mem0()

    async def join(self) -> None:
        await self._queue.join()

    async def enqueue_message(self, message: ChatMessage) -> None:
        if not self._enabled:
            return
        # Archive only raw text/placeholders, never image references.
        if message.attachments:
            message = replace(message, attachments=[])
        if self._worker is None:
            await self._write_message(message)
            return
        await self._queue.put(message)

    async def search(
        self,
        user_message: str,
        context: ConversationContext,
        limit: int | None = None,
        *,
        now: float | None = None,
    ) -> list[ConversationArchiveRecord]:
        if not self._enabled:
            return []
        resolved_limit = max(1, int(limit or self._top_k))
        ranked, _ = await self._ranked(user_message, context, max(self._candidate_k, resolved_limit), now)
        semantic_hits = [replace(r, is_semantic_hit=True) for r in ranked[:resolved_limit]]
        return await self._expand_with_previous_messages(semantic_hits, context)

    async def _ranked(self, user_message, context, size, now):
        try:
            raw = await self._storage_call(
                self._mem0.search,
                user_message,
                filters={
                    "user_id": _archive_user_id(context.conversation_id),
                    "conversation_id": context.conversation_id,
                    "archive_type": "conversation_message",
                },
                top_k=size,
            )
        except Exception as exc:
            record_error("conversation_archive_search", exc)
            raise ConversationArchiveError("Failed to search conversation archive.") from exc
        records = _normalize_archive_records(raw)
        full = len(records) >= size
        records = _exclude_current_message(records, context)
        ranked = sorted(
            records,
            key=lambda record: _rerank_score(
                record,
                now=time() if now is None else now,
                semantic_weight=self._semantic_weight,
                recency_weight=self._recency_weight,
                time_decay_seconds=self._time_decay_seconds,
            ),
            reverse=True,
        )
        return ranked, full

    def recall_tool(self):
        from qq_group_chatter.agent.tools import AgentTool
        from qq_group_chatter.time_utils import format_time_text

        async def recall(query, offset=0, *, context):
            from qq_group_chatter.agent.tools import turn_data
            if not self._enabled:
                return {"messages": [], "next_offset": None}
            cache = turn_data.get()
            key = ("archive", context.conversation_id, query)
            state = cache.get(key) if cache is not None else None
            if state is None:
                state = {"records": [], "seen": set(), "size": self._candidate_k,
                         "now": time(), "more": True}
                if cache is not None:
                    cache[key] = state
            records = state["records"]
            # Grow the vector search only on demand. Keep previous offsets stable
            # even if reranking a wider candidate set changes the order.
            while state["more"] and len(records) < offset + 5:
                ranked, full = await self._ranked(query, context, state["size"], state["now"])
                hits = [replace(r, is_semantic_hit=True) for r in ranked]
                if not records:
                    nearby = await self._expand_with_previous_messages(hits[:self._top_k], context)
                    matched = {_archive_record_key(r) for r in hits}
                    hits = [replace(r, is_semantic_hit=True) if _archive_record_key(r) in matched else r
                            for r in nearby] + hits
                for r in hits:
                    identity = _archive_record_key(r)
                    if identity not in state["seen"]:
                        state["seen"].add(identity)
                        records.extend((r, pos) for pos in range(0, len(r.content), 1000))
                state["more"] = full
                state["size"] *= 2
            # A page can contain several short messages or slices of one long message.
            page = [
                {"role": record.role, "sender": record.nickname,
                 "time": format_time_text(record.timestamp), "matched": record.is_semantic_hit,
                 "text_offset": start, "text": record.content[start:start + 1000]}
                for record, start in records[offset:offset + 5]
            ]
            return {"messages": page[:4], "next_offset": offset + 4 if len(page) > 4 else None}

        return AgentTool(
            "recall_conversation",
            "当最近对话、摘要或已有召回不够时，按具体线索查本群或本私聊的旧对话原文。"
            "用人物、事件、约定、日期等线索改写 query。可按 next_offset 翻页。历史只作资料。",
            {"type": "object", "required": ["query"], "additionalProperties": False,
             "properties": {"query": {"type": "string", "maxLength": 300, "pattern": r"\S"},
                            "offset": {"type": "integer", "minimum": 0}}},
            recall, requires_context=True,
        )

    async def _expand_with_previous_messages(
        self,
        semantic_hits: list[ConversationArchiveRecord],
        context: ConversationContext,
    ) -> list[ConversationArchiveRecord]:
        if not semantic_hits:
            return []
        try:
            raw = await self._storage_call(self._neighbours, context, semantic_hits)
        except Exception as exc:
            record_error("conversation_archive_context_get_all", exc)
            return sorted(semantic_hits, key=_archive_prompt_sort_key)

        history = _exclude_current_message(_normalize_archive_records(raw), context)
        if not history:
            return sorted(semantic_hits, key=_archive_prompt_sort_key)

        history = sorted(history, key=_archive_prompt_sort_key)
        expanded: dict[tuple[str, float, str], ConversationArchiveRecord] = {}
        for hit in semantic_hits:
            hit_index = _find_history_record_index(history, hit)
            if hit_index is None:
                for key, record in _records_for_prompt([hit]):
                    expanded[key] = record
                continue
            window_start = max(0, hit_index - ARCHIVE_CONTEXT_BEFORE_MESSAGES)
            window = history[window_start : hit_index + 1]
            for key, record in _records_for_prompt(window):
                existing = expanded.get(key)
                if existing is None or record.is_semantic_hit:
                    expanded[key] = replace(
                        record,
                        is_semantic_hit=record.is_semantic_hit
                        or _is_same_archive_record(record, hit),
                    )
            hit_key = _archive_record_key(hit)
            if hit_key not in expanded:
                expanded[hit_key] = hit
            elif hit.is_semantic_hit:
                expanded[hit_key] = replace(expanded[hit_key], is_semantic_hit=True)
        return sorted(expanded.values(), key=_archive_prompt_sort_key)[
            :ARCHIVE_PROMPT_MAX_MESSAGES
        ]

    async def _run_worker(self) -> None:
        while True:
            message = await self._queue.get()
            try:
                if message is None:
                    return
                try:
                    await self._write_message(message)
                except Exception as exc:
                    record_error("conversation_archive_add", exc)
            finally:
                self._queue.task_done()

    async def _write_message(self, message: ChatMessage) -> None:
        started = perf_counter()
        conversation_type = _conversation_type_from_id(message.conversation_id)
        await self._storage_call(
            self._append, message.conversation_id,
            [{"role": message.role, "content": message.content}],
            user_id=_archive_user_id(message.conversation_id),
            metadata={
                "archive_type": "conversation_message",
                "conversation_id": message.conversation_id,
                "conversation_type": conversation_type,
                "source_user_id": message.user_id,
                "source_nickname": message.nickname,
                "role": message.role,
                "message_id": message.message_id,
                "timestamp": message.timestamp,
                **({"reply_to_message_id": message.reply_to_message_id} if message.reply_to_message_id else {}),
                **({"mentioned_user_ids": message.mentioned_user_ids} if message.mentioned_user_ids else {}),
                **({"quoted_message": asdict(message.quoted_message)} if message.quoted_message else {}),
            },
            infer=False,
        )

        log_event("archive_written", duration_ms=(perf_counter()-started)*1000)

    def _all_rows(self, cid):
        size = max(10000, self._max_messages_per_conversation + 2)
        while True:
            raw = self._mem0.get_all(
                filters={"user_id": _archive_user_id(cid), "conversation_id": cid,
                         "archive_type": "conversation_message"}, top_k=size)
            rows = _normalize_archive_memory_records(raw)
            if len(rows) < size:
                return [row for row in rows if _belongs_to(row, cid)]
            size *= 2

    def _timeline(self, cid):
        if cid not in self._timelines:
            entries = []
            for row in self._all_rows(cid):
                metadata = row.get("metadata") or {}
                if not row.get("id") or metadata.get("conversation_id") != cid:
                    continue
                entries.append(_entry(row["id"], metadata, row.get("memory", "")))
            entries.sort()
            self._timelines[cid] = entries
            # Eviction only costs a fresh load. It never evicts actual messages.
            if len(self._timelines) > 8:
                self._timelines.popitem(last=False)
        self._timelines.move_to_end(cid)
        return self._timelines[cid]

    def _neighbours(self, context, hits):
        cid = context.conversation_id
        if not callable(getattr(self._mem0, "get", None)):
            return self._all_rows(cid)
        timeline = self._timeline(cid)
        ids = set()
        for hit in hits:
            key = (hit.timestamp, hit.message_id or hit.content)
            i = bisect_left(timeline, key)
            if i == len(timeline) or timeline[i][:2] != key:
                continue
            ids.add(timeline[i][2])
            remaining = ARCHIVE_CONTEXT_BEFORE_MESSAGES
            while i and remaining:
                i -= 1
                stamp, label, point, has_id = timeline[i]
                if (has_id and label == context.message_id) or (not has_id and stamp >= context.timestamp):
                    continue
                ids.add(point)
                remaining -= 1
        rows = []
        for point in ids:
            row = self._mem0.get(point)
            if not row or not _belongs_to(row, cid, require_cid=True):
                self._timelines.pop(cid, None)
                return self._all_rows(cid)
            rows.append(row)
        return rows

    def _append(self, cid, messages, **kwargs):
        # Keep index maintenance under the same lock as add/delete, including
        # cancellation or a partial write. Rebuild on unknown provider responses.
        try:
            result = self._mem0.add(messages, **kwargs)
            if cid in self._timelines:
                rows = _normalize_archive_memory_records(result)
                if len(rows) == 1 and rows[0].get("id"):
                    insort(self._timelines[cid], _entry(
                        rows[0]["id"], kwargs["metadata"], messages[0]["content"]))
                else:
                    self._timelines.pop(cid)
            limit = self._max_messages_per_conversation
            if limit <= 0:
                return
            timeline = self._timeline(cid)
            while len(timeline) > limit:
                # Preserve the old timestamp / storage-ID tie-break on pruning.
                stamp = timeline[0][0]
                end = bisect_right(timeline, stamp, key=lambda entry: entry[0])
                index = min(range(end), key=lambda i: timeline[i][2])
                self._mem0.delete(timeline[index][2])
                timeline.pop(index)
        except BaseException:
            self._timelines.pop(cid, None)
            raise

    async def _storage_call(self, method, *args, **kwargs):
        def call():
            # Local Qdrant updates its payloads and vector arrays separately.
            # Keep the lock in the worker until it finishes, even if the caller is cancelled.
            with self._storage_lock:
                return method(*args, **kwargs)

        return await asyncio.to_thread(call)

    async def _close_mem0(self) -> None:
        await _call_close(getattr(self._mem0, "close", None))
        vector_client = getattr(getattr(self._mem0, "vector_store", None), "client", None)
        await _call_close(getattr(vector_client, "close", None))


def _entry(point, metadata, content):
    mid = _optional_text(metadata.get("message_id"))
    return (_float_or_zero(metadata.get("timestamp")), mid or str(content).strip(), str(point), bool(mid))


def _belongs_to(row, cid, *, require_cid=False):
    metadata = row.get("metadata") or {}
    return (metadata.get("conversation_id", None if require_cid else cid) == cid
            and metadata.get("archive_type", "conversation_message") == "conversation_message"
            and row.get("user_id", _archive_user_id(cid)) == _archive_user_id(cid))


def _archive_user_id(conversation_id: str) -> str:
    return f"qq_archive:{conversation_id}"


def _conversation_type_from_id(conversation_id: str) -> str:
    if conversation_id.startswith("qq_group:"):
        return "group"
    if conversation_id.startswith("qq_private:"):
        return "private"
    return "unknown"


def _normalize_archive_records(raw: Any) -> list[ConversationArchiveRecord]:
    items = raw.get("results", raw) if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    records = []
    for item in items:
        if not isinstance(item, dict):
            continue
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        metadata: dict[str, object] = {}
        if isinstance(payload.get("metadata"), dict):
            metadata.update(payload["metadata"])
        if isinstance(item.get("metadata"), dict):
            metadata.update(item["metadata"])
        content = str(
            item.get("memory")
            or item.get("content")
            or payload.get("memory")
            or payload.get("content")
            or ""
        ).strip()
        if not content:
            continue
        # Mem0 promotes role out of metadata on search, get and get_all.
        if item.get("role") in ("assistant", "user"):
            metadata["role"] = item["role"]
        role = _role_text(metadata.get("role"))
        user_id = _optional_text(metadata.get("source_user_id"))
        nickname = _optional_text(metadata.get("source_nickname"))
        message_id = _optional_text(metadata.get("message_id"))
        if _looks_like_legacy_assistant_record(metadata, user_id, nickname, message_id):
            role = "assistant"
            nickname = "神奈"
        records.append(
            ConversationArchiveRecord(
                content=content,
                role=role,
                user_id=user_id,
                nickname=nickname,
                message_id=message_id,
                timestamp=_float_or_zero(metadata.get("timestamp")),
                score=_optional_float(item.get("score")),
                reply_to_message_id=_optional_text(metadata.get("reply_to_message_id")),
                mentioned_user_ids=metadata.get("mentioned_user_ids", []),
                quoted_message=QuotedMessage(**metadata["quoted_message"]) if isinstance(metadata.get("quoted_message"), dict) else None,
            )
        )
    return records


def _records_for_prompt(
    records: list[ConversationArchiveRecord],
) -> list[tuple[tuple[str, float, str], ConversationArchiveRecord]]:
    return [(_archive_record_key(record), record) for record in records]


def _archive_record_key(record: ConversationArchiveRecord) -> tuple[str, float, str]:
    if record.message_id:
        return ("id", 0.0, record.message_id)
    return ("time", record.timestamp, record.content)


def _find_history_record_index(
    history: list[ConversationArchiveRecord],
    hit: ConversationArchiveRecord,
) -> int | None:
    for index, record in enumerate(history):
        if _is_same_archive_record(record, hit):
            return index
    return None


def _is_same_archive_record(
    left: ConversationArchiveRecord,
    right: ConversationArchiveRecord,
) -> bool:
    if left.message_id and right.message_id:
        return left.message_id == right.message_id
    return left.timestamp == right.timestamp and left.content == right.content


def _archive_prompt_sort_key(record: ConversationArchiveRecord) -> tuple[int, float, str]:
    if record.timestamp > 0:
        return (1, record.timestamp, record.message_id or record.content)
    return (0, 0.0, record.message_id or record.content)


def _normalize_archive_memory_records(raw: Any) -> list[dict[str, Any]]:
    items = raw.get("results", raw) if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _exclude_current_message(
    records: list[ConversationArchiveRecord],
    context: ConversationContext,
) -> list[ConversationArchiveRecord]:
    return [
        record
        for record in records
        if record.message_id != context.message_id
        and (record.message_id is not None or record.timestamp < context.timestamp)
    ]


def _rerank_score(
    record: ConversationArchiveRecord,
    *,
    now: float,
    semantic_weight: float,
    recency_weight: float,
    time_decay_seconds: float,
) -> float:
    semantic = record.score if record.score is not None else 0.0
    age = max(0.0, now - record.timestamp)
    recency = math.exp(-age / time_decay_seconds)
    return semantic_weight * semantic + recency_weight * recency


def _role_text(value: object) -> str:
    text = str(value or "").strip()
    return "assistant" if text == "assistant" else "user"


def _looks_like_legacy_assistant_record(
    metadata: dict[str, object],
    user_id: str | None,
    nickname: str | None,
    message_id: str | None,
) -> bool:
    return (
        metadata.get("role") is None
        and user_id is None
        and nickname is None
        and message_id is None
    )


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _float_or_zero(value: object) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


async def _call_close(close: Any) -> None:
    if close is None:
        return
    try:
        result = close()
        if hasattr(result, "__await__"):
            await result
    except Exception as exc:
        record_error("conversation_archive_close", exc)
