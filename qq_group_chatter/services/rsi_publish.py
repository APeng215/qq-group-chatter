"""One immutable service catalog. Only data crosses the sandbox boundary."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .rsi_draft import AUTHOR_PROMPT, Feature, checked_source

BRANCH = "refs/heads/codex/rsi-tools"
REMOTE = "https://github.com/APeng215/qq-group-chatter.git"
RUNTIME = Path(__file__).resolve().parents[2] / "rsi-runtime" / "run.mjs"


class VerificationError(Exception):
    pass


class Sandbox:
    def __init__(self, node, runtime=RUNTIME):
        if not node or not Path(node).is_file():
            raise ValueError("RSI_NODE must point to Node")
        self.node = str(Path(node).resolve(strict=True))
        self.runtime = Path(runtime).resolve(strict=True)
        self.slots = asyncio.Semaphore(2)

    def _invoke(self, source, inputs):
        body = json.dumps(dict(source=source, inputs=inputs), allow_nan=False).encode()
        if len(body) > 512000:
            raise VerificationError("input too large")
        env = {k: v for k, v in os.environ.items()
               if k.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"}}
        p = subprocess.run([self.node, str(self.runtime)], input=body, cwd=self.runtime.parent,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                           timeout=15, check=True)
        result = json.loads(p.stdout)
        values = result.get("values")
        if not isinstance(values, list) or len(values) != len(inputs) or any(
                type(v) is not str or "[cq:" in v.lower() for v in values):
            raise VerificationError("runtime exception or invalid return type")
        return values

    async def run(self, source, inputs):
        async with self.slots:
            return await asyncio.to_thread(self._invoke, source, inputs)

    async def check(self, item):
        feature = Feature.parse(item["feature"])
        source = checked_source({"source": item["source"]})
        if not feature:
            raise VerificationError("invalid specification")
        got = await self.run(source, [json.loads(k) for k, _ in feature.cases])
        for index, (actual, (_, expected)) in enumerate(zip(got, feature.cases)):
            if actual != expected:
                raise VerificationError(f"example {index + 1} mismatch: {actual[:240]!r}")


class GitCatalog:
    """Use an independent branch in the existing repo. No checkout, shell or service secrets."""
    def __init__(self, remote=REMOTE):
        self.remote = remote

    def push(self, parent, catalog):
        with TemporaryDirectory(prefix="rsi-git-") as root:
            env = {k: v for k, v in os.environ.items() if k.upper() in {
                "PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT",
                "WINDIR", "TEMP", "TMP", "HOMEDRIVE", "HOMEPATH", "PROGRAMFILES"}}
            env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")

            def git(*args, data=b""):
                return subprocess.run(["git", "-c", "user.name=Shennai RSI", "-c",
                    "user.email=rsi@localhost", *args], cwd=root, input=data,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=45, env=env,
                    check=True).stdout.decode().strip()

            git("init", "--bare", "--quiet")
            if parent:
                git("fetch", "--quiet", "--no-tags", "--depth=1", self.remote, BRANCH)
                if git("rev-parse", "FETCH_HEAD") != parent:
                    raise ValueError("stale remote")
            body = json.dumps(catalog, ensure_ascii=False, sort_keys=True, indent=2).encode()
            blob = git("hash-object", "-w", "--stdin", data=body)
            tree = git("mktree", data=f"100644 blob {blob}\ttools.json\n".encode())
            rev = git("commit-tree", tree, *(["-p", parent] if parent else []),
                      "-m", "Publish verified Shennai tools")
            git("push", "--quiet", f"--force-with-lease={BRANCH}:{parent}", self.remote, f"{rev}:{BRANCH}")
            return rev


class Publisher:
    def __init__(self, directory, sandbox, git, health):
        self.sandbox, self.git, self.health = sandbox, git, health
        self.lock = asyncio.Lock()
        self.path = Path(directory) / "active.json"
        self.blocked = self.path.with_suffix(".pending").exists()
        self.revision = ""
        self.catalog = {}
        if self.path.exists():
            state = json.loads(self.path.read_bytes())
            if not isinstance(state["revision"], str) or (state["revision"] or state["tools"]) and not state["revision"].isalnum():
                raise ValueError("invalid revision")
            for name, item in state["tools"].items():
                if Feature.parse(item["feature"]).name != name:
                    raise ValueError("invalid catalog")
                checked_source({"source": item["source"]})
            self.revision, self.catalog = state["revision"], state["tools"]

    def _save(self, revision, catalog):
        tmp = self.path.with_suffix("." + uuid4().hex)
        tmp.write_text(json.dumps(dict(revision=revision, tools=catalog)), encoding="utf8")
        os.replace(tmp, self.path)
        self.revision, self.catalog = revision, catalog

    async def publish(self, feature, baseline, generate, bot_id):
        async with self.lock:
            if self.blocked or self.revision != baseline:
                return "发布状态待核对或基线已变化，请重新核对。"
            prior = self.catalog.get(feature.name)
            spec = feature.spec()
            feedback = {}
            for attempt in range(3):
                result = await generate(AUTHOR_PROMPT + "目标运行环境为 Monty 纯 Python 子集。按示例精确输出。",
                    approved_feature=spec, existing_source=prior["source"] if prior else None,
                    repair=feedback)
                try:
                    source = checked_source(result)
                    item = dict(feature=spec, source=source)
                    await self.sandbox.check(item)
                    break
                except (SyntaxError, ValueError, RecursionError, OverflowError, VerificationError) as exc:
                    feedback = dict(source=str(result.get("source", ""))[:64000],
                                    error=str(exc)[:320] if isinstance(exc, VerificationError) else type(exc).__name__)
                except (OSError, subprocess.SubprocessError):
                    return "隔离运行环境不可用，未推送。"
            else:
                return "初次实现和两次自动修复均未通过验收，未推送。"
            previous = self.catalog
            candidate = {**previous, feature.name: item}
            if previous == candidate:
                return "现有版本已满足方案，没有变更。"
            try:
                for name, old in previous.items():
                    if name != feature.name:
                        await self.sandbox.check(old)
            except Exception:
                return "已有工具回归检查失败，未推送。"
            self.path.parent.mkdir(parents=True, exist_ok=True)
            marker = self.path.with_suffix(".pending")
            marker.write_text(json.dumps({"base": baseline}), encoding="utf8")
            self.blocked = True
            try:
                rev = await asyncio.to_thread(self.git.push, baseline, candidate)
            except Exception:
                return "验收已通过，但推送未确认，线上未切换。请核对远端和凭据。"
            try:
                # Probe the exact candidate through the production runner before
                # making it visible. A crash leaves the previous catalog active.
                await self.sandbox.check(candidate[feature.name])
                if not await asyncio.wait_for(self.health(bot_id), 10):
                    raise VerificationError("OneBot offline")
                self._save(rev, candidate)
            except Exception:
                try:
                    undo = await asyncio.to_thread(self.git.push, rev, previous)
                    self._save(undo, previous)
                except Exception:
                    return "本地仍使用旧版，远端回退未确认，已暂停发布。"
                answer = "健康检查失败，已回退到旧版。"
            else:
                answer = f"工具 {feature.name} 已通过验收、推送和上线检查。"
            marker.unlink()
            self.blocked = False
            return answer
