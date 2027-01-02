"""Bounded, best-effort operational ledger. Never store raw traces or user input here."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
import math
from pathlib import Path
from queue import Empty, Full, Queue
import re
import sqlite3
from threading import Event, Thread, BoundedSemaphore
import time

from .time_utils import LOCAL_TIMEZONE

IDENTIFIERS = set("round_id run_id trace_id sent_id_hash bot_id_hash conversation_id_hash message_id_hash source_message_hash sender_hash user_id_hash task_id job_id revision candidate".split())
LABELS = set("event result route conversation_type component stage error_type tool action scope kind mode source decision engine thinking model finish status origin code".split())
NUMBERS = set("""duration_ms delay_seconds mentions keyword quoted paragraphs part images short_term archive
user_memories conversation_memories global_memories memory_warning queue_size operations index attempt
tool_count ordinary resumed appended calls executions compressed changed count prompt_tokens completion_tokens
cached reasoning position age_seconds cpu memory disk uptime connections lag_ms dropped waiting qq neronet
worker_age errors model_errors network_rx_kbps network_tx_kbps""".split())
TIMES = {"ts", "due", "at", "next_at", "previous_at", "sent_at"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY, t REAL NOT NULL, event TEXT NOT NULL, round_id TEXT,
 trace_id TEXT, task_id TEXT, job_id TEXT, bad INTEGER NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS by_time ON events(t);
CREATE INDEX IF NOT EXISTS by_event ON events(event,t);
CREATE INDEX IF NOT EXISTS by_round ON events(round_id,t);
CREATE INDEX IF NOT EXISTS by_receipt ON events(json_extract(data,'$.sent_id_hash'))
 WHERE json_extract(data,'$.sent_id_hash') IS NOT NULL;
CREATE INDEX IF NOT EXISTS by_trace ON events(trace_id,t) WHERE trace_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS by_task ON events(task_id,t) WHERE task_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS by_job ON events(job_id,t) WHERE job_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS task_timeline ON events(t) WHERE task_id IS NOT NULL OR job_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS incidents ON events(t) WHERE bad=1 OR event IN
 ('recovered','onebot_connected','onebot_disconnected','application_started','application_stopped','windows_event');
CREATE TABLE IF NOT EXISTS rounds(
 round_id TEXT PRIMARY KEY,t REAL,route TEXT,kind TEXT,revision TEXT,sent INTEGER DEFAULT 0,
 finished INTEGER DEFAULT 0,bad INTEGER DEFAULT 0,ms REAL);
CREATE INDEX IF NOT EXISTS round_time ON rounds(t);
CREATE TABLE IF NOT EXISTS totals(
 minute INTEGER,event TEXT,stage TEXT,result TEXT,n INTEGER,failures INTEGER,
 PRIMARY KEY(minute,event,stage,result)) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS record_round AFTER INSERT ON events WHEN NEW.event='message_route'
 AND NEW.round_id IS NOT NULL BEGIN
 INSERT OR IGNORE INTO rounds(round_id,t,route,kind,revision) VALUES
 (NEW.round_id,NEW.t,NEW.data->>'$.route',NEW.data->>'$.conversation_type',NEW.data->>'$.revision');
END;
CREATE TRIGGER IF NOT EXISTS track_outcome AFTER INSERT ON events WHEN NEW.round_id IS NOT NULL
 AND (NEW.bad OR NEW.event IN ('reply_sent','message_finished')) BEGIN
 UPDATE rounds SET sent=max(sent,NEW.event='reply_sent'),finished=max(finished,NEW.event='message_finished'),
 bad=max(bad,NEW.bad),ms=CASE WHEN NEW.event='message_finished' THEN NEW.data->>'$.duration_ms' ELSE ms END
 WHERE round_id=NEW.round_id;
END;
CREATE TRIGGER IF NOT EXISTS rollup AFTER INSERT ON events BEGIN
 INSERT INTO totals VALUES(CAST(NEW.t/60 AS INTEGER),NEW.event,
 coalesce(NEW.data->>'$.stage',NEW.data->>'$.action',NEW.data->>'$.origin',''),
 coalesce(NEW.data->>'$.error_type',NEW.data->>'$.result',NEW.data->>'$.code',''),1,NEW.bad)
 ON CONFLICT(minute,event,stage,result) DO UPDATE SET n=n+1,failures=failures+NEW.bad;
END;
"""


def project(row):
    clean = {}
    for k, v in row.items():
        if k in NUMBERS and isinstance(v, (int, float)) and math.isfinite(v):
            clean[k] = v
        elif isinstance(v, str):
            if k in IDENTIFIERS and re.fullmatch("[a-f0-9]{12,64}", v):
                clean[k] = v
            elif k in LABELS and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,79}", v) and not re.search(r"\d{7}|^sk-", v):
                clean[k] = v
            elif k in TIMES:
                try:
                    clean[k] = datetime.fromisoformat(v).isoformat()
                except ValueError:
                    pass
    return clean


