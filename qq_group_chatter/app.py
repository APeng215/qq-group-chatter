from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from qq_group_chatter.agent.tools import ToolRegistry, setting
from qq_group_chatter.services.deepseek_search import DeepSeekSearchClient
from qq_group_chatter.services.group_tools import GroupTools
from qq_group_chatter.services.group_repeat import GroupRepeat
from qq_group_chatter.services.group_keywords import group_keywords
from qq_group_chatter.services.team_tools import TeamTools
from qq_group_chatter.services.weather import Weather
from qq_group_chatter.services.scheduled_tasks import ScheduledTasks
from qq_group_chatter.services.stickers import Stickers
from pathlib import Path
from typing import Any

from qq_group_chatter.agent.chat_agent import ChatAgent
from qq_group_chatter.agent.deepseek_llm import create_deepseek_chat_llm, _read_dotenv_key, _read_model
from qq_group_chatter.llm_tracing import LLMTraceStore
from qq_group_chatter.orchestrator import ChatOrchestrator
from qq_group_chatter.services.conversation_archive import ConversationArchiveService
from qq_group_chatter.services.long_term_memory import LongTermMemoryService
from qq_group_chatter.services.long_term_memory_planner import LongTermMemoryPlanner
from qq_group_chatter.services.short_term_memory import ShortTermMemoryService
from qq_group_chatter.services.image_understanding import ImageUnderstandingService
from qq_group_chatter.services.web_search import WebSearchService, create_default_web_search_service


class MemoryConfigurationError(RuntimeError):
    pass


class NoopMem0Client:
    enabled = False

    def search(self, query: str, *, filters: dict[str, Any] | None = None, top_k: int | None = None):
        return []

    def add(
        self,
        messages,
        *,
        user_id: str,
        metadata: dict[str, Any] | None = None,
        infer: bool = True,
    ):
        return {"id": None}

    def update(self, memory_id: str, data: str, metadata: dict[str, Any] | None = None):
        return {"id": memory_id}

    def delete(self, memory_id: str):
        return {"id": memory_id}

    def get_all(self, *, filters: dict[str, Any] | None = None, top_k: int = 20):
        return {"results": []}


@dataclass
class ChatBotApplication:
    orchestrator: ChatOrchestrator
    long_term_memory: LongTermMemoryService
    conversation_archive: ConversationArchiveService | None = None
    web_search: WebSearchService | None = None
    llm_trace_store: LLMTraceStore | None = None
    image_service: ImageUnderstandingService | None = None
    tools: ToolRegistry | None = None
    weather: Weather | None = None
    stickers: Stickers | None = None
    scheduled_tasks: ScheduledTasks | None = None

    async def start(self) -> None:
        if self.tools is not None:
            await self.tools.start()
        await self.long_term_memory.start()
        if self.conversation_archive is not None:
            await self.conversation_archive.start()
        if self.image_service is not None:
            await self.image_service.start(self.orchestrator.referenced_image_ids)
        if self.weather is not None:
            await self.weather.start()
        if self.stickers is not None:
            await self.stickers.start()
        if self.scheduled_tasks is not None:
            await self.scheduled_tasks.start()
        delivery = getattr(getattr(self.orchestrator, "live_rsi", None), "delivery", None)
        if delivery:
            delivery.start()

    async def stop(self) -> None:
        try:
            delivery = getattr(getattr(self.orchestrator, "live_rsi", None), "delivery", None)
            if delivery:
                await delivery.stop()
            if self.scheduled_tasks is not None:
                await self.scheduled_tasks.stop()
            if self.stickers is not None:
                await self.stickers.stop()
            if self.weather is not None:
                await self.weather.stop()
            if self.conversation_archive is not None:
                await self.conversation_archive.stop()
            await self.long_term_memory.stop()
        finally:
            if self.tools is not None:
                await self.tools.stop()
            if self.image_service is not None:
                await self.image_service.stop()
            if self.llm_trace_store is not None:
                await asyncio.to_thread(self.llm_trace_store.flush)


