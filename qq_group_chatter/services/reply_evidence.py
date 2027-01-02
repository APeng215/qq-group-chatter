"""Read only scoped, projected facts about a quoted QQ reply."""
from collections import Counter
from contextlib import closing
import json
import re
import sqlite3

from ..observability import hash_identifier
from ..telemetry import project as safe_fields

KINDS = {"reply_part_sent", "search_notice_sent", "image_sent", "sticker_sent", "repeat_sent"}


def reader(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2))


def historical(logs, sent):
    # Older text receipts predate the telemetry projection. Filter before parsing.
    for path in logs.glob("cases*.jsonl"):
        with path.open("rb") as stream:
            for line in stream:
                if sent.encode() in line:
                    try:
                        row = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(row, dict) and row.get("sent_id_hash") == sent:
                        yield row


def inspect_receipt(logs, trace, ctx):
    quote = ctx.quoted_message
    if not (quote and quote.user_id == ctx.bot_user_id and quote.message_id == ctx.reply_to_message_id):
        return None
    sent = hash_identifier(quote.message_id)

    def matches(rows):
        return {(r["round_id"], r["event"], r.get("part") or r.get("index")): r for r in rows
                if r.get("event") in KINDS and re.fullmatch("[a-f0-9]{32}", r.get("round_id") or "")
                and r.get("bot_id_hash") == hash_identifier(ctx.bot_user_id)
                and r.get("conversation_id_hash") == hash_identifier(ctx.conversation_id)}

    with reader(logs / "observability.sqlite3") as db:
        rows = db.execute("SELECT data FROM events WHERE json_extract(data,'$.sent_id_hash')=?", (sent,))
        receipts = matches(json.loads(data) for data, in rows)
        if not receipts:
            receipts = matches(historical(logs, sent))
        if len(receipts) != 1:
            return None
        (rid, kind, part), receipt = receipts.popitem()
        events = [safe_fields(json.loads(data)) for data, in db.execute(
            "SELECT data FROM events WHERE round_id=? ORDER BY t,id", (rid,))]
    counts = Counter(e["event"] for e in events if "event" in e)
    tools = Counter((e.get("tool"), e.get("result")) for e in events if e.get("event") == "tool_finished")
    result = dict(round=rid, receipt=sent, kind=kind, part=part, revision=safe_fields(receipt).get("revision"),
                  sent={k: counts[k] for k in sorted(KINDS) if counts[k]},
                  tools=[dict(name=n, result=r, count=c) for (n, r), c in tools.items()],
                  errors=sorted({e["error_type"] for e in events if e.get("error_type")}),
                  model_calls=sum(e.get("event") == "model_started" and e.get("component") == "chat_agent" for e in events))
    # Compare just the quoted text, never return prompts, reasoning, tool arguments or other messages.
    if trace and trace.is_file() and quote.content:
        try:
            with reader(trace) as db:
                calls, found = db.execute("""SELECT count(*),max(instr(metadata->>'$.response_text',?)>0)
                    FROM traces WHERE metadata->>'$.round_id'=? AND metadata->>'$.component'='chat_agent'""",
                    (quote.content, rid)).fetchone()
            if calls and found is not None:
                result.update(retained_calls=calls, quote_in_retained_model_text=bool(found))
        except sqlite3.Error:
            pass  # Optional trace retention is independent from receipt attribution.
    return result
