import json
import sqlite3
import time
from datetime import datetime
from unittest.mock import Mock

import pytest

from qq_group_chatter import observability as obs
from qq_group_chatter import health_monitor as monitor
from qq_group_chatter.memory_dashboard import observability_api
from qq_group_chatter.services.mac_queue import observe_rpc
from qq_group_chatter.telemetry import Ledger, report
from qq_group_chatter.time_utils import LOCAL_TIMEZONE


def test_ledger_restart_and_drilldown(tmp_path, monkeypatch):
    path = tmp_path / "ops.db"
    for i, route in enumerate(("observe", "chat", "chat", "chat")):
        ledger = Ledger(path)
        ledger.thread.start()
        monkeypatch.setattr(obs, "_ledger", ledger)
        monkeypatch.setattr(obs, "_revision", "d"*40)
        with obs.case_context(round_id=str(i)*32):
            obs.log_event("message_route", route=route, user_id="123456789", text="private",
                          image_url="hidden", arguments="hidden", message="private")
            if i == 1:
                obs.log_event("model_completed", model="deepseek-flash", trace_id="e"*32,
                              prompt_tokens=123, cached=50, duration_ms=350)
                obs.log_event("reply_sent")
            if i == 2:
                obs.log_event("error", error_type="RuntimeError", stage="send_reply", message="private")
            if i != 3:
                obs.log_event("message_finished", duration_ms=100*i)
        ledger.close()
    snap = report(path)
    assert snap["summary"] == dict(received=4, observed=1, addressed=3, replied=1, no_reply=1,
                                   unfinished=1, affected=1, p95_ms=200)
    assert snap["calls"][0]["input"] == 123
    assert snap["calls"][0]["cached"] == 50
    assert len(report(path, failures=True)["rounds"]) == 2
    detail = report(path, key="e"*32)
    assert [e["event"] for e in detail["events"]] == ["message_route", "model_completed",
                                                       "reply_sent", "message_finished"]
    assert detail["events"][0]["revision"] == "d"*40
    with sqlite3.connect(path) as db:
        values = str(db.execute("select * from events").fetchall())
        assert not any(x in values for x in ("123456789", "private", "hidden", "arguments"))
    assert not report(path, until=time.time()-10)["summary"]["received"]


def test_alerts_debounce_and_recovery(monkeypatch):
    log = Mock()
    monkeypatch.setattr(obs, "log_event", log)
    alerts = monitor.Alerts()
    for n in [0, 0, 0, 1, 1]:
        alerts.observe({"connections": n, "events": [dict(number=5, code=41, at="2026-01-01")]})
    assert [c.args[0] for c in log.call_args_list if c.args[0] != "host_sample"] == [
        "windows_event", "alert", "recovered"]


def test_retention_overflow_task_and_rsi(tmp_path):
    path = tmp_path / "ledger"
    ledger = Ledger(path, capacity=1)
    ledger.submit(dict(event="old", ts="2000-01-01T00:00:00+08:00"))
    ledger.submit({})
    assert ledger.dropped == 1
    ledger.thread.start()
    ledger.close()
    assert not report(path)["groups"]
    ledger = Ledger(path)
    ledger.thread.start()
    ledger.submit(dict(event="task_delivery", task_id="b"*12, result="send_unconfirmed",
                       ts=datetime.now(LOCAL_TIMEZONE).isoformat()))
    ledger.close()
    assert report(path)["incidents"][0]["task_id"] == "b"*12
    observe_rpc({"op": "claim"}, {"id": "c"*64, "lease": "private", "spec": "private"}, path)
    observe_rpc({"op": "stage", "id": "c"*64, "revision": "e"*40}, {"ok": True}, path)
    events = report(path, key="c"*64)["events"]
    assert [e["action"] for e in events] == ["claim", "stage"]
    assert "private" not in str(events)


async def test_api_input_and_no_database_creation(tmp_path, monkeypatch):
    path = tmp_path / "missing"
    monkeypatch.setattr(monitor, "PATH", path)
    assert (await observability_api({})).status_code == 503
    assert not path.exists()
    for query in [{"hours": "nan"}, {"key": "' OR 1"}, {"hours": "800"}, {"offset": "-1"}]:
        assert (await observability_api(query)).status_code == 400
    ledger = Ledger(path)
    ledger.thread.start()
    ledger.close()
    result = await observability_api({})
    assert json.loads(result.content)["summary"]["received"] == 0


