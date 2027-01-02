"""Single scheduler per application. Each occurrence survives a process exit."""
from __future__ import annotations

import json
import sqlite3
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path

# Captured when constructing the turn bridge, before entering the MCP server.
current_run = ContextVar("current_run", default=None)


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


class ScheduleStore:
    def __init__(self, legacy: Path):
        self.legacy = legacy
        self.path = legacy.with_suffix(legacy.suffix + ".sqlite3")
        self._db = None

    @property
    def db(self):
        if self._db is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.path)
            db.row_factory = sqlite3.Row
            try:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS jobs(
                        id TEXT PRIMARY KEY, job TEXT NOT NULL, wake TEXT, phase TEXT,
                        due TEXT, following TEXT, attempts INTEGER DEFAULT 0);
                    CREATE INDEX IF NOT EXISTS ready ON jobs(wake);
                    CREATE TABLE IF NOT EXISTS history(
                        seq INTEGER PRIMARY KEY, scope TEXT, task TEXT, entry TEXT);
                    CREATE INDEX IF NOT EXISTS by_chat ON history(scope,seq);
                    CREATE INDEX IF NOT EXISTS by_task ON history(scope,task,seq);
                """)
                if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                    jobs = json.loads(self.legacy.read_text("utf8")) if self.legacy.exists() else {}
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        for key, job in jobs.items():
                            datetime.fromisoformat(job["at"])
                            db.execute("INSERT INTO jobs(id,job,wake) VALUES (?,?,?)",
                                       (key, encode(job), job["at"]))
                        db.execute("PRAGMA user_version=1")
                self._db = db
            except BaseException:
                db.close()
                raise
        return self._db

    def close(self):
        if self._db is not None:
            self._db.close()
            self._db = None

    def read(self):
        return {r["id"]: json.loads(r["job"]) for r in
                self.db.execute("SELECT id,job FROM jobs WHERE wake IS NOT NULL")}

    def save(self, key, job):
        with self.db as db:
            if job is None:
                db.execute("DELETE FROM jobs WHERE id=? AND wake IS NOT NULL", (key,))
            else:
                db.execute("INSERT OR REPLACE INTO jobs(id,job,wake) VALUES (?,?,?)",
                           (key, encode(job), job["at"]))

    def ready(self, now):
        return list(self.db.execute("SELECT id,job FROM jobs WHERE wake<=? ORDER BY wake", (now.isoformat(),)))

    def next_wake(self, now):
        row = self.db.execute("SELECT min(wake) FROM jobs WHERE wake>?", (now.isoformat(),)).fetchone()
        return datetime.fromisoformat(row[0]) if row[0] else None

    def claim(self, key, job, now, due, following):
        with self.db as db:
            return db.execute("""UPDATE jobs SET wake=NULL, phase='generating', due=?, following=?,
                attempts=attempts+1 WHERE id=? AND job=? AND wake<=?""",
                (due.isoformat(), following, key, encode(job), now.isoformat())).rowcount == 1

    def phase(self, key, value):
        with self.db as db:
            if db.execute("UPDATE jobs SET phase=? WHERE id=? AND wake IS NULL",
                          (value, key)).rowcount != 1:
                raise RuntimeError("missing active occurrence")

    def active(self):
        return list(self.db.execute("SELECT * FROM jobs WHERE wake IS NULL"))

    def history(self, scope, key=None, before=None, size=20):
        sql = "SELECT seq,entry FROM history WHERE scope=?"
        args = [encode(scope)]
        if key:
            sql += " AND task=?"
            args.append(key)
        if before:
            sql += " AND seq<?"
            args.append(before)
        rows = list(self.db.execute(sql + " ORDER BY seq DESC LIMIT ?", (*args, size+1)))
        return [json.loads(r["entry"]) for r in rows[:size]], rows[size-1]["seq"] if len(rows)>size else None

    def finish(self, key, scope, entry, now, grace):
        with self.db as db:
            row = db.execute("SELECT * FROM jobs WHERE id=? AND wake IS NULL", (key,)).fetchone()
            if row is None:
                raise RuntimeError("occurrence already settled")
            status = entry["status"]
            due = datetime.fromisoformat(row["due"])
            # Retry only before any external operation. Never cross the next occurrence.
            retry = now + timedelta(seconds=min(300, 5 * 2 ** min(6, row["attempts"] - 1)))
            following = row["following"]
            if row["phase"] == "cancelled":
                status = "cancelled"
                following = None
            if (status in ("generation_failed", "interrupted") and row["phase"] == "generating"
                    and retry <= due + grace and (not following or retry < datetime.fromisoformat(following))):
                entry["retry_at"] = retry.isoformat()
                db.execute("UPDATE jobs SET wake=?,phase='retry' WHERE id=?", (entry["retry_at"], key))
            elif following:
                job = json.loads(row["job"])
                job["at"] = following
                db.execute("""UPDATE jobs SET job=?,wake=?,attempts=0,phase=NULL,due=NULL,
                           following=NULL WHERE id=?""", (encode(job), following, key))
            else:
                db.execute("DELETE FROM jobs WHERE id=?", (key,))
            entry.update(status=status, attempt=row["attempts"])
            db.execute("INSERT INTO history(scope,task,entry) VALUES (?,?,?)", (encode(scope), key, encode(entry)))
            return status
