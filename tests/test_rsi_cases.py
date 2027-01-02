"""Real QQ event path and Harness, with synthetic transport and isolated jobs."""
from dataclasses import replace
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message
from nonebot.adapters.onebot.v11.event import Reply

from qq_group_chatter.agent.chat_agent import ChatAgent
from qq_group_chatter.agent.deepseek_llm import ToolModelResponse
from qq_group_chatter.agent.harness import Harness
from qq_group_chatter.agent.tools import ToolRegistry
from qq_group_chatter.models import LongTermMemoryBundle, QuotedMessage, build_group_conversation_context
from qq_group_chatter.orchestrator import ChatOrchestrator
from qq_group_chatter.plugins import chat
from qq_group_chatter.services.mac_delivery import Delivery
from qq_group_chatter.services.mac_project import SELECT, REVIEW, git, check_regression, Reject
from qq_group_chatter.services.mac_worker import Worker, Releases
from qq_group_chatter.services.reply_delivery import receipt_fields
from qq_group_chatter.services.rsi_cases import BadCases
from qq_group_chatter.services.short_term_memory import ShortTermMemoryService
from qq_group_chatter.telemetry import SCHEMA, encode
from test_rsi_dual import group, jobs
from test_rsi_project import repo_at
from test_rsi_publish import live, NOTE, reply

RID = "f" * 32
ARGS = dict(project=dict(name="修复计时", description="合成输入零分钟时只输出单位，应该显示数字零。",
                         acceptance=["零显示为0分钟", "非零保持原样"]),
            presentation=dict(NOTE, brief="修好计时为零时少了数字的问题。"))


def seed(directory, kind="reply_part_sent"):
    ctx = build_group_conversation_context(group_id=123, bot_user_id=201, user_id=101,
                                           message_id=1, timestamp=1, nickname="tester")
    receipt = receipt_fields(replace(ctx, round_id=RID), {"message_id": -9})
    with sqlite3.connect(directory / "observability.sqlite3") as db:
        db.executescript(SCHEMA)
        for event in [dict(event=kind, **receipt), dict(event="tool_finished", tool="clock",
                      result="returned", round_id=RID, arguments="PRIVATE")]:
            db.execute("INSERT INTO events(t,event,round_id,trace_id,task_id,job_id,bad,data) VALUES(?,?,?,?,?,?,?,?)",
                       encode(dict(event, ts="2026-01-01T00:00:00", revision="c"*40)))
    with sqlite3.connect(directory / "trace.db") as db:
        db.execute("CREATE TABLE traces(metadata)")
        db.execute("INSERT INTO traces VALUES(?)", (json.dumps(dict(component="chat_agent", round_id=RID,
                   response_text="分钟", current_user_message="PRIVATE", reasoning_content="PRIVATE")),))
    return replace(ctx, reply_to_message_id="-9", quoted_message=QuotedMessage("-9", "分钟", "201"))


def setup(live, tmp):
    live.delivery = Delivery(live, live.publisher.path.parent)
    registry = ToolRegistry()
    for tool in BadCases(live, tmp, tmp / "trace.db").tools():
        registry.register(tool)
    return registry


async def conversation(live, registry, tmp, model):
    history = ShortTermMemoryService()
    agent = ChatAgent(model, tools=registry, harness=Harness(history, tmp / "case-session"))
    memory = SimpleNamespace(search=AsyncMock(return_value=LongTermMemoryBundle([], [])), enqueue_ingestion=AsyncMock())
    orchestrator = ChatOrchestrator(short_term_memory=history, long_term_memory=memory, chat_agent=agent)
    orchestrator.live_rsi = live
    bot = live.provider("201")
    bot.send.return_value = {"message_id": 88}

    async def request(text, mid, ref=None):
        msg = Message(text)
        event = GroupMessageEvent(time=1700000000+mid, self_id=201, user_id=101, message_id=mid,
            post_type="message", message_type="group", sub_type="normal", group_id=123, original_message=msg,
            message=msg, raw_message=text, font=0, sender={"nickname": "tester"}, reply=ref, to_me=True)
        await chat._handle_message_event(bot, event, orchestrator)

    await request("神奈，计时为零的时候这条回复怎么只剩单位？查一下，先讨论别改。", 11,
                  Reply(time=1, message_id=-9, real_id=-9, message_type="group",
                        sender={"user_id": 201}, message=Message("分钟")))
    bot.call_api.assert_not_awaited()
    await request("神奈，按刚才的办法修复，0 要显示 0分钟，非零保持原样，提交修复方案吧。", 12)
    assert [c.args[0] for c in bot.call_api.await_args_list] == ["send_private_msg", "send_group_msg"]
    assert RID not in bot.call_api.await_args.kwargs["message"]
    assert not jobs(live)
    await group(live, "这版可以，就这么修吧")
    assert "已入队" in bot.send.await_args.args[-1]
    job, = jobs(live)
    assert RID in job["spec"]["case"] and "PRIVATE" not in json.dumps(job)
    return job


