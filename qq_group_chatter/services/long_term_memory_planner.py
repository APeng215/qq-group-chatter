from __future__ import annotations
from qq_group_chatter.models import reference_text

from dataclasses import replace
import json
import re
from typing import Any

from qq_group_chatter.models import (
    ChatMessage,
    ImageSnapshot,
    ConversationArchiveRecord,
    ConversationContext,
    LongTermMemoryOperation,
    LongTermMemoryPlanResult,
    LongTermMemoryRecord,
    LongTermMemoryUsageUpdate,
    MemoryKind,
    MemoryMergeAction,
    MemoryScope,
)
from qq_group_chatter.observability import LLM_LATENCY_SECONDS, observe_duration
from qq_group_chatter.prompt_loader import load_prompt


PLANNER_SYSTEM_PROMPT = load_prompt("long_term_memory_planner_system.txt")
PLANNER_PROMPT_TEMPLATE = load_prompt("long_term_memory_planner.txt")
VALID_ACTIONS = {"add", "update", "delete", "skip"}
VALID_SCOPES = {"user", "conversation"}
VALID_KINDS = {
    "identity",
    "preference",
    "constraint",
    "relationship",
    "conversation_rule",
    "other",
}


def _user_key(user_id: str | None) -> str | None:
    text = str(user_id or "").strip()
    return text or None


def _nickname_key(nickname: str | None) -> str | None:
    text = str(nickname or "").strip()
    if not text or text == "未设置":
        return None
    return text


class LongTermMemoryPlanner:
    def __init__(
        self,
        *,
        llm: Any | None = None,
        min_confidence: float = 0.8,
        max_writable_operations: int = 2,
        max_usage_updates: int = 5,
    ):
        self._llm = llm
        self._min_confidence = min_confidence
        self._max_writable_operations = max_writable_operations
        self._max_usage_updates = max_usage_updates

    async def plan(
        self,
        *,
        user_message: str,
        context: ConversationContext,
        user_memories: list[LongTermMemoryRecord],
        conversation_memories: list[LongTermMemoryRecord],
        global_memories: list[LongTermMemoryRecord] | None = None,
        short_term_messages: list[ChatMessage] | None = None,
        conversation_archive: list[ConversationArchiveRecord] | None = None,
        assistant_reply: str | None = None,
        image_snapshot: ImageSnapshot | None = None,
    ) -> LongTermMemoryPlanResult:
        if self._llm is None:
            return LongTermMemoryPlanResult(operations=[])
        resolved_global_memories = global_memories or []

        prompt = self._build_prompt(
            user_message=user_message,
            context=context,
            user_memories=user_memories,
            conversation_memories=conversation_memories,
            global_memories=resolved_global_memories,
            short_term_messages=short_term_messages or [],
            conversation_archive=conversation_archive or [],
            assistant_reply=assistant_reply,
            image_snapshot=image_snapshot,
        )
        with observe_duration(
            metric=LLM_LATENCY_SECONDS,
            labels={"component": "memory_planner"},
            log_name="memory_planner_llm",
            log_fields={"conversation_type": context.conversation_type},
        ):
            try:
                raw = await self._llm.ainvoke(
                    prompt,
                    response_format={"type": "json_object"},
                    system_prompt=PLANNER_SYSTEM_PROMPT,
                    **({"image_snapshot": image_snapshot} if image_snapshot is not None
                       and (image_snapshot.images or image_snapshot.attachments) else {}),
                    trace_context={
                        "component": "memory_planner",
                        "operation": "plan_memory",
                        **({"round_id": context.round_id} if context.round_id else {}),
                        "current_user_message": _format_current_user_message(
                            context, user_message
                        ),
                    },
                )
            except TypeError:
                if image_snapshot is not None and image_snapshot.images:
                    raise
                raw = await self._llm.ainvoke(_combined_prompt(prompt))
        return self._parse_plan_result(
            raw,
            user_memories=user_memories,
            conversation_memories=conversation_memories,
            global_memories=resolved_global_memories,
            known_user_ids={
                user["user_id"]
                for user in _collect_known_users(
                    context,
                    short_term_messages or [],
                    conversation_archive or [],
                )
            },
        )

    def _build_prompt(
        self,
        *,
        user_message: str,
        context: ConversationContext,
        user_memories: list[LongTermMemoryRecord],
        conversation_memories: list[LongTermMemoryRecord],
        global_memories: list[LongTermMemoryRecord],
        short_term_messages: list[ChatMessage],
        conversation_archive: list[ConversationArchiveRecord],
        assistant_reply: str | None,
        image_snapshot: ImageSnapshot | None = None,
    ) -> str:
        snapshot = image_snapshot or ImageSnapshot()
        user_message = snapshot.render_content(user_message, context.message_id)
        short_term_messages = [replace(m, content=snapshot.render_content(m.content, m.message_id))
                               for m in short_term_messages]
        conversation_archive = [replace(r, content=snapshot.render_content(r.content, r.message_id, archive=True))
                                for r in (conversation_archive or [])]
        history_messages = _history_without_current_message(short_term_messages, context)
        known_users = _collect_known_users(context, history_messages, conversation_archive)
        return PLANNER_PROMPT_TEMPLATE.format(
            conversation_type=context.conversation_type,
            current_user_qq=context.user_id,
            current_user_nickname=_display_nickname(context.nickname),
            known_users_json=_known_users_json(known_users),
            user_message=user_message,
            short_term_history=_format_short_term_history(history_messages) + reference_text(context),
            conversation_archive_section=_format_conversation_archive_reference(
                conversation_archive
            ),
            assistant_reply=_format_assistant_reply(assistant_reply),
            user_memories_json=_records_json(user_memories),
            conversation_memories_json=_records_json(conversation_memories),
            global_memories_json=_records_json(global_memories),
        )

    def _parse_plan_result(
        self,
        raw: Any,
        *,
        user_memories: list[LongTermMemoryRecord],
        conversation_memories: list[LongTermMemoryRecord],
        global_memories: list[LongTermMemoryRecord],
        known_user_ids: set[str],
    ) -> LongTermMemoryPlanResult:
        data = _loads_json_object(raw)
        if not isinstance(data, dict):
            return LongTermMemoryPlanResult(operations=[])
        items = data.get("operations")
        if not isinstance(items, list):
            items = []

        valid_ids_by_scope = {
            "user": {
                record.id
                for record in [*user_memories, *_records_for_scope(global_memories, "user")]
                if record.id is not None
            },
            "conversation": {
                record.id
                for record in [
                    *conversation_memories,
                    *_records_for_scope(global_memories, "conversation"),
                ]
                if record.id is not None
            },
        }
        user_targets_by_id = _user_targets_by_id(
            [*user_memories, *_records_for_scope(global_memories, "user")]
        )
        operations: list[LongTermMemoryOperation] = []
        writable_count = 0
        for item in items:
            operation = _parse_operation(
                item,
                min_confidence=self._min_confidence,
                valid_ids_by_scope=valid_ids_by_scope,
                known_user_ids=known_user_ids,
                user_targets_by_id=user_targets_by_id,
            )
            if operation is None:
                continue
            if operation.action in {"add", "update", "delete"}:
                if writable_count >= self._max_writable_operations:
                    continue
                writable_count += 1
            operations.append(operation)
        usage_updates = _parse_usage_updates(
            data.get("usage_updates"),
            min_confidence=self._min_confidence,
            valid_ids_by_scope=valid_ids_by_scope,
            max_usage_updates=self._max_usage_updates,
        )
        return LongTermMemoryPlanResult(
            operations=operations,
            usage_updates=usage_updates,
        )


