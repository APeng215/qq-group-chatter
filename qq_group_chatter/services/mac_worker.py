"""Mac LaunchAgent. Only the trusted supervisor can reach SSH or Git."""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

from .rsi_draft import AUTHOR_PROMPT, Feature, checked_source
from .rsi_publish import BRANCH, Sandbox, VerificationError

ROOT = Path.home() / "Library/Application Support/ShennaiRSI"
CLI = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
ORIGIN = "git@github.com:APeng215/qq-group-chatter.git"
RPC = (r'cd /d D:\qq-group-chatter && '
       r'C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe '
       r'-I -X utf8 qq_group_chatter\services\mac_queue.py')
SCHEMA = {"type": "object", "properties": {"source": {"type": "string"}},
          "required": ["source"], "additionalProperties": False}


def exchange(request, *, deploy=False):
    # The command never contains any user input or job field.
    args = ["/usr/bin/ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=8", "-o", "ClearAllForwardings=yes", "shennai", RPC.replace("mac_queue.py", "mac_rollout.py") if deploy else RPC]
    response = subprocess.run(args, input=json.dumps(request).encode(), capture_output=True,
                              timeout=300 if deploy else 30, check=True)
    return json.loads(response.stdout)


def author(spec, previous, repair):
    prompt = (AUTHOR_PROMPT + "运行环境为 Monty 纯 Python 子集。仅生成实现，不调用任何工具。\n"
                  + json.dumps(dict(approved=spec, previous=previous, diagnostic=repair), ensure_ascii=False))
    return codex(prompt, SCHEMA)


def codex(prompt, schema):
    with tempfile.TemporaryDirectory(prefix="rsi-codex-") as directory:
        root = Path(directory)
        (root / "schema.json").write_text(json.dumps(schema))
        args = [CLI, "exec", "--ignore-user-config", "-c", 'model_reasoning_effort="medium"',
                "--no-subagents", "--disable", "shell_tool",
                "--disable", "unified_exec", "--disable", "apps", "--sandbox", "read-only",
                "--ephemeral", "--skip-git-repo-check", "--output-schema", "schema.json",
                "--output-last-message", "result.json", "-"]
        env = dict(HOME=str(Path.home()), PATH="/usr/bin:/bin:/opt/homebrew/bin", TMPDIR=directory)
        subprocess.run(args, input=prompt.encode(), cwd=root, timeout=180, env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return json.loads((root / "result.json").read_bytes())


class Conflict(Exception):
    pass


class Releases:
    def __init__(self, remote=ORIGIN):
        self.remote = remote

    def publish(self, parent, catalog, job_id, stage):
        body = json.dumps(catalog, ensure_ascii=False, indent=2, sort_keys=True).encode()
        return self.push(parent, body, job_id, stage, BRANCH, "tools.json")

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
    def __init__(self, baseline, sandbox, git, rpc=exchange, generate=author):
        self.baseline, self.sandbox, self.git = baseline, sandbox, git
        self.rpc, self.generate = rpc, generate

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
            state = job["state"]
            if job.get("kind") == "project":
                from .mac_project import execute
                return await execute(self, job, update)
            old = job["previous"]
            if state == "queued" and job["app"] != self.baseline:
                return await update("changed")
            if state == "undo":
                rev = await asyncio.to_thread(self.git.publish, job["revision"], old, job["id"], "undo")
                return await update("sent", revision=rev)
            feature = Feature.parse(job["spec"])
            if not feature:
                return await update("failed")
            if state == "queued":
                repair = {}
                for _ in range(3):
                    result = await asyncio.to_thread(self.generate, feature.spec(),
                        old.get(feature.name, {}).get("source"), repair)
                    try:
                        source = checked_source(result)
                        await self.sandbox.check(dict(feature=feature.spec(), source=source))
                        break
                    except (ValueError, SyntaxError, OverflowError, RecursionError, VerificationError) as exc:
                        repair = dict(previous=str(result.get("source", ""))[:64000],
                                      failure=str(exc)[:320] if isinstance(exc, VerificationError) else type(exc).__name__)
                else:
                    return await update("failed")
                return await update("prepare", source=source)
            if state != "prepared":
                raise ValueError("unknown job state")
            candidate = {**old, feature.name: dict(feature=feature.spec(), source=checked_source({"source": job["source"]}))}
            for item in candidate.values():
                await self.sandbox.check(item)
            rev = await asyncio.to_thread(self.git.publish, job["baseline"], candidate, job["id"], "publish")
            return await update("sent", revision=rev)
        except Conflict:
            return await update("conflict")
        except Exception:
            await update("release")
            raise


async def main():
    root = Path(__file__).resolve().parents[2]
    worker = Worker((root / "REVISION").read_text().strip(), Sandbox("/opt/homebrew/bin/node"), Releases())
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
