from __future__ import annotations

from time import time, perf_counter
from dataclasses import replace
from uuid import uuid4
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from qq_group_chatter.agent.chat_agent import ChatDecision, ChatReplyDecision, WebSearchDecision
from qq_group_chatter.models import (
    ChatMessage,
    QuotedMessage,
    ImageAttachment,
    ImageSnapshot,
    ConversationArchiveRecord,
    ConversationContext,
    ErrorNoticeContext,
    LongTermMemoryBundle,
    LongTermMemoryIngestionJob,
    PendingAssistantReply,
)
from qq_group_chatter.observability import (
    MESSAGES_TOTAL,
    RESPONSE_LATENCY_SECONDS,
    conversation_log_fields,
    log_event,
    observe_duration,
    record_error,
)


class ShortTermMemory(Protocol):
    async def add_message(self, message: ChatMessage) -> None: ...

    async def get_recent(self, conversation_id: str, limit: int = 20) -> list[ChatMessage]: ...

    def referenced_image_ids(self) -> set[str]: ...


class LongTermMemory(Protocol):
    async def enqueue_ingestion(self, job: LongTermMemoryIngestionJob) -> None: ...

    async def search(self, user_message: str, context: ConversationContext): ...


class ConversationArchive(Protocol):
    async def enqueue_message(self, message: ChatMessage) -> None: ...

    async def search(
        self,
        user_message: str,
        context: ConversationContext,
    ) -> list[ConversationArchiveRecord]: ...


class ReplyAgent(Protocol):
    async def generate_reply(
        self,
        *,
        user_message: str,
        context: ConversationContext,
        short_term_messages: list[ChatMessage],
        long_term_memory,
        conversation_archive: list[ConversationArchiveRecord] | None = None,
        memory_warning: ErrorNoticeContext | None = None,
        image_snapshot: ImageSnapshot | None = None,
    ) -> ChatDecision: ...

    async def generate_grounded_search_reply(
        self,
        *,
        user_message: str,
        search_query: str,
        search_sources: list[Any],
        context: ConversationContext,
        short_term_messages: list[ChatMessage],
        long_term_memory,
        conversation_archive: list[ConversationArchiveRecord] | None = None,
        image_snapshot: ImageSnapshot | None = None,
    ) -> str: ...

    async def generate_error_notice(
        self,
        *,
        error_context: ErrorNoticeContext,
        context: ConversationContext,
    ) -> str: ...


class WebSearch(Protocol):
    async def search_sources(self, query: str) -> list[Any]: ...


