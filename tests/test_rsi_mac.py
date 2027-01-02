import subprocess

import pytest

from qq_group_chatter.services.mac_worker import Releases, Worker
from qq_group_chatter.services.mac_project import REVIEW, git
from test_rsi_project import enqueue, repo_at
from test_rsi_publish import live


def test_codex_sets_medium_without_inheriting_user_config(monkeypatch):
    from qq_group_chatter.services import mac_worker

    def run(args, *, cwd, **kwargs):
        assert "--ignore-user-config" in args
        assert args[args.index("-c") + 1] == 'model_reasoning_effort="medium"'
        (cwd / "result.json").write_text('{"source":"ok"}')

    monkeypatch.setattr(mac_worker.subprocess, "run", run)
    assert mac_worker.codex("test", REVIEW) == {"source": "ok"}


async def setup(live, tmp_path, monkeypatch):
    repo = repo_at(tmp_path)
    monkeypatch.chdir(repo)
    return await enqueue(live, repo)


async def test_lease_reclaim_and_stale_fencing(live, tmp_path, monkeypatch):
    queue = await setup(live, tmp_path, monkeypatch)
    claim = {"op": "claim"}
    first = queue.exchange(claim, 100)
    assert not queue.exchange(claim, 101)
    second = queue.exchange(claim, 3701)
    assert first["id"] == second["id"] and first["lease"] != second["lease"]
    with pytest.raises(ValueError):
        queue.exchange(dict(op="failed", id=first["id"], lease=first["lease"]), 3702)



async def test_baseline_switch_requires_new_approval(live, tmp_path, monkeypatch):
    queue = await setup(live, tmp_path, monkeypatch)
    worker = Worker("0"*40, Releases(live.remote), queue.exchange)
    assert await worker.step()
    assert queue.notice(101)["result"] == "changed"
    assert not await worker.step()


@pytest.mark.parametrize("lost", [False, True])
async def test_publish_retry_reuses_verified_patch(live, tmp_path, monkeypatch, lost):
    queue = await setup(live, tmp_path, monkeypatch)
    repo = tmp_path / "project"
    base = git(repo, "rev-parse", "HEAD")
    job = queue.exchange({"op": "claim"})
    key = job["id"]
    ref = "refs/heads/codex/rsi-" + key
    git(repo, "restore", "AGENTS.md")
    (repo / "AGENTS.md").write_text("synthetic change")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qam", "candidate")
    revision = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", ref, revision)
    queue.exchange(dict(op="stage", id=key, lease=job["lease"], revision=revision))

    def rpc(request):
        if lost and request["op"] == "published":
            raise ConnectionError()
        return queue.exchange(request)

    mac = Worker(base, Releases(live.remote), rpc)
    mac.repo = repo
    if not lost:
        def deny(*args):
            raise PermissionError()
        mac.git.push = deny
    with pytest.raises((ConnectionError, PermissionError)):
        await mac.step()
    restarted = Worker(base, Releases(live.remote), queue.exchange)
    restarted.repo = repo
    assert await restarted.step()
    assert git(live.remote, "rev-list", "--count", "--all") == "1"
    assert queue.exchange({"op": "claim"})["published"]
