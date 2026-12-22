import json
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message

from qq_group_chatter.agent.chat_agent import ChatAgent
from qq_group_chatter.agent.deepseek_llm import ToolModelResponse
from qq_group_chatter.agent.harness import Harness
from qq_group_chatter.agent.tools import ToolRegistry
from qq_group_chatter.models import LongTermMemoryBundle
from qq_group_chatter.orchestrator import ChatOrchestrator
from qq_group_chatter.plugins import chat
from qq_group_chatter.services.rsi_source import ProjectSource
from qq_group_chatter.services.short_term_memory import ShortTermMemoryService

FILE = "qq_group_chatter/example.py"


@pytest.fixture
def project(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c",
            "user.email=fixture@localhost", *args], cwd=repo).decode().strip()
    git("init", "-q")
    allowed = {FILE: []}
    def save(content, public=True):
        (repo / FILE).write_text(content)
        git("add", ".")
        git("commit", "-qm", "private-commit-note")
        if public:
            allowed[FILE].append(git("rev-parse", "HEAD:" + FILE))
        return git("rev-parse", "HEAD")
    (repo / FILE).parent.mkdir()
    for path in [".env", "logs/chat.py", ".mem0/chat.json", "qq_group_chatter/extra.py"]:
        (repo / path).parent.mkdir(exist_ok=True)
        (repo / path).write_text("private-runtime-data")
    old = save("def sample(): return 1\npassword = 'fixture-hidden'\n")
    blocked = save("private-deleted-content", False)
    link = "qq_group_chatter/link.py"
    (repo / link).symlink_to("../.env")
    head = save("def sample(): return 2\n# second line\n# third line\n")
    allowed[link] = [git("rev-parse", "HEAD:" + link)]
    source = ProjectSource(repo, allowed)
    registry = ToolRegistry()
    registry.register(source.tool())
    later = save("unrelated-future-version", False)
    (repo / FILE).write_text("uncommitted-private-data")
    return registry, git, old, blocked, head, later


async def test_pin_paging_diff_and_search(project):
    reg, git, old, blocked, head, later = project
    async def call(action, **args):
        return await reg.call("project_source", dict(action=action, **args))
    before = git("status", "--porcelain")
    assert (await call("list"))["items"] == ["qq_group_chatter/"]
    assert (await call("list", path="qq_group_chatter/"))["items"] == [FILE]
    read = await call("read", path=FILE, limit=1)
    assert read["running"] == head and read["next_offset"] == 1
    assert "return 2" in read["items"][0]["text"]
    assert (await call("read", path=FILE, offset=1))["items"][0]["line"] == 2
    history = await call("history")
    assert [r["commit"] for r in history["items"]] == [head, old]
    assert [r["commit"] for r in (await call("history", revision=old))["items"]] == [old]
    assert "private-commit-note" not in str(history) and "fixture@" not in str(history)
    assert "return 1" in str(await call("read", path=FILE, revision=old[:8]))
    difference = await call("diff", path=FILE, base=old)
    assert "-def sample()" in str(difference) and "+def sample()" in str(difference)
    assert "fixture-hidden" not in str(difference)
    for rev in [old, head]:
        for word in ["fixture-hidden", "private", "unrelated", ".*"]:
            assert not (await call("search", query=word, revision=rev))["items"]
    for rev in [blocked, later, "HEAD~1", "--help", ":.env", "main", "HEAD;echo"]:
        assert "error" in await call("read", path=FILE, revision=rev)
        assert "error" in await call("diff", path=FILE, base=rev)
    for path in [".env", "logs/chat.py", ".mem0/chat.json", "../bot.py", "/etc/passwd",
                 "C:/config", "a\\b", "qq_group_chatter/link.py", "qq_group_chatter/extra.py",
                 FILE + ":stream", "a/../b", "a\0b", "a|cmd"]:
        for action in ("read", "diff", "list", "search", "history"):
            output = await call(action, path=path, query="private", base=old)
            assert not output.get("items")
    assert "error" in await call("list", command="ignored")
    assert git("status", "--porcelain") == before


async def test_group_entry_followup_silent_read_only(project, tmp_path, monkeypatch):
    reg, *_ = project
    monkeypatch.setattr(chat, "CHAT_KEYWORD_TRIGGER_ENABLED", True)
    requests = []
    async def invoke(messages, **kwargs):
        requests.append(messages)
        calls = []
        if len(requests) in (1, 3):
            args = dict(action="search", query="sample") if len(requests)==1 else dict(action="read", path=FILE)
            calls.append(dict(id=f"call_{len(requests)}", type="function", function=dict(
                name="mcp__qq__project_source", arguments=json.dumps(args))))
        return ToolModelResponse("" if calls else "目前返回二。", calls, "reason",
                                 "tool_calls" if calls else "stop", None)
    history = ShortTermMemoryService()
    model = SimpleNamespace(ainvoke_messages=invoke, model="deepseek-flash", trace_store=None)
    agent = ChatAgent(model, tools=reg, harness=Harness(history, tmp_path/"session"))
    memory = SimpleNamespace(search=AsyncMock(return_value=LongTermMemoryBundle([], [])),
                             enqueue_ingestion=AsyncMock())
    orch = ChatOrchestrator(short_term_memory=history, long_term_memory=memory, chat_agent=agent)
    bot = SimpleNamespace(send=AsyncMock(return_value={"message_id": 888}), self_id="201")
    for i,text in enumerate(["这功能怎么做的", "神奈，现有实现是什么？", "神奈，那刚才那个函数呢？先别改"]):
        msg = Message(text)
        event = GroupMessageEvent(time=1700000000+i,self_id=201,user_id=123,message_id=i+1,
            post_type="message",message_type="group",sub_type="normal",group_id=305,
            original_message=msg,message=msg,raw_message=text,font=0,sender={"nickname":"tester"})
        await chat._handle_message_event(bot,event,orch)
        assert bot.send.await_count == i
    assert len(requests) == 4
    assert "return 2" not in str(requests[0])
    assert "return 2" in str(requests[1][-1]) and "return 2" in str(requests[3][-1])
    assert "目前返回二" in str(requests[2])
    assert all(str(c.args[1]) == "目前返回二。" for c in bot.send.await_args_list)