def create_default_mem0_client(
    *,
    collection_prefix: str = "qq_group_chatter_memories",
    qdrant_subdir: str = "qdrant",
    history_db_name: str = "history.db",
) -> Any:
    deepseek_key = os.getenv("DEEPSEEK_API_KEY") or _read_dotenv_key()
    if not deepseek_key:
        raise MemoryConfigurationError(
            "DEEPSEEK_API_KEY is required to enable Mem0 long-term memory."
        )

    mem0_dir = Path(os.getenv("MEM0_DIR", ".mem0")).resolve()
    os.environ.setdefault("MEM0_DIR", str(mem0_dir))
    os.environ.setdefault("MEM0_TELEMETRY", "false")

    try:
        from mem0 import Memory
    except ImportError as exc:
        raise MemoryConfigurationError(
            "The 'mem0ai' package is required to enable Mem0 long-term memory."
        ) from exc

    fastembed_model = (
        os.getenv("MEM0_FASTEMBED_MODEL")
        or _read_dotenv_key("MEM0_FASTEMBED_MODEL")
        or "BAAI/bge-small-zh-v1.5"
    )
    config = _build_mem0_config(
        deepseek_key=deepseek_key,
        fastembed_model=fastembed_model,
        mem0_dir=mem0_dir,
        collection_prefix=collection_prefix,
        qdrant_subdir=qdrant_subdir,
        history_db_name=history_db_name,
    )
    try:
        from .services.hybrid_search import HybridStore

        memory = Memory.from_config(config)
        memory.vector_store = HybridStore(memory.vector_store)
        return memory
    except Exception as exc:
        raise MemoryConfigurationError(
            "Failed to initialize Mem0 long-term memory. "
            "Install configured dependencies and make sure the fastembed model is available."
        ) from exc


def _collection_suffix(model_name: str) -> str:
    suffix = re.sub(r"[^a-zA-Z0-9]+", "_", model_name).strip("_").lower()
    return suffix or "default"


def _build_mem0_config(
    *,
    deepseek_key: str,
    fastembed_model: str,
    mem0_dir: str | Path,
    collection_prefix: str = "qq_group_chatter_memories",
    qdrant_subdir: str = "qdrant",
    history_db_name: str = "history.db",
) -> dict[str, Any]:
    resolved_mem0_dir = Path(mem0_dir).resolve()
    embedding_dims = _fastembed_model_dims(fastembed_model)
    collection_name = (
        f"{collection_prefix}_{_collection_suffix(fastembed_model)}_{embedding_dims}d"
    )
    return {
        "llm": {
            "provider": "deepseek",
            "config": {
                "api_key": deepseek_key,
                "model": _read_model(),
                "temperature": 0.0,
                "max_tokens": 1000,
                "deepseek_base_url": "https://api.deepseek.com",
            },
        },
        "embedder": {
            "provider": "fastembed",
            "config": {
                "model": fastembed_model,
            },
        },
        "vector_store": {
            "provider": "qdrant",
            "config": {
                "collection_name": collection_name,
                "embedding_model_dims": embedding_dims,
                "path": str(resolved_mem0_dir / qdrant_subdir),
            },
        },
        "history_db_path": str(resolved_mem0_dir / history_db_name),
    }


def _fastembed_model_dims(model_name: str) -> int:
    if model_name == "BAAI/bge-small-zh-v1.5":
        return 512
    try:
        from fastembed import TextEmbedding

        return TextEmbedding.get_embedding_size(model_name)
    except Exception as exc:
        raise MemoryConfigurationError(
            f"Failed to resolve embedding dimensions for fastembed model '{model_name}'."
        ) from exc


def create_default_long_term_memory_service(
    *,
    mem0_client: Any | None = None,
    planner_llm: Any | None = None,
    llm_trace_store: LLMTraceStore | None = None,
) -> LongTermMemoryService:
    resolved_planner_llm = (
        planner_llm
        if planner_llm is not None
        else create_deepseek_chat_llm(
            trace_store=llm_trace_store,
        )
    )
    return LongTermMemoryService(
        mem0_client=mem0_client or create_default_mem0_client(),
        planner=LongTermMemoryPlanner(llm=resolved_planner_llm),
        top_k=_read_int("LONG_TERM_MEMORY_TOP_K", 10),
        candidate_k=_read_int("LONG_TERM_MEMORY_CANDIDATE_K", 30),
        semantic_weight=_read_float("LONG_TERM_MEMORY_SEMANTIC_WEIGHT", 0.85),
        recency_weight=_read_float("LONG_TERM_MEMORY_RECENCY_WEIGHT", 0.15),
        time_decay_days=_read_float("LONG_TERM_MEMORY_TIME_DECAY_DAYS", 180.0),
    )


def create_default_conversation_archive_service(
    *,
    mem0_client: Any | None = None,
) -> ConversationArchiveService | None:
    if not _read_bool("CONVERSATION_ARCHIVE_ENABLED", True):
        return None
    return ConversationArchiveService(
        mem0_client=mem0_client
        or create_default_mem0_client(
            collection_prefix="qq_group_chatter_archive",
            qdrant_subdir="qdrant-archive",
            history_db_name="archive-history.db",
        ),
        enabled=True,
        top_k=_read_int("CONVERSATION_ARCHIVE_TOP_K", 5),
        candidate_k=_read_int("CONVERSATION_ARCHIVE_CANDIDATE_K", 20),
        semantic_weight=_read_float("CONVERSATION_ARCHIVE_SEMANTIC_WEIGHT", 0.85),
        recency_weight=_read_float("CONVERSATION_ARCHIVE_RECENCY_WEIGHT", 0.15),
        time_decay_days=_read_float("CONVERSATION_ARCHIVE_TIME_DECAY_DAYS", 90.0),
        max_messages_per_conversation=_read_int(
            "CONVERSATION_ARCHIVE_MAX_MESSAGES_PER_CONVERSATION",
            100_000,
        ),
    )


