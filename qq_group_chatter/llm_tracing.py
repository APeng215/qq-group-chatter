from __future__ import annotations

import copy
import json
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import copy_context
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from qq_group_chatter.observability import log_event, record_error, sanitize_log_text
from qq_group_chatter.token_usage import TokenLedger, feature


# One FIFO across stores so a second reader of the same path can see queued writes.
# Python joins the thread on exit. The application also flushes on graceful stop.
_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="llm-trace")


@dataclass
class LLMTraceStore:
    path: Path
    max_records: int = 500
    enabled: bool = True

    def __init__(self, path: str | Path, max_records: int = 500, enabled: bool = True):
        self.path = Path(path)
        self.max_records = max(1, int(max_records))
        self.enabled = enabled
        self.database = self.path.with_suffix(".sqlite3") if self.path.suffix == ".jsonl" else Path(str(self.path) + ".sqlite3")
        self._ready = False
        self.ledger = TokenLedger(self.path)

    @classmethod
    def disabled(cls) -> "LLMTraceStore":
        return cls(path="logs/llm-traces.jsonl", enabled=False)

    @classmethod
    def enabled_store(
        cls,
        *,
        path: str | Path = "logs/llm-traces.jsonl",
        max_records: int = 500,
    ) -> "LLMTraceStore":
        return cls(path=path, max_records=max_records, enabled=True)

    def record_start(
        self,
        *,
        component: str,
        operation: str,
        model: str,
        thinking: str,
        temperature: float,
        response_format: dict[str, Any] | None,
        messages: list[dict[str, Any]],
        current_user_message: str | None = None,
        image_context: dict[str, Any] | None = None,
        round_id: str | None = None,
        attempt: int | None = None,
    ) -> str:
        trace_id = uuid.uuid4().hex
        event = {
            "event": "start",
            "trace_id": trace_id,
            "created_at": _now_iso(),
            "component": component,
            "operation": operation,
            "model": model,
            "thinking": thinking,
            "temperature": temperature,
            "response_format": response_format,
            "messages": messages,
            "status": "running",
        }
        if current_user_message:
            event["current_user_message"] = current_user_message
        if image_context is not None:
            event["image_context"] = image_context
        if round_id is not None:
            event["round_id"] = round_id
        if attempt is not None:
            event["attempt"] = attempt
        self._append_event(event)
        return trace_id

    def record_success(
        self,
        *,
        trace_id: str,
        response_text: str,
        raw_response: dict[str, Any] | None = None,
        reasoning_content: str | None = None,
        usage: dict[str, Any] | None,
        duration_ms: float,
    ) -> None:
        event = {
            "event": "success",
            "trace_id": trace_id,
            "updated_at": _now_iso(),
            "response_text": response_text,
            "usage": usage,
            "duration_ms": round(float(duration_ms), 3),
            "status": "success",
        }
        if reasoning_content:
            event["reasoning_content"] = reasoning_content
        if raw_response is not None:
            event["raw_response"] = raw_response
        self._append_event(event)

    def record_error(
        self,
        *,
        trace_id: str,
        error: BaseException,
        duration_ms: float,
    ) -> None:
        self._append_event(
            {
                "event": "error",
                "trace_id": trace_id,
                "updated_at": _now_iso(),
                "duration_ms": round(float(duration_ms), 3),
                "status": "error",
                "error_type": type(error).__name__,
                "error_message": sanitize_log_text(str(error)),
            }
        )

    def record_result(
        self,
        *,
        trace_id: str,
        parsed_action: str,
        final_reply: str | None = None,
        fallback_reason: str | None = None,
        search_query: str | None = None,
        search_notice: str | None = None,
        validation_error: str | None = None,
        tool_events: list[dict[str, Any]] | None = None,
    ) -> None:
        event = {
            "event": "result",
            "trace_id": trace_id,
            "updated_at": _now_iso(),
            "parsed_action": parsed_action,
        }
        if final_reply is not None:
            event["final_reply"] = final_reply
        if fallback_reason is not None:
            event["fallback_reason"] = fallback_reason
        if validation_error is not None:
            event["validation_error"] = validation_error
        if search_query is not None:
            event["search_query"] = search_query
        if search_notice is not None:
            event["search_notice"] = search_notice
        if tool_events is not None:
            event["tool_events"] = tool_events
        self._append_event(event)

    def snapshot(self) -> dict[str, Any]:
        if not self.enabled:
            traces: list[dict[str, Any]] = []
            errors: list[str] = ["LLM trace store is disabled."]
        else:
            self.flush()
            with closing(self._connect()) as db:
                traces = []
                errors = []
                rows = db.execute("""SELECT metadata, messages FROM traces JOIN payloads USING(id)
                    ORDER BY created DESC, traces.rowid DESC LIMIT ?""", (self.max_records,))
                for metadata, messages in rows:
                    trace = json.loads(metadata)
                    trace["messages"] = json.loads(messages)
                    traces.append(trace)
            for trace in traces:
                trace["token_feature"] = feature(trace)
        return {
            "generated_at": _now_iso(),
            "summary": _summary(traces),
            "traces": traces,
            "errors": errors,
        }

    def _connect(self):
        db = sqlite3.connect(self.database, timeout=10)
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def _initialize(self):
        if self._ready:
            return
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS traces(
                id TEXT PRIMARY KEY, created TEXT, metadata TEXT, last_calls TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS newest ON traces(created DESC)")
            db.execute("""CREATE TABLE IF NOT EXISTS payloads(
                id TEXT PRIMARY KEY REFERENCES traces(id) ON DELETE CASCADE, messages TEXT)""")
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                if self.path.is_file():
                    with self.path.open(encoding="utf-8-sig") as legacy:
                        for line in legacy:
                            try:
                                event = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            if isinstance(event, dict) and event.get("trace_id"):
                                self._merge(db, event)
                db.execute("PRAGMA user_version=1")
            self._prune(db)
        self._ready = True

    def _prune(self, db):
        db.execute("""DELETE FROM traces WHERE rowid IN
            (SELECT rowid FROM traces ORDER BY created DESC, rowid DESC LIMIT -1 OFFSET ?)""",
            (self.max_records,))

    def _merge(self, db, event):
        key = event["trace_id"]
        old = db.execute("SELECT metadata,last_calls FROM traces WHERE id=?", (key,)).fetchone()
        if not old and "messages" not in event and "created_at" not in event:
            return  # A late update cannot resurrect a cleared or evicted trace.
        meta = json.loads(old[0]) if old else {}
        meta.update({k: v for k, v in event.items() if k not in {"event", "messages"}})
        meta.setdefault("created_at", event.get("updated_at") or _now_iso())
        meta.setdefault("status", "running")
        calls = json.loads(old[1]) if old else []
        if "messages" in event:
            calls = next((m["tool_calls"] for m in reversed(event["messages"])
                          if m.get("role") == "assistant" and m.get("tool_calls")), [])
            # Only names are needed to classify usage at completion.
            calls = [{"name": (c.get("function") or c).get("name")} for c in calls]
        db.execute("""INSERT INTO traces VALUES (?,?,?,?) ON CONFLICT(id)
            DO UPDATE SET metadata=excluded.metadata,last_calls=excluded.last_calls""",
            (key, meta["created_at"], json.dumps(meta, ensure_ascii=False, default=str), json.dumps(calls)))
        if not old or "messages" in event:
            db.execute("INSERT OR REPLACE INTO payloads VALUES (?,?)",
                       (key, json.dumps(event.get("messages", []), ensure_ascii=False, default=str)))
        if meta["status"] in ("success", "error") and event.get("event") != "result":
            summary = dict(meta, messages=[{"role": "assistant", "tool_calls": calls}])
            try:
                self.ledger.record([summary], key)
            except Exception as exc:
                record_error("token_usage", exc)

    def _append_event(self, event):
        if self.enabled:
            # Freeze mutable tool arguments before handing off. Strings are shared.
            _writer.submit(copy_context().run, self._write, copy.deepcopy(event), time.perf_counter())

    def _write(self, event, queued):
        start = time.perf_counter()
        try:
            self._initialize()
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                self._merge(db, event)
                if event["event"] == "start":
                    self._prune(db)
            log_event("trace_written", trace_id=event["trace_id"], phase=event["event"],
                      queue_ms=round((start - queued) * 1000, 2),
                      duration_ms=round((time.perf_counter() - start) * 1000, 2),
                      api_ms=event.get("duration_ms"))
        except Exception as exc:
            record_error("trace_write", exc)

    def flush(self):
        if self.enabled:
            _writer.submit(self._initialize).result()

    def clear(self):
        if self.enabled:
            _writer.submit(self._clear).result()

    def _clear(self):
        self._initialize()
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM traces")
            if self.path.exists():
                self.path.write_text("", encoding="utf-8")

    def token_snapshot(self):
        if not self.enabled:
            return {"disabled": True, "rows": []}
        self.flush()
        return self.ledger.snapshot()


def _summary(traces: list[dict[str, Any]]) -> dict[str, Any]:
    durations = [
        float(trace["duration_ms"])
        for trace in traces
        if trace.get("component") == "chat_agent"
        and isinstance(trace.get("duration_ms"), int | float)
    ]
    average_duration_ms = round(sum(durations) / len(durations), 3) if durations else 0
    return {
        "total": len(traces),
        "running": sum(1 for trace in traces if trace.get("status") == "running"),
        "success": sum(1 for trace in traces if trace.get("status") == "success"),
        "error": sum(1 for trace in traces if trace.get("status") == "error"),
        "average_duration_ms": average_duration_ms,
    }


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat().replace("+00:00", "Z")
