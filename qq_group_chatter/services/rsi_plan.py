"""Immutable change specification shared by Windows and the Mac executor."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re


def plain(value):
    return isinstance(value, str) and bool(value.strip()) and value.isprintable() and "[cq:" not in value.lower()


@dataclass(frozen=True)
class Change:
    name: str
    description: str
    acceptance: tuple[str, ...]
    reproduction: str = ""
    evidence: str = ""

    @classmethod
    def parse(cls, spec):
        if not isinstance(spec, dict) or set(spec) - {"reproduction", "evidence"} != {
                "name", "description", "acceptance"}:
            return None
        checks = spec["acceptance"]
        if not isinstance(checks, list) or not checks or not all(map(plain, checks)):
            return None
        if any(not plain(v) for k, v in spec.items() if k != "acceptance"):
            return None
        if "evidence" in spec:
            try:
                record = json.loads(spec["evidence"])
                if (not isinstance(record, dict) or not re.fullmatch("[a-f0-9]{32}", record["round"])
                        or not re.fullmatch("[a-f0-9]{12}", record["receipt"])):
                    return None
            except (TypeError, KeyError, ValueError):
                return None
        return cls(spec["name"], spec["description"], tuple(checks),
                   spec.get("reproduction", ""), spec.get("evidence", ""))

    def spec(self):
        fields = dict(name=self.name, description=self.description, acceptance=list(self.acceptance))
        if self.reproduction:
            fields["reproduction"] = self.reproduction
        if self.evidence:
            fields["evidence"] = self.evidence
        return fields

    def preview(self):
        lines = [self.name, self.description]
        if self.evidence:
            lines.append("关联回复 · " + json.loads(self.evidence)["receipt"])
        if self.reproduction:
            lines.append("旧版复现 · " + self.reproduction)
        return "\n".join([*lines, "验收要求", *("• " + check for check in self.acceptance)])
