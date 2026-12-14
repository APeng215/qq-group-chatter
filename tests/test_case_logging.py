import asyncio
import json
import os
import subprocess
import sys
from types import SimpleNamespace

from qq_group_chatter.observability import case_context, conversation_log_fields, log_event
from scripts.inspect_case import main


async def test_parallel_cases_reset(caplog):
    caplog.set_level("INFO", logger="qq_group_chatter")

    async def emit(key):
        ctx = SimpleNamespace(round_id=key, user_id=123456789, message_id="private-message-id")
        with case_context(**conversation_log_fields(ctx)):
            await asyncio.sleep(0)
            log_event("step", expected=key)

    await asyncio.gather(emit("first"), emit("second"))
    log_event("idle")
    rows = [json.loads(r.message) for r in caplog.records if getattr(r, "case_event", False)]
    assert len(rows) == 3
    assert all(r["round_id"] == r["expected"] for r in rows[:2])
    assert "round_id" not in rows[2]
    assert "123456789" not in caplog.text and "private-message-id" not in caplog.text


def test_real_runtime_case_sink(tmp_path):
    script = """
from qq_group_chatter.logging_config import configure_runtime_logging
from qq_group_chatter.observability import case_context, log_event, record_error
from nonebot.log import logger
configure_runtime_logging()
logger.info("unrelated")
with case_context(round_id="abc"):
    log_event("message_route", route="chat")
    try:
        raise ValueError("private-text-123456789")
    except Exception as exc:
        record_error("test", exc)
logger.complete()
logger.remove()
"""
    env = dict(os.environ, QQ_GROUP_CHATTER_LOG_DIR=str(tmp_path), QQ_GROUP_CHATTER_LOG_LEVEL="INFO",
               QQ_GROUP_CHATTER_FILE_LOG_ENABLED="true", QQ_GROUP_CHATTER_FILE_LOG_LEVEL="INFO")
    subprocess.run([sys.executable, "-c", script], env=env, check=True, timeout=15)
    raw = (tmp_path / "cases.jsonl").read_text("utf-8")
    assert "private-text" not in raw and "unrelated" not in raw
    first, error = map(json.loads, raw.splitlines())
    assert first["run_id"] == error["run_id"]
    assert first["round_id"] == error["round_id"] == "abc"
    assert first["ts"].endswith("+08:00")
    assert error["event"] == "error" and error["error_type"] == "ValueError"


def test_case_query_across_rotation(tmp_path, capsys):
    def line(event, key, **fields):
        return json.dumps(dict(ts="2026-12-15T00:49:20+08:00", event=event, round_id=key, **fields)) + "\n"

    (tmp_path / "cases.2026-12-15.jsonl").write_text(
        line("model_response", "a", trace_id="t") + line("task_changed", "a", task_id="x"))
    (tmp_path / "cases.jsonl").write_text(line("other", "b") + line("task_delivery", "c", task_id="x") + "{")
    (tmp_path / "llm-traces.jsonl").write_text(line("private", "a"))
    main(["--dir", str(tmp_path), "--task", "x", "--since", "2026-12-15 00:49"])
    assert [json.loads(s)["event"] for s in capsys.readouterr().out.splitlines()] == [
        "model_response", "task_changed", "task_delivery"]
    main(["--dir", str(tmp_path), "--trace", "t", "--until", "2026-12-15 00:49"])
    assert not capsys.readouterr().out