def create_default_orchestrator(
    *,
    chat_llm: Any | None = None,
    planner_llm: Any | None = None,
    mem0_client: Any | None = None,
) -> ChatOrchestrator:
    """Create an orchestrator for tests or custom wiring.

    Production entrypoints should use create_default_application() so the
    long-term memory worker is started and stopped with the bot lifecycle.
    """
    llm_trace_store = create_default_llm_trace_store()
    resolved_chat_llm = (
        chat_llm
        if chat_llm is not None
        else create_deepseek_chat_llm(trace_store=llm_trace_store)
    )
    from qq_group_chatter.agent.harness import Harness
    history = ShortTermMemoryService(
        max_messages_per_conversation=_read_int("SHORT_TERM_MEMORY_MAX_MESSAGES", 1000)
    )
    harness = Harness(history, Path(setting("MEM0_DIR", ".mem0")) / "harness") if hasattr(resolved_chat_llm, "ainvoke_messages") else None
    return ChatOrchestrator(
        short_term_limit=_read_int("SHORT_TERM_MEMORY_PROMPT_MESSAGES", 100),
        short_term_memory=history,
        long_term_memory=create_default_long_term_memory_service(
            mem0_client=mem0_client,
            planner_llm=planner_llm,
            llm_trace_store=llm_trace_store,
        ),
        chat_agent=ChatAgent(llm=resolved_chat_llm, harness=harness, json_output_enabled=_read_bool("CHAT_JSON_OUTPUT_ENABLED", False)),
    )


def create_default_application(
    *,
    chat_llm: Any | None = None,
    planner_llm: Any | None = None,
    mem0_client: Any | None = None,
    conversation_archive_mem0_client: Any | None = None,
) -> ChatBotApplication:
    llm_trace_store = create_default_llm_trace_store()
    resolved_chat_llm = (
        chat_llm
        if chat_llm is not None
        else create_deepseek_chat_llm(trace_store=llm_trace_store)
    )
    web_search = None
    tools = ToolRegistry()
    tools.register(group_keywords.tool())
    from qq_group_chatter.services.rsi_source import project_source_tool
    tools.register(project_source_tool())
    for tool in GroupTools().tools():
        tools.register(tool)
    if _read_bool("WEB_SEARCH_ENABLED", True):
        key = setting("DEEPSEEK_API_KEY", "")
        if not key:
            raise ValueError("DEEPSEEK_API_KEY is required when web search is enabled")
        search = DeepSeekSearchClient(key, timeout_seconds=_read_float("WEB_SEARCH_TIMEOUT_SECONDS", 8))
        for tool in search.tools():
            tools.register(tool)
    tools.load_config()
    memory_client = mem0_client or create_default_mem0_client()
    long_term_memory = create_default_long_term_memory_service(
        mem0_client=memory_client,
        planner_llm=planner_llm,
        llm_trace_store=llm_trace_store,
    )
    conversation_archive = create_default_conversation_archive_service(
        mem0_client=conversation_archive_mem0_client or mem0_client
    )
    if conversation_archive is not None:
        tools.register(conversation_archive.recall_tool())
    image_service = create_default_image_service()
    history = create_default_short_term_memory_service()
    stickers = None
    if image_service.enabled and _read_bool("STICKERS_ENABLED", True):
        stickers = Stickers(setting("STICKERS_PATH", ".mem0/stickers.sqlite3"), image_service,
            history, resolved_chat_llm, getattr(memory_client, "embedding_model", None),
            auto=_read_bool("STICKERS_AUTO_LEARN", True), limit=_read_int("STICKERS_PER_GROUP", 0))
        for tool in stickers.tools():
            tools.register(tool)
    from qq_group_chatter.agent.harness import Harness
    harness = Harness(history, Path(setting("MEM0_DIR", ".mem0")) / "harness")
    repeat = None
    threshold = _read_int("GROUP_REPEAT_THRESHOLD", 3)
    if _read_bool("GROUP_REPEAT_ENABLED", True) and threshold > 0:
        repeat = GroupRepeat(image_service, threshold=threshold)
    orchestrator = ChatOrchestrator(
        group_repeat=repeat,
        stickers=stickers,
        short_term_limit=_read_int("SHORT_TERM_MEMORY_PROMPT_MESSAGES", 100),
        short_term_memory=history,
        long_term_memory=long_term_memory,
        conversation_archive=conversation_archive,
        chat_agent=ChatAgent(llm=resolved_chat_llm, tools=tools, harness=harness,
                             image_service=image_service),
        web_search=web_search,
        image_service=image_service,
    )
    admin_id = _read_int("RSI_ADMIN_QQ", 0)
    general = setting("RSI_ENABLED", "false").lower() == "true"
    cases = setting("RSI_BAD_CASE_ENABLED", "false").lower() == "true" and setting("RSI_EXECUTOR", "local") == "mac"
    if (general or cases) and admin_id > 0:
        from qq_group_chatter.services.rsi_live import LiveRSI
        live = LiveRSI(admin_id, resolved_chat_llm,
                       Path(setting("MEM0_DIR", ".mem0")) / "rsi", setting("RSI_NODE", ""))
        if setting("RSI_EXECUTOR", "local") == "mac":
            from qq_group_chatter.services.mac_delivery import Delivery
            live.delivery = Delivery(live, ".mem0/rsi")
        if general:
            for tool in live.tools():
                tools.register(tool)
        if cases:
            from qq_group_chatter.services.rsi_cases import BadCases
            for tool in BadCases(live, trace=llm_trace_store.database if llm_trace_store.enabled else None).tools():
                tools.register(tool)
        orchestrator.live_rsi = live
    for tool in TeamTools(record_sent_message=orchestrator.record_sent_message).tools():
        tools.register(tool)
    weather = Weather(record_sent_message=orchestrator.record_sent_message, llm=resolved_chat_llm)
    tools.register(weather.tool())
    scheduled_tasks = ScheduledTasks(orchestrator=orchestrator)
    tools.register(scheduled_tasks.tool())
    return ChatBotApplication(
        scheduled_tasks=scheduled_tasks,
        stickers=stickers,
        weather=weather,
        orchestrator=orchestrator,
        long_term_memory=long_term_memory,
        conversation_archive=conversation_archive,
        web_search=web_search,
        llm_trace_store=llm_trace_store,
        image_service=image_service,
        tools=tools,
    )