@pytest.mark.parametrize("outcome", ["deployed", "reverted"])
async def test_discuss_confirm_repair_and_report(live, tmp_path, monkeypatch, outcome):
    repo = repo_at(tmp_path)
    monkeypatch.chdir(repo)
    git(repo, "restore", "AGENTS.md")
    (repo / "qq_group_chatter/duration.py").write_text('def label(n): return str(n or "") + "分钟"\n')
    git(repo, "add", "qq_group_chatter/duration.py")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "fixture")
    ctx = seed(tmp_path)
    registry = setup(live, tmp_path)
    live.model.ainvoke.return_value = '{"confirm":true}'
    script = iter([("inspect_reply", {}), "需要保留零。", ("submit_fix", ARGS), "请引用正式方案。"])

    async def invoke(messages, **kw):
        item = next(script)
        assert "inspect_reply" in messages[0]["content"]
        if isinstance(item, str):
            return ToolModelResponse(item, [], None, "stop", None)
        name, args = item
        call = dict(id=name, type="function", function=dict(name="mcp__qq__"+name, arguments=json.dumps(args)))
        return ToolModelResponse("", [call], None, "tool_calls", None)

    job = await conversation(live, registry, tmp_path,
                             SimpleNamespace(ainvoke_messages=invoke, model="deepseek-flash", trace_store=None))
    assert "已处理" in await reply(live)
    assert len(jobs(live)) == 1
    assert not (await registry.call("fix_status", {}, context=replace(ctx, group_id="999")))["已确认"]
    assert "等待" in str(await registry.call("fix_status", {}, context=ctx))

    def ask(prompt, schema):
        if schema == SELECT:
            return {"files": ["AGENTS.md"]}
        if schema == REVIEW:
            return {"accept": True, "feedback": ""}
        return {"edits": [dict(path="qq_group_chatter/duration.py", before='str(n or "")', after="str(n)"),
                          dict(path="tests/test_regression_zero.py", before="", after=(
                              'from qq_group_chatter.duration import label\n'
                              'def test_zero(): assert (label(0),label(1)) == ("0分钟","1分钟")\n'))]}

    checks = []
    def suite(repo, tree, **opts):
        checks.append((list(opts), "str(n)" in (tree / "qq_group_chatter/duration.py").read_text()))

    monkeypatch.setattr("qq_group_chatter.services.mac_project.test_suite", suite)
    worker = Worker(job["app"], None, Releases(live.publisher.git.remote), live.delivery.queue.exchange)
    worker.repo, worker.ask, worker.deploy = repo, ask, lambda r, j: outcome
    for _ in range(3):
        assert await worker.step()
    assert checks == [(["reproduce"], False), (["require"], True), ([], True)]
    assert not await worker.step()
    assert live.delivery.queue.notice(101)["result"] == outcome
    await live.delivery.process()
    assert not live.delivery.queue.notice(101)
    assert "修复计时" in live.provider("201").call_api.await_args.kwargs["message"]
    assert ("上线检查失败" if outcome == "reverted" else "通过测试") in str(await registry.call("fix_status", {}, context=ctx))