def _records_json(records: list[LongTermMemoryRecord]) -> str:
    return json.dumps(
        [
            {
                "id": record.id,
                "scope": record.metadata.get("scope"),
                "content": record.content,
                "kind": record.metadata.get("kind"),
                "owner_user_id": _record_owner_user_id(record),
                "owner_nickname": record.metadata.get("target_nickname")
                or record.metadata.get("source_nickname"),
                "memory_user_id": record.metadata.get("user_id"),
            }
            for record in records
        ],
        ensure_ascii=False,
    )


def _known_users_json(users: list[dict[str, object]]) -> str:
    return json.dumps(users, ensure_ascii=False)


def _collect_known_users(
    context: ConversationContext,
    short_term_messages: list[ChatMessage],
    conversation_archive: list[ConversationArchiveRecord],
) -> list[dict[str, object]]:
    users: dict[str, dict[str, object]] = {}

    def add_user(
        user_id: str | None,
        nickname: str | None,
        *,
        is_current_user: bool = False,
        source: str,
    ) -> None:
        resolved_user_id = _user_key(user_id)
        if resolved_user_id is None or resolved_user_id == "未知" or resolved_user_id == context.bot_user_id:
            return
        existing = users.setdefault(
            resolved_user_id,
            {
                "user_id": resolved_user_id,
                "nickname": _display_nickname(nickname),
                "is_current_user": False,
                "sources": [],
            },
        )
        if _nickname_key(nickname) is not None:
            existing["nickname"] = _display_nickname(nickname)
        existing["is_current_user"] = bool(existing["is_current_user"]) or is_current_user
        sources = existing["sources"]
        if isinstance(sources, list) and source not in sources:
            sources.append(source)

    add_user(
        context.user_id,
        context.nickname,
        is_current_user=True,
        source="current_user",
    )
    for message in short_term_messages:
        if message.role == "user":
            add_user(message.user_id, message.nickname, source="short_term")
    for source in [context, *short_term_messages, *conversation_archive]:
        for uid in source.mentioned_user_ids:
            add_user(uid, None, source="mention")
        if source.quoted_message is not None:
            add_user(source.quoted_message.user_id, source.quoted_message.nickname, source="quote")
    for record in conversation_archive:
        if record.role == "user":
            add_user(record.user_id, record.nickname, source="conversation_archive")

    nickname_counts: dict[str, int] = {}
    for user in users.values():
        nickname = _nickname_key(str(user.get("nickname", "")))
        if nickname is not None:
            nickname_counts[nickname] = nickname_counts.get(nickname, 0) + 1

    result = []
    for user in users.values():
        nickname = _nickname_key(str(user.get("nickname", "")))
        result.append(
            {
                **user,
                "nickname_is_unique": bool(nickname and nickname_counts.get(nickname) == 1),
            }
        )
    return sorted(result, key=lambda item: (not bool(item["is_current_user"]), str(item["user_id"])))


