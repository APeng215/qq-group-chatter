"""Sent over SSH stdin. Uses only the two existing read-only SQLite ledgers."""
import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path


def connect(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    db.execute("pragma query_only=on")
    return db


def question(m):
    text = m.get("current_user_message") or ""
    if "当前用户消息：" in text:
        text = text.rsplit("当前用户消息：", 1)[-1]
    elif text.startswith("conversation_type:"):
        text = text.splitlines()[-1]
    return re.sub(r"^\[QQ:[^\]]+\]\s*", "", text).strip()


def tools(m):
    choices = (m.get("raw_response") or {}).get("choices") or [{}]
    calls = (choices[0].get("message") or {}).get("tool_calls") or []
    return [c["function"] for c in calls if c.get("function")]


def read(folder, view, key):
    with closing(connect(folder / "llm-traces.sqlite3")) as db:
        if view == "context":
            row = db.execute("SELECT messages FROM payloads WHERE id=?", (key,)).fetchone()
            return json.loads(row[0]) if row else None
        groups = {}
        for raw, in db.execute("SELECT metadata FROM traces ORDER BY created, rowid"):
            m = json.loads(raw)
            rid = m.get("round_id") or m["trace_id"]
            if view == "round" and rid != key:
                continue
            groups.setdefault(rid, []).append(m)
    with closing(connect(folder / "observability.sqlite3")) as obs:
        if view == "round":
            if key not in groups:
                return None
            fields = ("trace_id created_at component operation model attempt status thinking "
                      "duration_ms usage reasoning_content response_text final_reply tool_events "
                      "image_context fallback_reason error_type error_message validation_error").split()
            calls = [dict({f: m[f] for f in fields if f in m}, tools=tools(m)) for m in groups[key]]
            events = [dict(json.loads(data), bad=bad, t=t) for data, bad, t in obs.execute(
                "SELECT data,bad,t FROM events WHERE round_id=? ORDER BY t,id", (key,))]
            query = next((question(m) for m in groups[key] if m.get("component") == "chat_agent"
                          and question(m) not in ("", "[压缩]")), "")
            return dict(calls=calls, events=events, question=query)
        row = obs.execute("SELECT t,data FROM events WHERE event='host_sample' ORDER BY t DESC LIMIT 1").fetchone()
        host = dict(json.loads(row[1]), age=round(time.time()-row[0])) if row else {}
        rounds = []
        for rid, batch in groups.items():
            row = obs.execute("SELECT kind,revision,sent,bad,ms FROM rounds WHERE round_id=?", (rid,)).fetchone()
            kind, revision, sent, bad, ms = row or (None, None, None, False, None)
            main = [m for m in batch if m.get("component") == "chat_agent"] or batch
            answer = next((m["final_reply"] for m in reversed(main) if m.get("final_reply")), "")
            q = next((question(m) for m in main if question(m) and question(m) != "[压缩]"), "")
            usage = [m.get("usage") or {} for m in batch]
            def count(field):
                return sum(u.get(field) or 0 for u in usage)
            rounds.append(dict(id=rid, created=main[0]["created_at"], question=q[:350], answer=answer[:350],
                component=main[0].get("component"), calls=len(batch), kind=kind, version=revision,
                sent=sent, bad=bool(bad or any(m.get("error_type") or m.get("fallback_reason") or
                                              m.get("status") == "error" for m in batch)),
                ms=ms, tokens=count("total_tokens") or count("prompt_tokens")+count("completion_tokens"),
                cached=count("prompt_cache_hit_tokens"), prompt=count("prompt_tokens"),
                tools=list(dict.fromkeys(c["name"].removeprefix("mcp__qq__") for m in batch for c in tools(m)))))
        return dict(host=host, rounds=rounds[::-1])


def redact(text):
    text = re.sub(r'(?i)\b(?:sk-|gh[pousr]_|github_pat_)[a-z0-9_-]{12,}', '[已隐藏]', text)
    return re.sub(r'(?i)(bearer\s+|(?:api[_-]?key|password|access[_-]?token|密码|密钥)\s*[\\" ]*[:=：]\s*[\\" ]*)[^\s"\\,，]+',
                  r'\1[已隐藏]', text)


def safe(v):
    if isinstance(v, str):
        return redact(v)
    if isinstance(v, list):
        return [safe(item) for item in v]
    if isinstance(v, dict):
        return {k: "[已隐藏]" if k.lower() in {
            "api_key", "apikey", "authorization", "access_token", "password", "cookie", "secret"
        } else safe(item) for k, item in v.items()}
    return v


if __name__ == "__main__":
    data = read(Path("logs"), sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "")
    print(json.dumps(safe(data), ensure_ascii=False, separators=(",", ":")))
