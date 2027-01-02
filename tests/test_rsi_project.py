import json
import shutil
from pathlib import Path

import pytest

from qq_group_chatter.agent.tools import ToolRegistry
from qq_group_chatter.models import build_group_conversation_context
from qq_group_chatter.services import mac_rollout
from qq_group_chatter.services.mac_project import SELECT, PATCH, REVIEW, Reject, apply, git, worktree
from qq_group_chatter.services.mac_worker import Worker, Releases
from test_rsi_publish import live, reply, NOTE

SPEC = {"name": "时长", "description": "增加时长格式化逻辑", "acceptance": ["60 秒返回一分钟"]}
MODULE = "qq_group_chatter/duration.py"
TEST = "tests/test_duration.py"


def repo_at(tmp):
    repo = tmp / "project"
    repo.mkdir()
    git(repo, "init", "-q")
    for name in ["AGENTS.md", "qq_group_chatter/__init__.py", "tests/fixture.txt"]:
        p = repo / name
        p.parent.mkdir(exist_ok=True)
        p.write_text("base")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=test@localhost", "commit", "-qm", "base")
    (repo / "AGENTS.md").write_text("user edits")
    return repo


async def enqueue(live, repo):
    live.delivery.revision = git(repo, "rev-parse", "HEAD")
    registry = ToolRegistry()
    for tool in live.tools():
        registry.register(tool)
    ctx = build_group_conversation_context(group_id=123, bot_user_id=201, user_id=303,
          message_id=1, timestamp=1, nickname="member")
    result = await registry.call("submit_change", {"change": SPEC, "presentation": dict(NOTE, brief="帮大家把秒数换算成分钟")}, context=ctx)
    assert "私聊送达" in result["result"]
    preview = live.provider("201").call_api.await_args_list[0].kwargs["message"]
    assert "公开推送" in preview and SPEC["acceptance"][0] in preview
    assert not await reply(live, uid=333)
    live.model.ainvoke.side_effect = map(json.dumps, [{}, {"confirm": True}, {"confirm": True}])
    assert not await reply(live, text="先不做")
    assert "入队" in await reply(live, text="就这样改")
    assert "已处理" in await reply(live)
    return live.delivery.queue


@pytest.mark.parametrize("status", ["deployed", "reverted"])
async def test_project_from_proposal_to_private_receipt(live, tmp_path, monkeypatch, status):
    repo = repo_at(tmp_path)
    monkeypatch.chdir(repo)
    queue = await enqueue(live, repo)
    base = git(repo, "rev-parse", "HEAD")
    calls = []

    def ask(prompt, schema):
        assert "user edits" not in prompt
        if schema == SELECT:
            return {"files": ["AGENTS.md"]}
        if schema == REVIEW:
            return {"accept": True, "feedback": ""}
        assert schema == PATCH
        if not calls:
            return {"edits": [dict(path=MODULE, before="", after="minutes = 0\n"),
                              dict(path=TEST, before="", after="from qq_group_chatter.duration import minutes\ndef test_duration(): assert minutes == 1\n")]}
        assert "wrong value" in prompt
        return {"edits": [dict(path=MODULE, before="minutes = 0", after="minutes = 1")]}

    def verify(_, tree, *, require=None):
        if not require:
            return
        assert require == [TEST]
        calls.append(tree)
        if "minutes = 0" in (tree / MODULE).read_text():
            raise Reject("wrong value")

    remote = live.remote
    worker = Worker(base, Releases(remote), queue.exchange)
    worker.repo, worker.ask, worker.verify = repo, ask, verify
    worker.deploy = lambda repo, job: status
    assert await worker.step()
    assert len(calls) == 2 and not calls[0].exists()
    assert (repo / "AGENTS.md").read_text() == "user edits"
    assert not (repo / MODULE).exists()
    assert await worker.step()
    assert await worker.step()
    assert not await worker.step()
    assert queue.notice(101)["result"] == status
    branch = git(remote, "for-each-ref", "--format=%(refname)", "refs/heads/codex/")
    patch = git(remote, "show", branch + ":change.patch")
    if status == "deployed":
        assert "minutes = 1" in patch and worker.baseline != base
    else:
        assert not patch and worker.baseline == base
    await live.delivery.process()
    assert not queue.notice(101)
    assert live.provider("201").call_api.await_args.kwargs["user_id"] == 101


@pytest.mark.parametrize("path", ["../escape.py", ".git/config", "qq_group_chatter/services/mac_worker.py",
                                  "qq_group_chatter/services/rsi.py", ".env", "tests/conftest.py"])
def test_path_boundary(tmp_path, path):
    with pytest.raises(Reject):
        apply(tmp_path, [dict(path=path, before="", after="x")])


def test_real_git_switch_rollback_and_replay(tmp_path, monkeypatch):
    repo = repo_at(tmp_path)
    monkeypatch.chdir(repo)
    git(repo, "restore", "AGENTS.md")
    base = git(repo, "rev-parse", "HEAD")
    with worktree(repo, base) as tree:
        (tree / MODULE).write_text("test = True")
        git(tree, "add", MODULE)
        git(tree, "-c", "user.name=Fixture", "-c", "user.email=test@localhost", "commit", "-qm", "new")
        candidate = git(tree, "rev-parse", "HEAD")
    marker = tmp_path / "marker"
    monkeypatch.setattr(mac_rollout, "git", lambda *args: git(repo, *args))
    monkeypatch.setattr(mac_rollout, "stop", lambda: None)
    online = lambda: git(repo, "rev-parse", "HEAD") == base
    monkeypatch.setattr(mac_rollout, "healthy", online)
    monkeypatch.setattr(mac_rollout, "start", online)
    assert mac_rollout.switch(base, candidate, marker) == "reverted"
    assert mac_rollout.switch(base, candidate, marker) == "reverted"
    assert online()