def _record_owner_user_id(record: LongTermMemoryRecord) -> str | None:
    target_user_id = _user_key(record.metadata.get("target_user_id"))  # type: ignore[arg-type]
    if target_user_id is not None:
        return target_user_id
    owner = _user_key(record.metadata.get("user_id"))  # type: ignore[arg-type]
    if owner is None:
        return None
    match = re.match(r"^qq_user:[^:]+:[^:]+:(.+)$", owner)
    if match:
        return match.group(1)
    return None


def _user_targets_by_id(
    records: list[LongTermMemoryRecord],
) -> dict[str, tuple[str | None, str | None]]:
    result = {}
    for record in records:
        if record.id is None:
            continue
        result[record.id] = (
            _record_owner_user_id(record),
            _nickname_key(record.metadata.get("target_nickname"))  # type: ignore[arg-type]
            or _nickname_key(record.metadata.get("source_nickname")),  # type: ignore[arg-type]
        )
    return result


def _history_without_current_message(
    messages: list[ChatMessage],
    context: ConversationContext,
) -> list[ChatMessage]:
    return [message for message in messages if message.message_id != context.message_id]


def _format_short_term_history(messages: list[ChatMessage]) -> str:
    if not messages:
        return "无"
    lines = []
    for message in messages:
        speaker = _message_speaker(message)
        lines.append(f"- {speaker} {message.content}{reference_text(message)}")
    return "\n".join(lines)


def _format_conversation_archive_reference(records: list[ConversationArchiveRecord]) -> str:
    if not records:
        return ""
    lines = [
        "相关历史对话（仅用于解析当前用户消息里的“之前说的/那个/上次”等指代；"
        "不得仅凭旧对话创建或更新长期记忆）："
    ]
    for record in records:
        speaker = _archive_speaker(record)
        lines.append(f"- [{_format_archive_time(record.timestamp)}] {speaker} {record.content}{reference_text(record)}")
    return "\n".join(lines)


def _format_assistant_reply(value: str | None) -> str:
    if value is None:
        return "无"
    text = str(value).strip()
    return text or "无"


def _format_current_user_message(context: ConversationContext, user_message: str) -> str:
    return (
        f"[QQ:{context.user_id} 昵称:{_display_nickname(context.nickname)}] "
        f"{user_message}"
    )


def _message_speaker(message: ChatMessage) -> str:
    if message.role == "assistant":
        return "[神奈]"
    return f"[QQ:{message.user_id or '未知'} 昵称:{_display_nickname(message.nickname)}]"


def _archive_speaker(record: ConversationArchiveRecord) -> str:
    if record.role == "assistant":
        return "[神奈]"
    return f"[QQ:{record.user_id or '未知'} 昵称:{_display_nickname(record.nickname)}]"


def _format_archive_time(value: float) -> str:
    return f"{value:.0f}"


def _records_for_scope(
    records: list[LongTermMemoryRecord],
    scope: str,
) -> list[LongTermMemoryRecord]:
    return [record for record in records if record.metadata.get("scope") == scope]


def _combined_prompt(prompt: str) -> str:
    return f"{PLANNER_SYSTEM_PROMPT}\n\n{prompt}"