def create_default_image_service() -> ImageUnderstandingService:
    return ImageUnderstandingService(
        path=Path(os.getenv("MEM0_DIR") or _read_dotenv_key("MEM0_DIR") or ".mem0") / "images",
        enabled=_read_bool("IMAGE_UNDERSTANDING_ENABLED", True),
        max_images=_read_int("IMAGE_UNDERSTANDING_MAX_IMAGES_PER_REQUEST", 2),
        max_per_message=_read_int("IMAGE_UNDERSTANDING_MAX_IMAGES_PER_MESSAGE", 0),
        max_bytes=_read_int("IMAGE_UNDERSTANDING_MAX_BYTES_PER_IMAGE", 8 * 1024 * 1024),
        timeout=_read_float("IMAGE_UNDERSTANDING_TIMEOUT_SECONDS", 8),
        concurrency=_read_int("IMAGE_UNDERSTANDING_DOWNLOAD_CONCURRENCY", 3),
    )


def create_default_short_term_memory_service() -> ShortTermMemoryService:
    return ShortTermMemoryService(
        max_messages_per_conversation=_read_int("SHORT_TERM_MEMORY_MAX_MESSAGES", 1000),
        path=os.getenv("SHORT_TERM_MEMORY_PATH")
        or _read_dotenv_key("SHORT_TERM_MEMORY_PATH")
        or ".mem0/short-term-memory.jsonl",
    )


def create_default_llm_trace_store() -> LLMTraceStore:
    if not _read_bool("QQ_GROUP_CHATTER_LLM_TRACE_ENABLED", True):
        return LLMTraceStore.disabled()
    path = os.getenv("QQ_GROUP_CHATTER_LLM_TRACE_PATH") or _read_dotenv_key(
        "QQ_GROUP_CHATTER_LLM_TRACE_PATH"
    )
    return LLMTraceStore.enabled_store(
        path=path or "logs/llm-traces.jsonl",
        max_records=_read_int("QQ_GROUP_CHATTER_LLM_TRACE_MAX_RECORDS", 500),
    )


def _read_bool(env_name: str, default: bool) -> bool:
    raw = os.getenv(env_name) or _read_dotenv_key(env_name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _read_int(env_name: str, default: int) -> int:
    raw = os.getenv(env_name) or _read_dotenv_key(env_name)
    if raw is None:
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _read_float(env_name: str, default: float) -> float:
    raw = os.getenv(env_name) or _read_dotenv_key(env_name)
    if raw is None:
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default