def encode(data):
    e = project(data)
    t = datetime.fromisoformat(e["ts"]).timestamp()
    bad = (e["event"] in {"error", "harness_failed", "search_notice_failed", "alert", "model_failed"}
           or e.get("result") in {"error", "failed", "unknown", "send_unconfirmed", "generation_failed", "interrupted", "tool_error",
                                   "operation_unconfirmed", "sent_with_tool_error", "skipped_expired", "reverted", "rolled_back", "rejected"}
           or bool(e.get("error_type")))
    return (t, e["event"], e.get("round_id"), e.get("trace_id"), e.get("task_id"),
            e.get("job_id"), int(bad), json.dumps(e, separators=(",", ":")))


class Ledger:
    def __init__(self, path, *, days=31, capacity=8192):
        self.path = Path(path)
        self.days = max(1, days)
        self.q = Queue(capacity)
        self.stop = Event()
        self.dropped = 0
        self.thread = Thread(target=self._write, daemon=True, name="observer")

    def submit(self, row):
        try:
            self.q.put_nowait(row)
        except Full:
            self.dropped += 1

    def _write(self):
        while not self.stop.is_set() or not self.q.empty():
            pending = []
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with closing(sqlite3.connect(self.path, timeout=1)) as db:
                    db.execute("PRAGMA journal_mode=WAL")
                    db.execute("PRAGMA synchronous=NORMAL")
                    db.executescript(SCHEMA)
                    cleanup = 0
                    while not self.stop.is_set() or not self.q.empty():
                        try:
                            row = self.q.get(timeout=.25)
                        except Empty:
                            continue
                        self.stop.wait(.05)  # Coalesce bursts; never wait on the request thread.
                        for index in range(256):
                            try:
                                pending.append(encode(row))
                            except (TypeError, KeyError, ValueError, OverflowError, OSError):
                                self.dropped += 1
                            if index == 255:
                                break
                            try:
                                row = self.q.get_nowait()
                            except Empty:
                                break
                        with db:
                            db.executemany("INSERT INTO events VALUES(NULL,?,?,?,?,?,?,?,?)", pending)
                            if time.time() > cleanup:
                                cutoff = int((time.time()-86400*self.days)//60)
                                more = False
                                for table in ("events", "rounds"):
                                    removed = db.execute(
                                        f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE t<? LIMIT 1000)",
                                        (cutoff*60,)).rowcount
                                    more |= removed == 1000
                                db.execute("DELETE FROM totals WHERE minute<?", (cutoff,))
                                cleanup = time.time() + (1 if more else 3600)
                        pending.clear()
            except (OSError, sqlite3.Error):
                self.dropped += len(pending)
                if self.stop.wait(5):
                    break

    def close(self):
        self.stop.set()
        self.thread.join(timeout=3)


class P95:
    """Exact for small windows. Larger windows use bounded 1% log bins."""
    def __init__(self):
        self.count = 0
        self.values = []
        self.bins = {}

    def _add(self, v):
        edge = 0 if v <= 0 else 1.01 ** math.ceil(math.log(max(v, .001), 1.01))
        self.bins[edge] = self.bins.get(edge, 0) + 1

    def step(self, value):
        if value is None:
            return
        self.count += 1
        if self.count <= 4096:
            self.values.append(value)
        else:
            if self.values:
                for item in self.values:
                    self._add(item)
                self.values.clear()
            self._add(value)

    def finalize(self):
        rank = math.ceil(self.count*.95)
        if self.values:
            return sorted(self.values)[rank-1]
        for edge, count in sorted(self.bins.items()):
            rank -= count
            if rank <= 0:
                return edge


_slots = BoundedSemaphore(2)


def api_read(path, **params):
    if not _slots.acquire(blocking=False):
        return None
    try:
        return report(path, **params)
    finally:
        _slots.release()


def timestamp(t):
    return datetime.fromtimestamp(t, LOCAL_TIMEZONE).isoformat(timespec="seconds")


