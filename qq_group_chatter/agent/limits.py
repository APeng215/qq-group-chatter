from dataclasses import dataclass

from .tools import setting


@dataclass(frozen=True)
class AgentLimits:
    model_calls: int = 0  # Zero means unlimited.
    tool_calls: int = 0
    tool_timeout: float = 20
    round_timeout: float = 120

    def __post_init__(self):
        if min(self.model_calls, self.tool_calls) < 0 or min(self.tool_timeout, self.round_timeout) <= 0:
            raise ValueError("Call limits must be nonnegative and timeouts must be positive")

    def timeout_for(self, name):
        # Explicit operator overrides win. CPU-heavy parsers, model-backed
        # tools and browser startup need more time than a metadata query.
        if self.tool_timeout == 20 and name in {
            "qq_materials", "sticker_collect", "sticker_react", "browse_web",
            "image_search", "view_images", "web_search", "web_fetch"
        }:
            return 55
        return self.tool_timeout

    @classmethod
    def from_env(cls):
        return cls(int(setting("AGENT_MAX_MODEL_CALLS", "0")),
                   int(setting("AGENT_MAX_TOOL_CALLS", "0")),
                   float(setting("AGENT_TOOL_TIMEOUT_SECONDS", "20")),
                   float(setting("AGENT_ROUND_TIMEOUT_SECONDS", "120")))
