"""Count each model request once, without retaining prompts or tool arguments."""
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from qq_group_chatter.time_utils import LOCAL_TIMEZONE


def feature(trace):
    if trace.get("component") == "weather":
        return "天气早报"
    component = trace.get("component")
    op = trace.get("operation")
    if component == "stickers":
        return "表情学习" if op == "learn" else "表情选图"
    if component == "memory_planner":
        return "长期记忆规划"
    if op == "memory_error_notice":
        return "记忆异常提醒"
    if op == "grounded_search_reply":
        return "联网搜索"
    if component != "chat_agent":
        return "其他模型调用"
    # Attribute the decision to its requested tools; a final summary to the last tool batch.
    choices = (trace.get("raw_response") or {}).get("choices") or [{}]
    calls = (choices[0].get("message") or {}).get("tool_calls") or trace.get("tool_events")
    if not calls:
        calls = next((m["tool_calls"] for m in reversed(trace.get("messages") or [])
                      if m.get("role") == "assistant" and m.get("tool_calls")), [])
    names = {(c.get("function") or c).get("name") for c in calls}
    if names:
        return " + ".join(sorted({{
            "web_search": "联网搜索", "web_fetch": "网页阅读", "group_keywords": "群称呼",
            "group_weather": "天气管理", "weishu_roster": "卫戍名单", "weishu_summon": "卫戍召集",
            "group_info": "群概况", "group_search_members": "成员搜索", "group_member_info": "成员详情",
            "group_notices": "群公告", "group_honors": "群荣誉", "group_essences": "精华消息",
            "sticker_collect": "收藏表情决策", "sticker_react": "表情回复决策",
        }.get(name, "扩展工具") for name in names}))
    return "看图聊天" if (trace.get("image_context") or {}).get("sent_count") else "文字聊天"


def row(trace):
    usage = trace.get("usage") or {}
    prompt = usage.get("prompt_tokens")
    output = usage.get("completion_tokens")
    total = usage.get("total_tokens")
    if total is None and prompt is not None and output is not None:
        total = prompt + output
    day = datetime.fromisoformat(trace["created_at"].replace("Z", "+00:00")).astimezone(LOCAL_TIMEZONE).date()
    return (trace["trace_id"], day.isoformat(), feature(trace), trace.get("model") or "unknown",
            prompt, output, total, usage.get("prompt_cache_hit_tokens"),
            (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
            int(trace["status"] == "error"))


class TokenLedger:
    def __init__(self, path):
        self.path = Path(path).with_suffix(".tokens.sqlite3")
        self.loaded = False

    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=1)
        db.execute("""CREATE TABLE IF NOT EXISTS calls(
            id TEXT PRIMARY KEY, day TEXT, feature TEXT, model TEXT, input INTEGER, output INTEGER,
            total INTEGER, cached INTEGER, reasoning INTEGER, failed INTEGER)""")
        return closing(db)

    def record(self, traces, current_id=None):
        rows = []
        for t in traces:
            if t.get("status") not in ("success", "error") or (self.loaded and t["trace_id"] != current_id):
                continue
            try:
                rows.append(row(t))
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
        if rows:
            with self.connect() as db, db:
                db.executemany("INSERT OR IGNORE INTO calls VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        self.loaded = True

    def snapshot(self):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            return {"today": datetime.now(LOCAL_TIMEZONE).date().isoformat(),
                    "rows": [dict(r) for r in db.execute("""SELECT day,feature,model,count(*) calls,
                        sum(failed) failed,count(*)-count(total) missing,sum(input) input,sum(output) output,
                        sum(total) total,sum(cached) cached,sum(reasoning) reasoning
                        FROM calls GROUP BY day,feature,model ORDER BY day DESC,total DESC""")]}
