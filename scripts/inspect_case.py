"""Query case events in Beijing time without opening raw LLM traces."""
import argparse
import json
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path


def local_time(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
    return parsed


def events(paths, args):
    for path in paths:
        try:
            stream = path.open(encoding="utf-8", errors="replace")
        except FileNotFoundError:  # Rotation between passes
            continue
        with stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    ts = local_time(row["ts"])
                    if not isinstance(row["event"], str):
                        continue
                except (KeyError, TypeError, ValueError):
                    continue
                if (args.since and ts < args.since) or (args.until and ts >= args.until):
                    continue
                if args.conversation and row.get("conversation_id_hash") != args.conversation:
                    continue
                if args.round and row.get("round_id") != args.round:
                    continue
                yield row


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, default=Path("logs"))
    parser.add_argument("--since", type=local_time, help="inclusive ISO date/time")
    parser.add_argument("--until", type=local_time, help="exclusive ISO date/time")
    parser.add_argument("--round")
    parser.add_argument("--conversation", help="conversation_id_hash")
    parser.add_argument("--task")
    parser.add_argument("--trace")
    parser.add_argument("--errors", action="store_true", help="include rounds with errors")
    parser.add_argument("--limit", type=int, default=100, help="last N events, 0 for all")
    args = parser.parse_args(argv)
    if args.limit < 0:
        parser.error("--limit cannot be negative")
    paths = [*sorted(args.dir.glob("cases.*.jsonl")), args.dir / "cases.jsonl"]

    def matches(row):
        return ((not args.task or row.get("task_id") == args.task)
                and (not args.trace or row.get("trace_id") == args.trace)
                and (not args.errors or row["event"] == "error"))

    rounds = set()
    if args.task or args.trace or args.errors:
        rounds = {r["round_id"] for r in events(paths, args) if matches(r) and r.get("round_id")}
    rows = (r for r in events(paths, args) if matches(r) or r.get("round_id") in rounds)
    for row in deque(rows, maxlen=args.limit) if args.limit else rows:
        print(json.dumps(row, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
