"""Durable, single-flight RSI mailbox. Only stdlib is needed by the SSH endpoint."""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

RESULTS = {
    "deployed": "新版本通过测试并上线，控制台和 OneBot 检查通过。",
    "reverted": "新版本上线检查失败，已恢复原服务，发布分支已撤回。",
    "rejected": "项目改动未通过测试或独立审查，未上线。",
    "ok": "已完成开发和验收，推送成功，神奈已加载新版本。",
    "failed": "独立验收未通过，未发布。",
    "changed": "基线已变化，请重新提交方案并确认。",
    "rolled_back": "上线检查失败，已恢复原版本并回退远端。",
    "conflict": "远端存在其他改动，已停止发布，请核对。",
}


class Mailbox:
    def __init__(self, directory):
        self.path = Path(directory) / "jobs.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, owner INTEGER, bot INTEGER, version INTEGER,
                body TEXT, state TEXT, lease TEXT, expires REAL, result TEXT, notified INTEGER DEFAULT 0)""")

    @contextmanager
    def tx(self):
        db = sqlite3.connect(self.path, timeout=8)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def enqueue(self, plan, admin, catalog, app_revision):
        body = dict(id=plan.digest(), spec=plan.feature.spec(), baseline=plan.baseline,
                    app=app_revision, previous=catalog)
        if plan.target == "project":
            body.update(kind="project", previous={})
            if plan.feature.case:
                import hashlib
                body["group_hash"] = hashlib.sha256(str(plan.group).encode()).hexdigest()[:12]
        with self.tx() as db:
            return db.execute("INSERT OR IGNORE INTO jobs VALUES (?,?,?,?,?,'queued',NULL,0,NULL,0)",
                (body["id"], admin, plan.bot, plan.version, json.dumps(body))).rowcount == 1

    def exchange(self, request, now=None):
        now = time.time() if now is None else now
        op = request["op"]
        with self.tx() as db:
            row = db.execute("SELECT * FROM jobs WHERE result IS NULL ORDER BY rowid LIMIT 1").fetchone()
            if not row:
                return {}
            key = row["id"]
            body = json.loads(row["body"])
            state = row["state"]
            if op == "claim":
                if state not in ("queued", "prepared", "undo") or row["expires"] > now:
                    return {}
                lease = secrets.token_hex(16)
                db.execute("UPDATE jobs SET lease=?,expires=? WHERE id=?", (lease, now + (3600 if body.get("kind") == "project" else 900), key))
                return dict(body, lease=lease, state=state)
            if (key != request.get("id") or not row["lease"] or row["lease"] != request.get("lease")
                    or row["expires"] <= now):
                raise ValueError("stale lease")
            if op == "release":
                db.execute("UPDATE jobs SET lease=NULL,expires=0 WHERE id=?", (key,))
                return {"ok": True}
            if body.get("kind") == "project":
                if op == "stage" and state == "queued" and re.fullmatch("[a-f0-9]{40}", request["revision"]):
                    body.update(candidate=request["revision"])
                    state = "prepared"
                elif op == "published" and state == "prepared" and not body.get("published"):
                    if not re.fullmatch("[a-f0-9]{40}", request["revision"]):
                        raise ValueError("invalid publication")
                    body["published"] = request["revision"]
                elif op == "renew":
                    db.execute("UPDATE jobs SET expires=? WHERE id=?", (now + 3600, key))
                    return {"ok": True}
                elif op in ("changed", "rejected", "conflict") or (
                        state == "prepared" and op in ("deployed", "reverted")):
                    db.execute("UPDATE jobs SET result=? WHERE id=?", (op, key))
                    return {"ok": True}
                else:
                    raise ValueError("bad project transition")
            elif op == "prepare" and state == "queued":
                source = request["source"]
                if not isinstance(source, str) or len(source) > 64000:
                    raise ValueError("bad source")
                body.update(source=source)
                state = "prepared"
            elif op == "sent" and state in ("prepared", "undo"):
                revision = request["revision"]
                if not re.fullmatch("[a-f0-9]{40}", revision):
                    raise ValueError("bad revision")
                if state == "prepared":
                    body["revision"], state = revision, "verify"
                else:
                    body["reverted"], state = revision, "restored"
            elif op == "conflict" or (op in ("failed", "changed") and state != "undo"):
                db.execute("UPDATE jobs SET result=? WHERE id=?", (op, key))
                return {"ok": True}
            else:
                raise ValueError("invalid transition")
            db.execute("UPDATE jobs SET state=?,body=?,lease=NULL,expires=0 WHERE id=?",
                       (state, json.dumps(body), key))
            return {"ok": True}

    def ready(self):
        with self.tx() as db:
            return db.execute("""SELECT * FROM jobs WHERE result IS NULL
                AND state IN ('verify','restored') ORDER BY rowid LIMIT 1""").fetchone()

    def finish(self, key, outcome):
        with self.tx() as db:
            if outcome == "undo":
                db.execute("UPDATE jobs SET state='undo' WHERE id=?", (key,))
            else:
                db.execute("UPDATE jobs SET result=? WHERE id=?", (outcome, key))

    def notice(self, admin):
        with self.tx() as db:
            return db.execute("""SELECT * FROM jobs WHERE result IS NOT NULL AND notified=0
                AND owner=? ORDER BY rowid LIMIT 1""", (admin,)).fetchone()

    def delivered(self, key):
        with self.tx() as db:
            db.execute("UPDATE jobs SET notified=1 WHERE id=?", (key,))


def observe_rpc(request, response, path=Path("logs/observability.sqlite3")):
    # The SSH endpoint runs as a standalone stdlib-only process, outside the bot.
    # Its success and stdout must be independent of the presence of telemetry.
    try:
        from datetime import datetime, timezone, timedelta
        from contextlib import closing
        if not path.is_file():
            return
        now = time.time()
        op = request["op"]
        if op not in {"claim", "release", "stage", "published", "rejected", "renew", "prepare",
                      "sent", "deployed", "reverted", "failed", "conflict", "changed"}:
            return
        key = response.get("id") if op == "claim" else request.get("id")
        event = "worker_poll" if op == "claim" else "rsi_step"
        fields = dict(ts=datetime.fromtimestamp(now, timezone(timedelta(hours=8))).isoformat(),
                      event=event, action=op)
        if key is not None:
            if not re.fullmatch("[a-f0-9]{64}", key):
                return
            fields["job_id"] = key
        if re.fullmatch("[a-f0-9]{40}", request.get("revision", "")):
            fields["candidate"] = request["revision"]
        bad = int(op in {"failed", "rejected", "conflict", "reverted", "changed", "release"})
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=rw", uri=True, timeout=.1)) as db:
            db.execute("INSERT INTO events(t,event,job_id,bad,data) VALUES(?,?,?,?,?)",
                       (now, event, key, bad, json.dumps(fields)))
            db.commit()
    except Exception:
        pass


if __name__ == "__main__":
    import sys
    request = json.loads(sys.stdin.buffer.read())
    directory = Path(".mem0/rsi")
    if request["op"] == "claim" and not (directory / "jobs.sqlite3").exists():
        print("{}")
    else:
        response = Mailbox(directory).exchange(request)
        observe_rpc(request, response)
        print(json.dumps(response))
