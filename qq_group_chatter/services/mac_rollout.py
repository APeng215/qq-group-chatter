"""Fixed Windows release command. Run with python -I, receive JSON via SSH stdin."""
import base64
import ctypes
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(".mem0/rsi")
TASK = "QQGroupChatter-NoneBot"


def call(*args):
    return subprocess.run(args, capture_output=True, timeout=45, check=True).stdout.decode().strip()


def git(*args):
    return call("git", "-c", "core.hooksPath=NUL", *args)


def ps(code):
    return call("powershell", "-NoProfile", "-NonInteractive", "-Command",
                "$ErrorActionPreference='Stop';" + code)


def healthy():
    try:
        return ps(r"""
$p=(Get-NetTCPConnection -LocalPort 8080 -State Listen|select -First 1).OwningProcess
$c=Get-NetTCPConnection -OwningProcess $p -LocalPort 8080 -State Established
if((Get-ScheduledTask QQGroupChatter-NoneBot).State -eq 'Running' -and
   (Get-CimInstance Win32_Process -Filter "ProcessId=$p").CommandLine -match 'bot\.py' -and
   @(Get-NetTCPConnection -LocalPort $c.RemotePort -RemotePort 8080 -State Established |
     Where-Object { (Get-Process -Id $_.OwningProcess).ProcessName -eq 'node' }).Count -eq 1 -and
   (Invoke-WebRequest http://127.0.0.1:8080/console -UseBasicParsing -TimeoutSec 3).StatusCode -eq 200){'ok'}
""") == "ok"
    except subprocess.SubprocessError:
        return False


def stop():
    pid = ps(r"""
$p=(Get-NetTCPConnection -LocalPort 8080 -State Listen -ea SilentlyContinue|select -First 1).OwningProcess
if($p -and (Get-CimInstance Win32_Process -Filter "ProcessId=$p").CommandLine -match 'bot\.py'){$p}
""")
    if pid:
        # Use a child so FreeConsole cannot disturb the SSH receipt stream.
        subprocess.run([sys.executable, "-I", __file__, "stop", str(int(pid))], check=True, timeout=10)
    for _ in range(20):
        if ps(f"(Get-ScheduledTask {TASK}).State") == "Ready":
            return
        time.sleep(1)
    raise RuntimeError("shutdown incomplete")


def start():
    ps(f"Start-ScheduledTask {TASK}")
    for _ in range(15):
        time.sleep(2)
        if healthy():
            return True
    return False


def switch(base, rev, marker):
    current = git("rev-parse", "HEAD")
    if current not in (base, rev) or git("status", "--porcelain"):
        return "conflict"
    if marker.exists() and current == base and marker.read_text() == "rollback":
        if healthy() or start():
            return "reverted"
        raise RuntimeError("recovery incomplete")
    if current == base:
        if not marker.exists():
            if not healthy():
                raise RuntimeError("baseline offline")
            marker.write_text("switch")
        git("update-ref", "refs/heads/rollback/rsi-" + rev, base)
        stop()
        try:
            if git("rev-parse", "HEAD") != base or git("status", "--porcelain"):
                return "conflict"
            git("merge", "--ff-only", rev)
        finally:
            if git("rev-parse", "HEAD") == base:
                start()
    if (not marker.exists() or marker.read_text() != "rollback") and (healthy() or start()):
        return "deployed"
    marker.write_text("rollback")
    stop()
    if git("rev-parse", "HEAD") != rev or git("status", "--porcelain"):
        raise RuntimeError("unexpected changes during rollback")
    git("reset", "--keep", base)
    if not start():
        raise RuntimeError("recovery incomplete")
    return "reverted"


def rollout(request):
    import sqlite3
    key = request["id"]
    if not re.fullmatch("[a-f0-9]{64}", key):
        raise ValueError()
    with sqlite3.connect(ROOT / "jobs.sqlite3") as db:
        row = db.execute("""SELECT body FROM jobs WHERE id=? AND state='prepared' AND result IS NULL
                          AND lease=? AND expires>?""", (key, request["lease"], time.time())).fetchone()
    if not row:
        raise ValueError("lease")
    job = json.loads(row[0])
    if job.get("kind") != "project" or not job.get("published"):
        raise ValueError("not published")
    base, rev = job["app"], job["candidate"]
    bundle = ROOT / (key + ".bundle")
    bundle.write_bytes(base64.b64decode(request["bundle"], validate=True))
    try:
        git("fetch", "--quiet", "--no-tags", str(bundle), "refs/heads/codex/rsi-" + key)
        if git("rev-parse", "FETCH_HEAD") != rev or git("show", "-s", "--format=%P", rev) != base:
            raise ValueError("unexpected candidate")
    finally:
        bundle.unlink(missing_ok=True)
    return switch(base, rev, ROOT / (key + ".state"))


if __name__ == "__main__":
    if sys.argv[1:] == ["health"]:
        print("ok" if healthy() else "offline")
    elif len(sys.argv) == 3 and sys.argv[1] == "stop":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.FreeConsole()
        if not kernel.AttachConsole(int(sys.argv[2])):
            raise OSError("attach")
        kernel.SetConsoleCtrlHandler(None, True)
        if not kernel.GenerateConsoleCtrlEvent(0, 0):
            raise OSError("stop")
        time.sleep(1)
        kernel.FreeConsole()
    else:
        print(json.dumps({"result": rollout(json.loads(sys.stdin.buffer.read()))}))