async def test_group_entry_observation_and_failed_delivery(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from qq_group_chatter.plugins import chat
    from qq_group_chatter.models import PendingAssistantReply

    class Event(SimpleNamespace):
        def get_plaintext(self):
            return "hello"

    monkeypatch.setattr(chat, "GroupMessageEvent", Event)
    monkeypatch.setattr(chat, "CHAT_KEYWORD_TRIGGER_ENABLED", False)
    event = Event(message_type="group", to_me=False, self_id=120001, group_id=120002,
                  user_id=120003, message_id="message", time=1700000000,
                  sender=SimpleNamespace(card="alice", nickname="alice"))
    path = tmp_path / "test.sqlite3"
    ledger = Ledger(path)
    ledger.thread.start()
    monkeypatch.setattr(obs, "_ledger", ledger)

    async def handle_message(*, context, **kwargs):
        return PendingAssistantReply(context=context, content="test", timestamp=1700000000, user_message="hello")

    bot = SimpleNamespace(send=AsyncMock(side_effect=RuntimeError("not public")))
    service = SimpleNamespace(record_user_message=AsyncMock(), handle_message=handle_message)
    try:
        await chat._handle_message_event(bot, event, service)
        bot.send.assert_not_called()
        event.to_me = True
        with pytest.raises(RuntimeError):
            await chat._handle_message_event(bot, event, service)
    finally:
        ledger.close()
    snapshot = report(path)
    assert snapshot["summary"]["observed"] == 1
    assert snapshot["summary"]["no_reply"] == 1
    assert not snapshot["summary"]["replied"]
    assert "not public" not in str(snapshot)
    assert any(row.get("stage") == "send_reply" for row in snapshot["incidents"])


def test_sampling_and_external_probe_are_read_only(tmp_path, monkeypatch):
    from scripts.inspect_health import probe
    from types import SimpleNamespace
    import subprocess
    ledger = Ledger(tmp_path / "ops.db")
    ledger.thread.start()
    for i in range(3):
        ledger.submit(dict(event="model_failed", ts=datetime.now(LOCAL_TIMEZONE).isoformat()))
    ledger.close()
    assert monitor.sample(ledger.path, None)["model_errors"] == 3
    for code, output, status in [(255,b"", "ssh_unreachable"),(0,b"offline","service_unhealthy"),
                                 (0,b"ok","healthy"),(1,b"","probe_failed")]:
        runner = Mock(return_value=SimpleNamespace(returncode=code, stdout=output))
        monkeypatch.setattr(subprocess, "run", runner)
        assert probe() == status
        assert runner.call_args.args[0][-1].endswith(" health")


def test_percentile_memory_and_query_limit(tmp_path):
    from qq_group_chatter.telemetry import P95, _slots, api_read
    p = P95()
    for n in range(1, 50001):
        p.step(n)
    assert 47500 <= p.finalize() <= 47500*1.01
    assert not p.values and len(p.bins) < 1300
    with _slots, _slots:
        assert api_read(tmp_path/"missing") is None


def test_minute_rollup_counts_partial_edges_once(tmp_path):
    path = tmp_path / "ops"
    start = int(time.time()//60)*60-240
    ledger = Ledger(path)
    ledger.thread.start()
    for seconds in [1, 30, 59, 60, 119, 120, 121, 125]:
        ledger.submit(dict(event="task_started", ts=datetime.fromtimestamp(
            start+seconds, LOCAL_TIMEZONE).isoformat()))
    ledger.close()
    for lower, upper, expected in [(0,60,3),(1,121,6),(29,59,1),(30,125,6),(60,120,2)]:
        rows = report(path, hours=(upper-lower)/3600, until=start+upper)
        assert rows["groups"][0]["n"] == expected


def test_bad_row_does_not_drop_first_event_of_next_batch(tmp_path):
    ledger = Ledger(tmp_path / "ops.db")
    ledger.submit({})
    for i in range(256):
        ledger.submit(dict(ts=datetime.now().isoformat(), event="message_route",
                           route="observe", round_id=f"{i:032x}"))
    ledger.thread.start()
    ledger.close()
    assert ledger.dropped == 1
    assert report(ledger.path)["summary"]["received"] == 256
