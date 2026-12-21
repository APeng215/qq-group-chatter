import pytest


@pytest.fixture
def chat_harness(tmp_path):
    from qq_group_chatter.agent.harness import Harness
    from qq_group_chatter.services.short_term_memory import ShortTermMemoryService

    return Harness(ShortTermMemoryService(), tmp_path / "harness")