def report(path, *, hours=24, until=None, key="", failures=False, offset=0):
    """Read-only snapshot. The same query powers the console and the maintenance CLI."""
    end = time.time() if until is None else float(until)
    start = end - float(hours)*3600
    if (not 0 < float(hours) <= 24*31 or not math.isfinite(end) or offset < 0
            or (key and not re.fullmatch("[a-f0-9]{12,64}", key))):
        raise ValueError("invalid range or id")
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.create_aggregate("p95", 1, P95)
        deadline = time.monotonic()+8
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 20000)
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        window = (start, end)
        def rows(sql, args=window):
            return [dict(row) for row in db.execute(sql, args)]
        def detail(sql, args=window):
            return [json.loads(r["data"]) for r in db.execute(sql, args)]
        period = " FROM events WHERE t>=? AND t<? "
        if key:
            return dict(events=detail("SELECT data"+period+
                "AND (round_id=? OR trace_id=? OR task_id=? OR job_id=? OR round_id IN "
                "(SELECT round_id FROM events WHERE trace_id=? AND round_id IS NOT NULL)) "
                "ORDER BY t,id LIMIT 500 OFFSET ?", (*window, key, key, key, key, key, offset)))
        # Cohort by arrival; later delivery updates the same summary row.
        cohort = " FROM rounds WHERE t>=? AND t<? "
        metrics = """count(*) received,count(*) filter(where route='observe') observed,
          count(*) filter(where route='chat') addressed,count(*) filter(where route='chat' and sent) replied,
          count(*) filter(where route='chat' and not sent and finished) no_reply,
          count(*) filter(where route='chat' and not finished) unfinished,
          count(*) filter(where bad) affected,p95(ms) filter(where route='chat') p95_ms"""
        summary = rows("SELECT "+metrics+cohort)[0]
        activity = rows("""SELECT
            count(*) filter(where event='harness_turn') turns,
            count(*) filter(where event='harness_turn' and data->>'$.compressed'=1) compressed,
            count(*) filter(where event='harness_turn' and data->>'$.resumed'=1) resumed,
            count(*) filter(where event='harness_failed') fallbacks,
            count(*) filter(where event='model_completed') models,
            count(*) filter(where event='model_failed') model_errors,
            count(*) filter(where event='tool_finished') tools,
            count(*) filter(where event='tool_cached') cached_tools,
            sum(case when event='model_completed' then data->>'$.images' end) images,
            count(*) filter(where event='task_delivery' and data->>'$.result'='sent') delivered,
            count(*) filter(where event='task_delivery' and bad=1) unconfirmed,
            count(*) filter(where event='context_ready' and data->>'$.memory_warning'=1) memory_warnings,
            max(case when event='task_started' then data->>'$.delay_seconds' end) max_delay
            """+period+"AND event IN ('harness_turn','harness_failed','model_completed','model_failed',"
            "'tool_finished','tool_cached','task_delivery','context_ready','task_started')")[0]
        width = max(60, math.ceil((end-start)/48))
        trend = rows("SELECT ?+cast((t-?)/? as integer)*? bucket,count(*) received,"
                     "count(*) filter(where route='chat') addressed"+cohort+
                     "GROUP BY bucket ORDER BY bucket", (start,start,width,width,*window))
        recent = rows("SELECT *"+cohort+("AND (bad OR (route='chat' AND NOT sent)) " if failures else "")+
                      "ORDER BY t DESC LIMIT 50 OFFSET ?", (*window, offset))
        calls = rows("""SELECT event,coalesce(data->>'$.tool',data->>'$.model',data->>'$.component',event) name,
            count(*) calls,sum(bad) failures,p95(data->>'$.duration_ms') p95_ms,
            sum(data->>'$.prompt_tokens') input,sum(data->>'$.completion_tokens') output,
            sum(data->>'$.cached') cached,sum(data->>'$.reasoning') reasoning,
            max(data->>'$.prompt_tokens') peak_input""" +period+
            "AND event IN ('model_completed','model_failed','tool_finished','memory_read','image_download') "
            "GROUP BY event,name ORDER BY calls DESC LIMIT 100")
        # Only read raw JSON for the two partial minutes at window boundaries.
        first, last = math.ceil(start/60), math.floor(end/60)
        edge = """SELECT event,coalesce(data->>'$.stage',data->>'$.action',data->>'$.origin','') stage,
            coalesce(data->>'$.error_type',data->>'$.result',data->>'$.code','') result,
            1 n,bad failures""" + period
        groups = rows("SELECT event,stage,result,sum(n) n,sum(failures) failures FROM ("
                      "SELECT event,stage,result,n,failures FROM totals WHERE minute>=? AND minute<?"
                      " UNION ALL "+edge+" UNION ALL "+edge+
                      ") GROUP BY event,stage,result ORDER BY failures DESC,n DESC LIMIT 300",
                      (first,last,start,min(end,first*60),max(first,last)*60,end))
        latest = detail("SELECT data"+period+"AND event='host_sample' ORDER BY t DESC LIMIT 1")
        incidents = detail("SELECT data"+period+"AND (bad=1 OR event IN ('recovered','onebot_connected',"
                           "'onebot_disconnected','application_started','application_stopped','windows_event')) "
                           "ORDER BY t DESC LIMIT 60")
        tasks = detail("SELECT data"+period+"AND (task_id IS NOT NULL OR job_id IS NOT NULL) "
                       "ORDER BY t DESC LIMIT 80")
        return dict(start=timestamp(start), end=timestamp(end), summary=summary, trend=trend,
                    activity=activity, width=width, rounds=recent, calls=calls, groups=groups, incidents=incidents,
                    tasks=tasks, host=latest[0] if latest else None)
