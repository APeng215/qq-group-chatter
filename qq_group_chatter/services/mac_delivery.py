"""Receive only a reviewed tool's implementation, never a host command."""
import asyncio
import json
import subprocess

from ..observability import log_event
from .mac_queue import Mailbox, RESULTS
from .rsi_draft import Feature, checked_source


def current_revision():
    return subprocess.check_output(["git", "rev-parse", "HEAD"], timeout=5,
                                   stderr=subprocess.DEVNULL).decode().strip()


class Delivery:
    def __init__(self, live, directory):
        self.live = live
        self.queue = Mailbox(directory)
        self.revision = current_revision()
        self.task = None

    def enqueue(self, plan):
        pub = self.live.publisher
        baseline = self.revision if plan.target == "project" else pub.revision
        if baseline != plan.baseline or pub.blocked or current_revision() != self.revision:
            return "基线已变化，请重新确认。"
        if not self.queue.enqueue(plan, self.live.admin_id, pub.catalog, self.revision):
            return "该版本已处理。"
        log_event("rsi_enqueued", job_id=plan.digest(), kind=plan.target, index=plan.version)
        return f"RSI v{plan.version} 已入队，Mac 联网后自动执行，完成后会私聊通知。"

    async def process(self):
        pub = self.live.publisher
        row = self.queue.ready()
        if row:
            job = json.loads(row["body"])
            key = row["id"]
            prev = job["previous"]
            if pub.revision not in (job["baseline"], job["revision"]):
                outcome = "conflict"
            elif row["state"] == "restored":
                pub._save(job["reverted"], prev)
                outcome = "rolled_back"
            else:
                try:
                    if (row["owner"] != self.live.admin_id or job["app"] != self.revision
                            or current_revision() != self.revision or pub.blocked):
                        raise ValueError("stale")
                    spec = Feature.parse(job["spec"])
                    item = dict(feature=spec.spec(), source=checked_source({"source": job["source"]}))
                    candidate = {**prev, spec.name: item}
                    for tool in candidate.values():
                        await pub.sandbox.check(tool)
                    if not await asyncio.wait_for(self.live.health(row["bot"]), 10):
                        raise ValueError("offline")
                    pub._save(job["revision"], candidate)
                    result = await self.live.run(spec.name, spec.spec()["cases"][0]["input"])
                    if result.get("result") != spec.cases[0][1]:
                        raise ValueError("probe")
                    outcome = "ok"
                except Exception:
                    if pub.revision == job["revision"]:
                        pub._save(job["baseline"], prev)
                    outcome = "undo"
            self.queue.finish(key, outcome)
            log_event("rsi_verified", job_id=key, result=outcome)
        row = self.queue.notice(self.live.admin_id)
        if row:
            job = json.loads(row["body"])
            label = "RSI"
            if job.get("spec", {}).get("case"):
                label = f"修复 · {job['spec']['name']} · {row['id'][:10]}"
            receipt = await self.live.inbox.deliver(row["bot"], row["owner"],
                f"{label} v{row['version']} · {RESULTS[row['result']]}")
            if type(receipt) is int:
                self.queue.delivered(row["id"])
                log_event("rsi_notified", job_id=row["id"], result=row["result"])

    async def loop(self):
        from qq_group_chatter.observability import record_error
        while True:
            await asyncio.sleep(5)
            try:
                await self.process()
            except Exception as exc:
                record_error("rsi_delivery", exc)

    def start(self):
        if not self.task:
            self.task = asyncio.create_task(self.loop())

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
