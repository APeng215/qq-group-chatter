"""Persist confirmed changes and privately report actual outcomes."""
import asyncio
import json
import subprocess

from ..observability import log_event
from .mac_queue import Mailbox, RESULTS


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
        if self.revision != plan.baseline or current_revision() != self.revision:
            return "基线已变化，请重新确认。"
        if not self.queue.enqueue(plan, self.live.admin_id):
            return "该版本已处理。"
        log_event("rsi_enqueued", job_id=plan.digest(), kind="project", index=plan.version)
        return f"RSI v{plan.version} 已入队，Mac 联网后自动执行，完成后会私聊通知。"

    async def process(self):
        row = self.queue.notice(self.live.admin_id)
        if row:
            job = json.loads(row["body"])
            label = f"RSI · {job['spec']['name']} · {row['id'][:10]}"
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