@pytest.mark.parametrize("kind", ["search_notice_sent", "image_sent", "sticker_sent", "reply_part_sent"])
async def test_only_real_receipt_same_scope_and_no_private_trace(live, tmp_path, kind):
    ctx = seed(tmp_path, kind)
    registry = setup(live, tmp_path)
    assert set(registry.tools) == {"inspect_reply", "submit_fix", "fix_status"}
    no_quote = replace(ctx, reply_to_message_id=None, quoted_message=None)
    assert "error" in await registry.call("submit_fix", ARGS, context=ctx)
    data = await registry.call("inspect_reply", {}, context=ctx)
    assert data["kind"] == kind and data["tools"][0]["name"] == "clock"
    assert data["quote_in_retained_model_text"] and "PRIVATE" not in str(data)
    assert data == await registry.call("inspect_reply", {}, context=no_quote)
    for other in (replace(ctx, conversation_id="qq_group:999"), replace(ctx, bot_user_id="202"),
                  replace(ctx, scheduled_task_id="x"), replace(no_quote, user_id="999"),
                  replace(ctx, quoted_message=replace(ctx.quoted_message, user_id="999"))):
        assert "error" in await registry.call("inspect_reply", {}, context=other)
        assert "error" in await registry.call("submit_fix", ARGS, context=other)
    assert not jobs(live)
    live.provider("201").call_api.assert_not_awaited()


async def test_bad_case_revision_and_denial(live, tmp_path, monkeypatch):
    monkeypatch.setattr(chat, "_route_message", AsyncMock())
    ctx = seed(tmp_path)
    registry = setup(live, tmp_path)
    await registry.call("inspect_reply", {}, context=ctx)
    await registry.call("submit_fix", ARGS, context=ctx)
    live.model.ainvoke.return_value = '{}'
    await group(live, "这还不对，先别做")
    await group(live, "那么之前的呢？")
    live.model.ainvoke.return_value = '{"confirm":true}'
    await group(live, uid=999)
    await group(live, gid=999)
    await group(live, mid=-9)
    live.provider("201").call_api.side_effect = [{"message_id":80}, {"message_id":81}]
    await registry.call("submit_fix", dict(ARGS, revise=1, project=dict(ARGS["project"], name="修复零值")),
                        context=replace(ctx, message_id="2"))
    await group(live)
    assert not jobs(live)
    await group(live, mid=81)
    assert jobs(live)[0]["spec"]["name"] == "修复零值"


def test_bad_case_cannot_rewrite_old_tests(tmp_path):
    with pytest.raises(Reject):
        check_regression(None, None, None, ["tests/test_chat.py"])


def test_transient_transport_retry_is_scoped(monkeypatch):
    import subprocess
    from qq_group_chatter.services import mac_worker
    attempts = []

    def run(args, *, cwd, env, **kwargs):
        attempts.append(env)
        if len(attempts) == 1:
            (cwd / "result.json").write_text('{"source":"partial"}')
            raise subprocess.CalledProcessError(1, args, stderr=b"workspace routing discovery failed")
        assert not (cwd / "result.json").exists()
        (cwd / "result.json").write_text('{"source":"ok"}')

    monkeypatch.setattr(mac_worker.subprocess, "run", run)
    monkeypatch.setattr(mac_worker.time, "sleep", lambda _: None)
    assert mac_worker.codex("test", mac_worker.SCHEMA) == {"source": "ok"}
    assert "HTTPS_PROXY" not in attempts[1]
    assert attempts[0]["HTTPS_PROXY"].startswith("http://127.0.0.1:")


@pytest.mark.parametrize("owner,active", [("0", False), ("101", True)])
def test_case_only_production_wiring(monkeypatch, tmp_path, owner, active):
    import shutil
    from qq_group_chatter.app import create_default_application, NoopMem0Client
    monkeypatch.chdir(repo_at(tmp_path))
    for key, value in dict(RSI_ENABLED="false", RSI_BAD_CASE_ENABLED="true", RSI_EXECUTOR="mac",
                          RSI_NODE=shutil.which("node"), RSI_ADMIN_QQ=owner, STICKERS_ENABLED="false",
                          WEB_SEARCH_ENABLED="false", MEM0_DIR=str(tmp_path / "mem")).items():
        monkeypatch.setenv(key, value)
    app = create_default_application(chat_llm=AsyncMock(), planner_llm=AsyncMock(), mem0_client=NoopMem0Client())
    names = set(app.tools.tools)
    assert ("submit_fix" in names) == active
    assert not names.intersection({"rsi_project", "rsi_propose", "rsi_run"})
    assert hasattr(app.orchestrator, "live_rsi") == active
