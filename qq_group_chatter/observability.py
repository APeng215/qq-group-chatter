from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import traceback
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from uuid import uuid4

from qq_group_chatter.time_utils import LOCAL_TIMEZONE
from typing import Any, Iterator

from prometheus_client import Counter, Gauge, Histogram


logger = logging.getLogger("qq_group_chatter")
_ledger = None
_revision = None
_run_id = uuid4().hex[:12]
_context = ContextVar("case_context", default={})


@contextmanager
def case_context(**fields):
    token = _context.set({**_context.get(), **fields})
    try:
        yield fields
    finally:
        _context.reset(token)



SENSITIVE_LOG_PATTERNS = [
    re.compile(r"\b\d{11}\b"),
    re.compile(r"(?i)\b(user_id|group_id|self_id)\s*[:=]\s*\d{5,12}\b"),
    re.compile(r"(?i)\bconversation_id\s*[:=]\s*qq_(?:group|private):\d{5,12}\b"),
    re.compile(r"\bqq_(?:user|group|private):\d{5,12}\b"),
    re.compile(
        r"(?i)\b(password|passwd|token|api[\s_-]?key|secret|bearer)\b\s*[:=：是为]\s*['\"]?[^'\"\s,;]+"
    ),
    re.compile(r"(密码|口令|令牌|密钥|秘钥|接口密钥)\s*[:=：是为]\s*['\"]?[^'\"\s,;]+"),
    re.compile(r"(?i)\b(?:sk|ak)-[a-z0-9][a-z0-9_-]{6,}\b"),
]


MESSAGES_TOTAL = Counter(
    "qq_bot_messages_total",
    "Messages handled by the bot.",
    ["conversation_type", "result"],
)
RESPONSE_LATENCY_SECONDS = Histogram(
    "qq_bot_response_latency_seconds",
    "End-to-end response latency.",
)
LLM_LATENCY_SECONDS = Histogram(
    "qq_bot_llm_latency_seconds",
    "LLM call latency.",
    ["component"],
)
MEM0_SEARCH_LATENCY_SECONDS = Histogram(
    "qq_bot_mem0_search_latency_seconds",
    "Mem0 search latency.",
    ["scope"],
)
MEM0_ADD_LATENCY_SECONDS = Histogram(
    "qq_bot_mem0_add_latency_seconds",
    "Mem0 add latency.",
    ["scope"],
)
MEM0_ADD_TOTAL = Counter(
    "qq_bot_mem0_add_total",
    "Mem0 add attempts.",
    ["scope", "result"],
)
MEMORY_INGESTION_QUEUE_SIZE = Gauge(
    "qq_bot_memory_ingestion_queue_size",
    "Pending long-term memory ingestion jobs.",
)
MEMORY_CANDIDATES_TOTAL = Counter(
    "qq_bot_memory_candidates_total",
    "Long-term memory candidates.",
    ["scope", "kind", "result"],
)
MEMORY_DUPLICATE_SKIPS_TOTAL = Counter(
    "qq_bot_memory_duplicate_skips_total",
    "Duplicate long-term memory candidates skipped.",
    ["scope"],
)
ERRORS_TOTAL = Counter(
    "qq_bot_errors_total",
    "Errors by stage and type.",
    ["stage", "error_type"],
)
IMAGE_DOWNLOAD_TOTAL = Counter(
    "qq_bot_image_download_total", "Image downloads by result.", ["result"],
)
IMAGE_DOWNLOAD_LATENCY_SECONDS = Histogram(
    "qq_bot_image_download_latency_seconds", "Image download and validation latency.",
)


def hash_identifier(value: str | None) -> str | None:
    if value is None:
        return None
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:12]


def conversation_log_fields(context: Any) -> dict[str, Any]:
    return {
        "conversation_id_hash": hash_identifier(getattr(context, "conversation_id", None)),
        "conversation_type": getattr(context, "conversation_type", None),
        "user_id_hash": hash_identifier(getattr(context, "user_id", None)),
        "group_id_hash": hash_identifier(getattr(context, "group_id", None)),
        "bot_id_hash": hash_identifier(getattr(context, "bot_user_id", None)),
        "reply_to_hash": hash_identifier(getattr(context, "reply_to_message_id", None)),
        "message_id_hash": hash_identifier(getattr(context, "message_id", None)),
        "round_id": getattr(context, "round_id", None),
    }


def log_event(event: str, *, severity=logging.INFO, **fields: Any) -> None:
    payload = {"ts": datetime.now(LOCAL_TIMEZONE).isoformat(timespec="milliseconds"),
               "run_id": _run_id, "event": event, **_context.get(), **fields}
    if _revision:
        payload["revision"] = _revision
    if _ledger is not None:
        try:
            _ledger.submit(payload)
        except Exception:
            pass  # Observation must not change the business result.
    logger.log(severity, json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=lambda _: "[REDACTED]"),
               extra={"case_event": True})


def record_error(stage: str, error: BaseException) -> None:
    error_type = type(error).__name__
    ERRORS_TOTAL.labels(stage=stage, error_type=error_type).inc()
    # Exceptions from third parties can contain complete messages and credentials.
    frames = [f"{frame.name}:{frame.lineno}" for frame in traceback.extract_tb(error.__traceback__)]
    log_event("error", severity=logging.ERROR, stage=stage, error_type=error_type,
              message="[REDACTED]", Traceback=frames)


def sanitize_log_text(value: str) -> str:
    sanitized = value
    for pattern in SENSITIVE_LOG_PATTERNS:
        sanitized = pattern.sub(_redact_log_match, sanitized)
    return sanitized


def _redact_log_match(match: re.Match[str]) -> str:
    text = match.group(0)
    if ":" in text and text.startswith("qq_"):
        prefix = text.split(":", 1)[0]
        return f"{prefix}:[REDACTED]"
    if "=" in text:
        return f"{text.split('=', 1)[0]}=[REDACTED]"
    if ":" in text:
        return f"{text.split(':', 1)[0]}:[REDACTED]"
    return "[REDACTED]"


@contextmanager
def observe_duration(
    *,
    metric: Histogram,
    log_name: str,
    labels: dict[str, str] | None = None,
    log_fields: dict[str, Any] | None = None,
) -> Iterator[None]:
    start = time.perf_counter()
    try:
        yield
    finally:
        duration = time.perf_counter() - start
        if labels:
            metric.labels(**labels).observe(duration)
        else:
            metric.observe(duration)
        log_event(
            log_name,
            duration_ms=round(duration * 1000, 3),
            **(log_fields or {}),
        )
