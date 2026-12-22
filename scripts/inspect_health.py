"""Read a local ledger, or probe Windows over the existing SSH alias from a Mac."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time


def probe():
    # No port scan, account IDs, login attempts with new credentials or log downloads.
    try:
        p = subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=8", "shennai", r"cd /d D:\qq-group-chatter && "
            r"C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe "
            r"-I qq_group_chatter\services\mac_rollout.py health"], capture_output=True, timeout=25)
        if p.returncode == 255:
            return "ssh_unreachable"
        if p.returncode:
            return "probe_failed"
        return {b"ok": "healthy", b"offline": "service_unhealthy"}.get(p.stdout.strip(), "probe_failed")
    except (OSError, subprocess.TimeoutExpired):
        return "probe_unavailable"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--watch", action="store_true", help="repeat external checks once a minute")
    parser.add_argument("--db", type=Path, default=Path("logs/observability.sqlite3"))
    parser.add_argument("--hours", type=float, default=24)
    parser.add_argument("--until", type=float, help="Unix time, exclusive")
    parser.add_argument("--key", default="")
    parser.add_argument("--errors", action="store_true")
    parser.add_argument("--offset", type=int, default=0)
    args = parser.parse_args()
    if args.probe or args.watch:
        last = None
        while True:
            status = probe()
            if last != status:
                print(json.dumps(dict(t=time.time(), status=status)), flush=True)
            if not args.watch:
                return int(status != "healthy")
            last = status
            time.sleep(60)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from qq_group_chatter.telemetry import report
    print(json.dumps(report(args.db, hours=args.hours, until=args.until, key=args.key,
                            failures=args.errors, offset=args.offset), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