class ChatOrchestrator:
    def __init__(
        self,
        *,
        short_term_memory: ShortTermMemory,
        long_term_memory: LongTermMemory,
        chat_agent: ReplyAgent,
        conversation_archive: ConversationArchive | None = None,
        web_search: WebSearch | None = None,
        short_term_limit: int = 100,
        image_service=None,
        stickers=None,
        group_repeat=None,
    ):
        self._short_term_memory = short_term_memory
        self._long_term_memory = long_term_memory
        self._conversation_archive = conversation_archive
        self._chat_agent = chat_agent
        self._web_search = web_search
        if short_term_limit <= 0:
            raise ValueError("short_term_limit must be positive")
        self._short_term_limit = short_term_limit
        self._image_service = image_service
        self._stickers = stickers
        self.group_repeat = group_repeat

    def referenced_image_ids(self) -> set[str]:
        ids = self._short_term_memory.referenced_image_ids()
        if self._stickers is not None:
            ids.update(row[3] for row in self._stickers.pending)
        return ids

    async def get_message(self, conversation_id, message_id):
        lookup = getattr(self._short_term_memory, "get_message", None)
        return await lookup(conversation_id, message_id) if lookup else None

    async def resolve_context(self, context):
        quote = context.quoted_message
        if context.reply_to_message_id and quote is None:
            message = await self.get_message(context.conversation_id, context.reply_to_message_id)
            if message is not None:
                quote = QuotedMessage(message.message_id, message.content, message.user_id, message.nickname)
        return replace(context, quoted_message=quote, is_addressed_to_bot=context.is_addressed_to_bot or bool(
            quote and context.bot_user_id and quote.user_id == context.bot_user_id))

    async def record_sent_message(self, *, context, content, message_id=None, mentioned_user_ids=None):
        message = ChatMessage(conversation_id=context.conversation_id, role="assistant", content=content,
            user_id=context.bot_user_id, nickname=context.bot_nickname,
            message_id=str(message_id) if message_id is not None else None, timestamp=time(),
            mentioned_user_ids=mentioned_user_ids or [])
        await self._short_term_memory.add_message(message)
        await self._archive_message(message)

    async def handle_message(
        self,
        *,
        context: ConversationContext,
        user_message: str,
        on_search_start: Callable[[str], Awaitable[None] | None] | None = None,
        attachments: list[ImageAttachment] | None = None,
    ) -> PendingAssistantReply | None:
        content = user_message.strip()
        if not content:
            MESSAGES_TOTAL.labels(
                conversation_type=context.conversation_type,
                result="ignored_empty",
            ).inc()
            return None

        context = replace(await self.resolve_context(context), round_id=context.round_id or uuid4().hex)
        with observe_duration(
            metric=RESPONSE_LATENCY_SECONDS,
            log_name="message_handled",
            log_fields=conversation_log_fields(context),
        ):
            try:
                # A timer resumes the chat without manufacturing a QQ message or memory fact.
                if context.scheduled_task_id is None:
                    await self.record_user_message(context=context, user_message=content, attachments=attachments)
                started = perf_counter()
                short_term_messages = await self._short_term_memory.get_recent(
                    context.conversation_id,
                    limit=self._short_term_limit,
                )
                log_event("memory_read", component="short", count=len(short_term_messages), duration_ms=(perf_counter()-started)*1000)
                image_snapshot = (self._image_service.snapshot(short_term_messages, context)
                                  if self._image_service is not None else None)
                image_kwargs = ({"image_snapshot": image_snapshot} if image_snapshot is not None else {})
                started = perf_counter()
                memory_warning = None
                try:
                    long_term_memory = await self._long_term_memory.search(content, context)
                except Exception as exc:
                    record_error("long_term_memory_search", exc)
                    memory_warning = ErrorNoticeContext(
                        stage="long_term_memory_search",
                        error_type=type(exc).__name__,
                        impact="本轮回复可能没有用上长期记忆。",
                    )
                    long_term_memory = LongTermMemoryBundle(
                        user_memories=[],
                        conversation_memories=[],
                    )
                log_event("memory_read", component="long", result="error" if memory_warning else "ok",
                          duration_ms=(perf_counter()-started)*1000)
                started = perf_counter()
                conversation_archive = await self._search_conversation_archive(
                    content,
                    context,
                )
                log_event("memory_read", component="archive", count=len(conversation_archive),
                          duration_ms=(perf_counter()-started)*1000)
                log_event("context_ready", short_term=len(short_term_messages), archive=len(conversation_archive),
                          user_memories=len(long_term_memory.user_memories),
                          conversation_memories=len(long_term_memory.conversation_memories),
                          global_memories=len(long_term_memory.global_memories),
                          memory_warning=bool(memory_warning))
                decision = await self._chat_agent.generate_reply(
                    **({"on_search_start": on_search_start} if getattr(self._chat_agent, "tools", None) is not None else {}),
                    user_message=content,
                    context=context,
                    short_term_messages=short_term_messages,
                    long_term_memory=long_term_memory,
                    conversation_archive=conversation_archive,
                    memory_warning=memory_warning,
                    **image_kwargs,
                )
                reply = await self._resolve_decision(
                    decision,
                    user_message=content,
                    context=context,
                    short_term_messages=short_term_messages,
                    long_term_memory=long_term_memory,
                    conversation_archive=conversation_archive,
                    on_search_start=on_search_start,
                    image_snapshot=image_snapshot,
                )
                return PendingAssistantReply(
                    sticker=getattr(decision, "sticker", None),
                    context=context,
                    content=reply,
                    timestamp=time(),
                    user_message=content,
                    short_term_messages=short_term_messages,
                    conversation_archive=conversation_archive,
                    long_term_memory=long_term_memory,
                    memory_warning=memory_warning,
                    image_snapshot=image_snapshot,
                )
            except Exception as exc:
                MESSAGES_TOTAL.labels(
                    conversation_type=context.conversation_type,
                    result="error",
                ).inc()
                record_error("chat_orchestrator", exc)
                raise

    async def record_user_message(
        self,
        *,
        context: ConversationContext,
        user_message: str,
        attachments: list[ImageAttachment] | None = None,
    ) -> ChatMessage | None:
        content = user_message.strip()
        if not content:
            return
        prepared = (await self._image_service.prepare(attachments or [])
                    if self._image_service is not None else [])
        message = ChatMessage(
            conversation_id=context.conversation_id,
            role="user",
            content=content,
            user_id=context.user_id,
            nickname=context.nickname,
            message_id=context.message_id,
            timestamp=context.timestamp,
            attachments=prepared,
            qq_resources=context.qq_resources,
            reply_to_message_id=context.reply_to_message_id,
            mentioned_user_ids=context.mentioned_user_ids,
            quoted_message=context.quoted_message,
        )
        await self._short_term_memory.add_message(message)
        await self._archive_message(message)
        if self._stickers is not None and prepared:
            await self._stickers.observe_async(context, message)
        return message

    async def _resolve_decision(
        self,
        decision: ChatDecision,
        *,
        user_message: str,
        context: ConversationContext,
        short_term_messages: list[ChatMessage],
        long_term_memory,
        conversation_archive: list[ConversationArchiveRecord],
        on_search_start: Callable[[str], Awaitable[None] | None] | None,
        image_snapshot: ImageSnapshot | None = None,
    ) -> str:
        if isinstance(decision, ChatReplyDecision):
            return decision.content
        if not isinstance(decision, WebSearchDecision):
            return "我刚刚没能整理好回复，稍后再试。"
        if self._web_search is None:
            return "我现在没法联网搜索，稍后再试。"

        if context.conversation_type == "group" and decision.notice and on_search_start is not None:
            try:
                result = on_search_start(decision.notice)
                if _is_awaitable(result):
                    await result
            except Exception as exc:
                record_error("web_search_notice", exc)
        try:
            sources = await self._web_search.search_sources(decision.query)
            if not sources:
                return "我搜了一下，但没找到足够可靠的网页正文来确认。"
            return await self._chat_agent.generate_grounded_search_reply(
                user_message=user_message,
                search_query=decision.query,
                search_sources=sources,
                context=context,
                short_term_messages=short_term_messages,
                long_term_memory=long_term_memory,
                conversation_archive=conversation_archive,
                **({"image_snapshot": image_snapshot} if image_snapshot is not None else {}),
            )
        except Exception as exc:
            record_error("web_search", exc)
            return "搜索失败，稍后再试。"

    async def record_assistant_reply(
        self,
        reply: PendingAssistantReply,
        on_memory_error_notice: Callable[[str], Awaitable[None] | None] | None = None,
        *,
        message_id: str | int | None = None,
        already_recorded: bool = False,
    ) -> str | None:
        if not already_recorded:
            await self.record_sent_message(context=reply.context, content=reply.content, message_id=message_id)
        MESSAGES_TOTAL.labels(
            conversation_type=reply.context.conversation_type,
            result="replied",
        ).inc()
        if reply.user_message is None:
            return None
        if reply.long_term_memory is None:
            return None
        try:
            await self._long_term_memory.enqueue_ingestion(
                LongTermMemoryIngestionJob(
                    context=reply.context,
                    user_message=reply.user_message,
                    short_term_messages=reply.short_term_messages,
                    conversation_archive=reply.conversation_archive,
                    existing_memories=reply.long_term_memory,
                    assistant_reply=reply.content,
                    image_snapshot=reply.image_snapshot,
                    on_error_notice=(
                        None
                        if on_memory_error_notice is None
                        else lambda error_context: self._send_generated_error_notice(
                            error_context,
                            reply.context,
                            on_memory_error_notice,
                        )
                    ),
                )
            )
            log_event("memory_enqueued")
        except Exception as exc:
            record_error("long_term_memory_enqueue", exc)
            return await self._generate_error_notice(
                ErrorNoticeContext(
                    stage="long_term_memory_enqueue",
                    error_type=type(exc).__name__,
                    impact="刚刚这条消息可能没能写入长期记忆。",
                ),
                reply.context,
            )
        return None

    async def _send_generated_error_notice(
        self,
        error_context: ErrorNoticeContext,
        context: ConversationContext,
        sender: Callable[[str], Awaitable[None] | None],
    ) -> None:
        notice = await self._generate_error_notice(error_context, context)
        try:
            result = sender(notice)
            if _is_awaitable(result):
                await result
        except Exception as exc:
            record_error("memory_error_notice_send", exc)

    async def _generate_error_notice(
        self,
        error_context: ErrorNoticeContext,
        context: ConversationContext,
    ) -> str:
        try:
            notice = await self._chat_agent.generate_error_notice(
                error_context=error_context,
                context=context,
            )
        except Exception as exc:
            record_error("memory_error_notice_generation", exc)
            return _fallback_error_notice(error_context)
        text = str(notice).strip()
        return text or _fallback_error_notice(error_context)

    async def _archive_message(self, message: ChatMessage) -> None:
        if self._conversation_archive is None:
            return
        try:
            await self._conversation_archive.enqueue_message(message)
        except Exception as exc:
            record_error("conversation_archive_enqueue", exc)

    async def _search_conversation_archive(
        self,
        user_message: str,
        context: ConversationContext,
    ) -> list[ConversationArchiveRecord]:
        if self._conversation_archive is None:
            return []
        try:
            return await self._conversation_archive.search(user_message, context)
        except Exception as exc:
            record_error("conversation_archive_search", exc)
            return []


def _is_awaitable(value: Any) -> bool:
    return hasattr(value, "__await__")


def _fallback_error_notice(error_context: ErrorNoticeContext) -> str:
    if error_context.stage == "long_term_memory_search":
        return "记忆好像出了点小问题，这次我可能没用上以前记住的内容。"
    return "记忆好像出了点小问题，刚刚这条我可能没能记下来。"