def _display_nickname(nickname: str | None) -> str:
    if nickname is None:
        return "未设置"
    text = str(nickname).strip()
    return text or "未设置"


def _parse_operation(
    item: Any,
    *,
    min_confidence: float,
    valid_ids_by_scope: dict[str, set[str]],
    known_user_ids: set[str],
    user_targets_by_id: dict[str, tuple[str | None, str | None]],
) -> LongTermMemoryOperation | None:
    if not isinstance(item, dict):
        return None

    # The planner classifies each candidate in its existing single model call.
    if item.get("basis", "durable") != "durable":
        return None
    action = str(item.get("action", "")).strip().lower()
    scope = str(item.get("scope", "")).strip().lower()
    kind = str(item.get("kind", "")).strip().lower()
    content = str(item.get("content") or "").strip()
    target_id = item.get("target_id")
    target_user_id = _user_key(item.get("target_user_id"))
    target_nickname = _nickname_key(item.get("target_nickname"))
    try:
        confidence = float(item.get("confidence", 0))
    except (TypeError, ValueError):
        return None

    if action not in VALID_ACTIONS:
        return None
    if scope not in VALID_SCOPES:
        return None
    if kind not in VALID_KINDS:
        return None
    if confidence < min_confidence:
        return None
    if action != "delete" and not content:
        return None
    if action in {"update", "delete"}:
        target_id = str(target_id).strip() if target_id is not None else None
        if not target_id or target_id not in valid_ids_by_scope[scope]:
            return None
        target_user_is_existing_owner = False
        if scope == "user":
            existing_target_user_id, existing_target_nickname = user_targets_by_id.get(
                target_id,
                (None, None),
            )
            if target_user_id is None:
                target_user_id = existing_target_user_id
                target_nickname = target_nickname or existing_target_nickname
                target_user_is_existing_owner = existing_target_user_id is not None
            elif existing_target_user_id is not None:
                if target_user_id != existing_target_user_id:
                    return None
                target_nickname = target_nickname or existing_target_nickname
                target_user_is_existing_owner = True
    else:
        target_id = str(target_id).strip() if target_id is not None else None
        target_user_is_existing_owner = False
    if scope == "conversation":
        target_user_id = None
        target_nickname = None
    elif (
        target_user_id is not None
        and target_user_id not in known_user_ids
        and not target_user_is_existing_owner
    ):
        return None

    return LongTermMemoryOperation(
        action=action,  # type: ignore[arg-type]
        scope=scope,  # type: ignore[arg-type]
        target_id=target_id or None,
        content=content,
        kind=kind,  # type: ignore[arg-type]
        confidence=confidence,
        target_user_id=target_user_id,
        target_nickname=target_nickname,
    )


def _parse_usage_updates(
    items: Any,
    *,
    min_confidence: float,
    valid_ids_by_scope: dict[str, set[str]],
    max_usage_updates: int,
) -> list[LongTermMemoryUsageUpdate]:
    if not isinstance(items, list):
        return []
    usage_updates: list[LongTermMemoryUsageUpdate] = []
    for item in items:
        update = _parse_usage_update(
            item,
            min_confidence=min_confidence,
            valid_ids_by_scope=valid_ids_by_scope,
        )
        if update is None:
            continue
        usage_updates.append(update)
        if len(usage_updates) >= max_usage_updates:
            break
    return usage_updates


def _parse_usage_update(
    item: Any,
    *,
    min_confidence: float,
    valid_ids_by_scope: dict[str, set[str]],
) -> LongTermMemoryUsageUpdate | None:
    if not isinstance(item, dict):
        return None

    scope = str(item.get("scope", "")).strip().lower()
    target_id = item.get("target_id")
    try:
        confidence = float(item.get("confidence", 0))
    except (TypeError, ValueError):
        return None

    if scope not in VALID_SCOPES:
        return None
    if confidence < min_confidence:
        return None
    if target_id is None:
        return None
    resolved_target_id = str(target_id).strip()
    if not resolved_target_id or resolved_target_id not in valid_ids_by_scope[scope]:
        return None

    return LongTermMemoryUsageUpdate(
        scope=scope,  # type: ignore[arg-type]
        target_id=resolved_target_id,
        confidence=confidence,
    )


def _loads_json_object(raw: Any) -> Any:
    if isinstance(raw, dict):
        return raw
    if hasattr(raw, "content"):
        raw = raw.content
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="ignore")
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None

    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.IGNORECASE | re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()
    else:
        first = text.find("{")
        last = text.rfind("}")
        if first >= 0 and last > first:
            text = text[first : last + 1]

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None
