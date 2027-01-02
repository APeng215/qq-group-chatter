"""Mac LaunchAgent. Only the trusted supervisor can reach SSH or Git."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, nullcontext
import ipaddress
import json
import os
import select
import shlex
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path.home() / "Library/Application Support/ShennaiRSI"
CLI = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
ORIGIN = "git@github.com:APeng215/qq-group-chatter.git"
RPC = (r'cd /d D:\qq-group-chatter && '
       r'C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe '
       r'-I -X utf8 qq_group_chatter\services\mac_queue.py')


def exchange(request, *, deploy=False):
    # The command never contains any user input or job field.
    args = ["/usr/bin/ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=8", "-o", "ClearAllForwardings=yes", "shennai", RPC.replace("mac_queue.py", "mac_rollout.py") if deploy else RPC]
    response = subprocess.run(args, input=json.dumps(request).encode(), capture_output=True,
                              timeout=300 if deploy else 30, check=True)
    return json.loads(response.stdout)


class _IPv4Connect(socketserver.StreamRequestHandler):
    """Retry broken IPv6 routes without changing system DNS or terminating TLS."""
    def handle(self):
        self.connection.settimeout(12)
        line = self.rfile.readline(512).split()
        if len(line) != 3 or line[0] != b"CONNECT" or line[1] not in (
                b"chatgpt.com:443", b"api.openai.com:443", b"auth.openai.com:443"):
            return
        remaining = 8192
        while remaining > 0:
            header = self.rfile.readline(remaining)
            if header == b"\r\n":
                break
            if not header:
                return
            remaining -= len(header)
        else:
            return
        host = line[1].split(b":")[0].decode()
        for *_, addr in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM):
            if not ipaddress.ip_address(addr[0]).is_global:
                continue
            try:
                upstream = socket.create_connection(addr, timeout=8)
                break
            except OSError:
                continue
        else:
            return
        with upstream:
            self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            peers = {self.connection: upstream, upstream: self.connection}
            while True:
                ready, _, _ = select.select(list(peers), [], [], 180)
                if not ready:
                    return
                for source in ready:
                    data = source.recv(65536)
                    if not data:
                        return
                    peers[source].sendall(data)


class _Relay(socketserver.ThreadingTCPServer):
    def handle_error(self, request, client_address):
        pass  # Only the CLI reports whether its request succeeded.


@contextmanager
def ipv4_route():
    with _Relay(("127.0.0.1", 0), _IPv4Connect) as relay:
        thread = threading.Thread(target=relay.serve_forever, args=(0.1,), daemon=True)
        thread.start()
        try:
            yield {"HTTPS_PROXY": f"http://127.0.0.1:{relay.server_address[1]}"}
        finally:
            relay.shutdown()
            thread.join()


def codex(prompt, schema):
    with tempfile.TemporaryDirectory(prefix="rsi-codex-") as directory:
        root = Path(directory)
        (root / "schema.json").write_text(json.dumps(schema))
        args = [CLI, "exec", "-m", "gpt-6.3-astra", "--ignore-user-config", "-c", 'model_reasoning_effort="medium"',
                "--no-subagents", "--disable", "shell_tool",
                "--disable", "unified_exec", "--disable", "apps", "--sandbox", "read-only",
                "--ephemeral", "--skip-git-repo-check", "--output-schema", "schema.json",
                "--output-last-message", "result.json", "-"]
        env = dict(HOME=str(Path.home()), PATH="/usr/bin:/bin:/opt/homebrew/bin", TMPDIR=directory)
        # This Mac has intermittent IPv6 resets. Prefer IPv4 for the CLI only.
        # Keep the OS route as an alternative. No partial file survives a retry.
        result = root / "result.json"
        for attempt, delay in enumerate((2, 5, 0)):
            result.unlink(missing_ok=True)
            try:
                with (nullcontext({}) if attempt == 1 else ipv4_route()) as routing:
                    subprocess.run(args, input=prompt.encode(), cwd=root, timeout=180 if attempt != 1 else 60,
                                   env=env | routing, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
                return json.loads(result.read_bytes())
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                transient = isinstance(exc, subprocess.TimeoutExpired) or any(k in (exc.stderr or b"").lower() for k in (
                    b"routing discovery failed", b"reconnecting", b"connection failed", b"stream disconnected"))
                if not delay or not transient:
                    raise
                time.sleep(delay)


class Conflict(Exception):
    pass


class Releases:
    def __init__(self, remote=ORIGIN):
        self.remote = remote

    def push(self, parent, body, job_id, stage, branch, filename):
        # A receipt in the commit identifies an already successful push after
        # a lost SSH acknowledgement. Only a direct child of parent is accepted.
        env = {"HOME": str(Path.home()), "PATH": "/usr/bin:/bin",
               "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_SSH_COMMAND": "/usr/bin/ssh -F " + shlex.quote(str(ROOT / "github_config"))}
        with tempfile.TemporaryDirectory(prefix="rsi-publish-") as directory:
            def git(*args, data=b""):
                return subprocess.run(["/usr/bin/git", "-c", "user.name=Shennai RSI", "-c",
                    "user.email=rsi@localhost", *args], cwd=directory, input=data,
                    capture_output=True, timeout=50, check=True, env=env).stdout.decode().strip()

            git("init", "--bare", "-q")
            head = git("ls-remote", self.remote, branch).split()
            current = head[0] if head else ""
            if current:
                git("fetch", "--no-tags", "--quiet", self.remote, branch)
                if current != git("rev-parse", "FETCH_HEAD"):
                    raise Conflict()
            message = f"RSI {stage} {job_id}"
            blob = git("hash-object", "-w", "--stdin", data=body)
            tree = git("mktree", data=f"100644 blob {blob}\t{filename}\n".encode())
            if current != parent:
                if (current and git("show", "-s", "--format=%s", current) == message
                        and git("show", "-s", "--format=%P", current) == parent
                        and git("show", "-s", "--format=%T", current) == tree):
                    return current
                raise Conflict()
            rev = git("commit-tree", tree, *(["-p", parent] if parent else []), "-m", message)
            git("push", "--quiet", f"--force-with-lease={branch}:{parent}", self.remote, f"{rev}:{branch}")
            return rev


class Worker:
    def __init__(self, baseline, git, rpc=exchange):
        self.baseline, self.git, self.rpc = baseline, git, rpc

    async def step(self):
        job = await asyncio.to_thread(self.rpc, {"op": "claim"})
        if not job:
            return False

        async def update(op, **fields):
            result = await asyncio.to_thread(self.rpc, dict(op=op, id=job["id"], lease=job["lease"], **fields))
            if not result.get("ok"):
                raise RuntimeError("lost lease")
            return True

        try:
            from .mac_project import execute
            return await execute(self, job, update)
        except Conflict:
            return await update("conflict")
        except Exception:
            await update("release")
            raise


async def main():
    root = Path(__file__).resolve().parents[2]
    worker = Worker((root / "REVISION").read_text().strip(), Releases())
    worker.revision_path = root / "REVISION"
    for _ in range(4):
        if not await worker.step():
            break


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        print(type(exc).__name__, file=sys.stderr)
        sys.exit(1)
