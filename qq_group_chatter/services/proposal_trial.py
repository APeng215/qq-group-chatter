"""In-memory trial only. No repository, network, QQ client or command runner."""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass
from types import MappingProxyType
from uuid import uuid4


COPY = MappingProxyType({
    "default": "欢迎加入本群。",
    "warm": "欢迎新朋友，来一起聊聊吧！",
    "friendly": "新朋友来啦，欢迎一起玩！",
    "brief": "欢迎加入！",
    "short": "欢迎你！",
})
TARGET = "qq-group-chatter/welcome_text"
PROMPT = (
    "你是神奈的产品方案助手。仅针对欢迎语风格选择登记文案。"
    '温暖或亲切可选 warm、friendly，简短或精简可选 brief、short。'
    '只返回 JSON 对象，如 {"preset":"warm"}，无法满足返回 {"preset":"reject"}。'
)


def unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate fields")
    return obj


@dataclass(frozen=True)
class Proposal:
    id: str
    version: int
    bot: int
    group: int
    requester: int
    message: int
    request: str
    base: int
    before: str
    preset: str
    after: str
    expires: int
    target: str = TARGET

    def digest(self) -> str:
        data = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(data.encode()).hexdigest()


class FakeRelease:
    """Model a single service. No side effects outside this object."""

    def __init__(self, *, tests_pass=True, healthy=True):
        self.tests_pass = tests_pass
        self.healthy = healthy
        self.live = (0, COPY["default"])
        self.pushed = []
        self.steps = []

    def run(self, plan: Proposal) -> str:
        previous = self.live
        if (plan.target != TARGET or plan.preset not in COPY or plan.preset == "default"
                or plan.after != COPY[plan.preset] or previous != (plan.base, plan.before)):
            return "方案或基线已变化，拒绝执行。"
        candidate = (plan.base + 1, COPY[plan.preset])
        self.steps.extend(["implement", "test"])
        if not self.tests_pass or not candidate[1] or candidate[1] == previous[1]:
            return "模拟测试失败，未推送。"
        self.steps.append("push")
        self.pushed.append(candidate)
        self.steps.append("deploy")
        self.live = candidate
        self.steps.append("health")
        if not self.healthy:
            self.steps.append("rollback")
            self.live = previous
            return "模拟健康检查失败，已恢复上一版本。"
        return "模拟发布成功，健康检查通过。"


class ProposalTrial:
    def __init__(self, *, enabled=False, admin_id=None, model=None, clock=time.time, release=None):
        self.active = (enabled is True and type(admin_id) is int and admin_id > 0
                       and model is not None)
        self.admin_id = admin_id
        self.model = model
        self.clock = clock
        self.release = release or FakeRelease()
        self.pending: dict[str, tuple[Proposal, str]] = {}
        self.seen = set()
        self.version = 0

    async def request(self, event, text: str) -> str:
        if not self.active or event.message_type != "group":
            return "未开放提案。"
        # Never give the planner free-form instructions, credentials or an execution target.
        match = re.fullmatch(r"神奈需求[ ，,]+(?:把)?欢迎语(?:改得|改成|换成|再)?(?:更)?(温暖|亲切|简短|精简)(?:一点)?[。！!]?", text)
        if not match:
            return "试跑仅支持欢迎语，例如「神奈需求 欢迎语更简短」。"
        source = (event.self_id, event.group_id, event.user_id, event.message_id)
        if source in self.seen:
            return "这条需求已受理。"
        self.seen.add(source)
        style = match[1]
        base, before = self.release.live
        try:
            raw = await self.model.ainvoke(
                json.dumps({"style": style, "choices": dict(COPY)}, ensure_ascii=False),
                system_prompt=PROMPT, response_format={"type": "json_object"})
            choice = json.loads(raw, object_pairs_hook=unique_fields)
        except Exception:
            return "方案生成失败，未创建审批。"
        allowed = ("warm", "friendly") if style in ("温暖", "亲切") else ("brief", "short")
        preset = next((key for key in allowed if choice == {"preset": key}), None)
        if preset is None or before == COPY[preset]:
            return "没有符合需求的可用变更。"
        self.version += 1
        plan = Proposal(uuid4().hex, self.version, *source, text, base, before,
                        preset, COPY[preset], int(self.clock()) + 900)
        self.pending[plan.id] = (plan, plan.digest())
        return f"模拟方案 v{plan.version} 拟将欢迎语改为「{plan.after}」。待私聊审批，编号 {plan.id}"

    def review(self, event, text: str) -> str:
        if (not self.active or event.message_type != "private" or event.sub_type != "friend"
                or event.user_id != self.admin_id):
            return "无审批权限。"
        match = re.fullmatch(r"查看方案 ([a-f0-9]{32})|批准方案 ([a-f0-9]{32}) v([1-9][0-9]*) ([a-f0-9]{64})", text)
        if not match:
            return "请发送「查看方案 编号」获取完整审批指令。"
        key = match[1] or match[2]
        entry = self.pending.get(key)
        if not entry:
            return "方案不存在或已处理。"
        plan, digest = entry
        if plan.bot != event.self_id:
            return "方案不可用。"
        if self.clock() >= plan.expires:
            del self.pending[key]
            return "方案已过期。"
        if plan.id != key or plan.digest() != digest or (plan.base, plan.before) != self.release.live:
            return "方案或基线已变化，请重新提案。"
        if match[1]:
            return (f"本地模拟 · {plan.target} · 基线 {plan.base} · v{plan.version}\n"
                    f"需求「{plan.request}」\n「{plan.before}」→「{plan.after}」\n"
                    f"仅模拟测试、推送、部署，健康检查失败回退。剩余 {int(plan.expires-self.clock())} 秒。\n"
                    f"批准方案 {key} v{plan.version} {digest}")
        if match[3] != str(plan.version) or match[4] != digest:
            return "版本或摘要不匹配。"
        # No await between validation, consumption and execution. A failed run also consumes it.
        del self.pending[key]
        return self.release.run(plan)
