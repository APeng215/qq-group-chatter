import asyncio
import json
import shutil
import subprocess

import pytest

from qq_group_chatter.services.mac_delivery import Delivery, current_revision
from qq_group_chatter.services.mac_queue import Mailbox
from qq_group_chatter.services.mac_worker import Releases, Worker
from qq_group_chatter.services.rsi_publish import RUNTIME, Sandbox
from test_rsi_publish import FEATURE, GOOD, BAD, live, submit, reply

pytestmark = pytest.mark.skipif(not shutil.which("node") or not
    (RUNTIME.parent / "node_modules/@pydantic/monty").exists() or not shutil.which("git"),
    reason="requires Monty and git")


def test_codex_sets_medium_without_inheriting_user_config(monkeypatch):
    from qq_group_chatter.services import mac_worker

    def run(args, *, cwd, **kwargs):
        assert "--ignore-user-config" in args
        assert args[args.index("-c") + 1] == 'model_reasoning_effort="medium"'
        (cwd / "result.json").write_text('{"source":"ok"}')

    monkeypatch.setattr(mac_worker.subprocess, "run", run)
    assert mac_worker.codex("test", mac_worker.SCHEMA) == {"source": "ok"}


async def setup(live):
    live.delivery = Delivery(live, live.publisher.path.parent)
    await submit(live)
    live.model.ainvoke.return_value = '{"confirm":true}'
    result = await reply(live)
    assert "入队" in result
    assert "已处理" in await reply(live)
    return live.delivery.queue


def worker(live, queue, generate=lambda *_: GOOD):
    return Worker(current_revision(), Sandbox(shutil.which("node")),
                  Releases(live.publisher.git.remote), queue.exchange, generate)


async def test_restart_repair_and_private_result(live):
    queue = await setup(live)
    queue = Mailbox(queue.path.parent)
    calls = []

    def develop(spec, prior, repair):
        assert spec == FEATURE
        calls.append(repair)
        return BAD if len(calls) == 1 else GOOD

    assert await worker(live, queue, develop).step()
    assert len(calls) == 2 and "mismatch" in calls[-1]["failure"]
    assert await worker(live, queue).step()
    assert not await worker(live, queue).step()
    assert queue.ready()
    live.delivery = Delivery(live, queue.path.parent)
    await live.delivery.process()
    assert (await live.run("span", {"numbers": [5, 30]}))["result"] == "25"
    api = live.provider("201").call_api
    assert api.await_args.kwargs["user_id"] == 101
    assert "已加载" in api.await_args.kwargs["message"]
    count = api.await_count
    await live.delivery.process()
    assert api.await_count == count


async def test_lease_reclaim_and_stale_fencing(live):
    queue = await setup(live)
    claim = {"op": "claim"}
    first = queue.exchange(claim, 100)
    assert not queue.exchange(claim, 101)
    second = queue.exchange(claim, 1001)
    assert first["id"] == second["id"] and first["lease"] != second["lease"]
    with pytest.raises(ValueError):
        queue.exchange(dict(op="failed", id=first["id"], lease=first["lease"]), 1002)


async def test_ssh_ack_lost_after_push(live):
    queue = await setup(live)
    mac = worker(live, queue)
    await mac.step()
    def interrupted(request):
        if request["op"] == "sent":
            raise ConnectionError()
        return queue.exchange(request)
    mac.rpc = interrupted
    with pytest.raises(ConnectionError):
        await mac.step()
    assert await worker(live, queue).step()
    assert subprocess.check_output(["git", "--git-dir", live.publisher.git.remote,
        "rev-list", "--count", "--all"]).strip() == b"1"
    await live.delivery.process()
    assert live.publisher.revision


async def test_health_failure_reverts_push_and_notifies(live):
    queue = await setup(live)
    mac = worker(live, queue)
    await mac.step()
    await mac.step()
    async def unhealthy(_):
        return False
    live.health = unhealthy
    await live.delivery.process()
    assert not live.publisher.catalog
    assert await mac.step()
    await live.delivery.process()
    assert not live.publisher.catalog
    assert "回退" in live.provider("201").call_api.await_args.kwargs["message"]
    assert json.loads(subprocess.check_output(["git", "--git-dir", live.publisher.git.remote,
        "show", "codex/rsi-tools:tools.json"])) == {}


async def test_baseline_switch_requires_new_approval(live):
    queue = await setup(live)
    mac = worker(live, queue)
    mac.baseline = "other"
    await mac.step()
    assert queue.notice(101)["result"] == "changed"
    assert not await mac.step()


async def test_publish_permission_failure_retains_prepared_code(live):
    queue = await setup(live)
    mac = worker(live, queue)
    await mac.step()
    def reject(*_):
        raise PermissionError()
    mac.git.publish = reject
    with pytest.raises(PermissionError):
        await mac.step()
    assert await worker(live, queue, reject).step()
    await live.delivery.process()
    assert live.publisher.revision
