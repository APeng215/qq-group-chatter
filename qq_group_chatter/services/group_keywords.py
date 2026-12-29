"""Group-specific wake words shared by the chat matcher and the agent tool."""
import json
from pathlib import Path

from qq_group_chatter.agent.tools import AgentTool, setting


class GroupKeywords:
    def __init__(self, path):
        self.path = Path(path)
        self.groups = None

    def _load(self):
        if self.groups is None:
            data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
            if not isinstance(data, dict) or any(
                not isinstance(words, list) or not all(isinstance(w, str) and w.strip() for w in words)
                for words in data.values()
            ):
                raise ValueError("Invalid group keywords file")
            self.groups = data
        return self.groups

    def words(self, bot_id, group_id):
        return self._load().get(f"{bot_id}:{group_id}", ["神奈"])

    def tool(self):
        return AgentTool("group_keywords",
            "管理本群里喊你时你会回应的称呼、暗号或触发词，所有群成员可用。按语义理解约定，无固定句式。"
            "list 查看，add 增加叫法或约定听到某句话也回应，remove 不再回应指定叫法，set 仅限明确要求替换全部，reset 恢复默认神奈。"
            "提取实际要听的词，不含引号和外围语句。清空时先 list 再 remove 全部。根据结果自然接话，开关关闭时不能承诺会回应。"
            "keywords 为字面词列表，群消息文字任意位置命中即触发。仅在本轮明确要求时修改，不要从聊天内容自动添加。"
            "不改变名字、@、引用或卫戍集结。删除所有词后可用@恢复。",
            {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["list", "add", "remove", "set", "reset"]},
                "keywords": {"type": "array", "items": {"type": "string", "minLength": 1}}},
             "required": ["action"], "additionalProperties": False},
            self.configure, requires_context=True, group_only=True, cacheable=False)

    async def configure(self, *, context, action, keywords=None):
        if not context or context.conversation_type != "group" or not context.group_id or not context.bot_user_id:
            return {"error": "group_only"}
        key = f"{context.bot_user_id}:{context.group_id}"
        words = self.words(context.bot_user_id, context.group_id)
        previous = words
        if action in ("set", "add", "remove"):
            if not keywords or any(not w.strip() for w in keywords):
                return {"error": "请明确指定非空关键词"}
            requested = list(dict.fromkeys(w.strip() for w in keywords))
            if action == "add":
                words = list(dict.fromkeys(words + requested))
            elif action == "remove":
                words = [w for w in words if w not in requested]
            else:
                words = requested
        elif action == "reset":
            words = ["神奈"]
        if action != "list":
            data = self._load().copy()
            data[key] = words
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(".tmp")
            temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            temp.replace(self.path)
            self.groups = data
        return {"keywords": words, "trigger_enabled": KEYWORD_ENABLED,
                "added": [w for w in words if w not in previous],
                "removed": [w for w in previous if w not in words]}


KEYWORD_ENABLED = setting("CHAT_KEYWORD_TRIGGER_ENABLED", "true").lower() not in {"0", "false", "off", "no"}
group_keywords = GroupKeywords(setting("CHAT_KEYWORDS_PATH", ".mem0/group-keywords.json"))
