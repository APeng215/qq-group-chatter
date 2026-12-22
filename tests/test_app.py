import subprocess
import sys
import uuid
from pathlib import Path

from qq_group_chatter.app import (
    ChatBotApplication,
    NoopMem0Client,
    create_default_conversation_archive_service,
    create_default_application,
    create_default_orchestrator,
)
from qq_group_chatter.models import build_private_conversation_context


def local_tmp_path(name):
    path = Path("tests/.tmp/app") / f"{name}-{uuid.uuid4().hex}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


async def test_default_orchestrator_can_reply_without_external_clients(monkeypatch):
    monkeypatch.setattr("qq_group_chatter.app.create_deepseek_chat_llm", lambda **kwargs: None)
    orchestrator = create_default_orchestrator(mem0_client=NoopMem0Client())
    context = build_private_conversation_context(
        user_id=123456,
        message_id="m1",
        nickname="阿咳",
        timestamp=123.0,
    )

    pending_reply = await orchestrator.handle_message(context=context, user_message="你好")

    assert pending_reply.content == "我现在还没有配置聊天模型。"


def test_app_import_does_not_import_nonebot_plugin():
    code = (
        "import sys;"
        "import qq_group_chatter.app;"
        "print('qq_group_chatter.plugins.chat' in sys.modules)"
    )

    result = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
    )

    assert result.stdout.strip() == "False"


def test_default_orchestrator_uses_deepseek_when_key_exists(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret")
    monkeypatch.delenv("DEEPSEEK_THINKING", raising=False)

    orchestrator = create_default_orchestrator(mem0_client=NoopMem0Client())

    assert orchestrator._chat_agent._llm.model == "deepseek-flash"
    assert orchestrator._chat_agent._llm.thinking == "enabled"


def test_default_orchestrator_can_disable_deepseek_thinking(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret")
    monkeypatch.setenv("DEEPSEEK_THINKING", "false")

    orchestrator = create_default_orchestrator(mem0_client=NoopMem0Client())

    assert orchestrator._chat_agent._llm.thinking == "disabled"


def test_chat_json_output_default_env_and_dotenv_wiring(monkeypatch):
    monkeypatch.setenv("WEB_SEARCH_ENABLED", "false")
    monkeypatch.delenv("CHAT_JSON_OUTPUT_ENABLED", raising=False)
    monkeypatch.setattr("qq_group_chatter.app._read_dotenv_key", lambda *args: None)
    factories = [create_default_orchestrator, create_default_application]
    for factory in factories:
        built = factory(chat_llm=object(), planner_llm=object(), mem0_client=NoopMem0Client())
        orchestrator = getattr(built, "orchestrator", built)
        assert orchestrator._chat_agent.json_output_enabled is False
    monkeypatch.setattr("qq_group_chatter.app._read_dotenv_key",
                        lambda key: "false" if key == "CHAT_JSON_OUTPUT_ENABLED" else None)
    for factory in factories:
        built = factory(chat_llm=object(), planner_llm=object(), mem0_client=NoopMem0Client())
        orchestrator = getattr(built, "orchestrator", built)
        assert orchestrator._chat_agent.json_output_enabled is False
    monkeypatch.setenv("CHAT_JSON_OUTPUT_ENABLED", "true")
    built = create_default_orchestrator(chat_llm=object(), planner_llm=object(), mem0_client=NoopMem0Client())
    assert built._chat_agent.json_output_enabled is True


def test_default_application_registers_deepseek_search_tools(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret")
    monkeypatch.setattr("qq_group_chatter.app.create_default_mem0_client", lambda **kwargs: NoopMem0Client())

    application = create_default_application()

    assert {"web_search", "web_fetch"} <= set(application.tools.tools)
    assert {"group_info", "group_search_members", "group_member_info", "group_notices",
            "group_honors", "group_essences"} <= set(application.tools.tools)
    assert {"weishu_roster", "weishu_summon"} <= set(application.tools.tools)
    assert "scheduled_task" in application.tools.tools
    assert "project_source" in application.tools.tools
    assert application.scheduled_tasks is not None
    assert "group_keywords" in application.tools.tools
    assert application.orchestrator._chat_agent.tools is application.tools


def test_default_application_wires_shared_llm_trace_store(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret")
    monkeypatch.setenv("QQ_GROUP_CHATTER_LLM_TRACE_PATH", "tests/.tmp/app-llm-traces.jsonl")
    monkeypatch.setenv("QQ_GROUP_CHATTER_LLM_TRACE_MAX_RECORDS", "7")
    monkeypatch.setattr("qq_group_chatter.app.create_default_mem0_client", lambda **kwargs: NoopMem0Client())

    application = create_default_application()

    chat_llm = application.orchestrator._chat_agent._llm
    planner_llm = application.long_term_memory._planner._llm
    assert application.llm_trace_store is not None
    assert chat_llm.trace_store is application.llm_trace_store
    assert planner_llm.trace_store is application.llm_trace_store
    assert application.llm_trace_store.max_records == 7


def test_default_application_wires_persistent_short_term_memory(monkeypatch):
    path = local_tmp_path("short-term-memory")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret")
    monkeypatch.setenv("SHORT_TERM_MEMORY_PATH", str(path))
    monkeypatch.setattr("qq_group_chatter.app.create_default_mem0_client", lambda **kwargs: NoopMem0Client())

    application = create_default_application()
    short_term = application.orchestrator._short_term_memory

    assert short_term._max_messages_per_conversation == 1000
    assert short_term._path == path
    assert application.orchestrator._short_term_limit == 100
    monkeypatch.setenv("SHORT_TERM_MEMORY_PROMPT_MESSAGES", "150")
    configured = create_default_application()
    assert configured.orchestrator._short_term_limit == 150
    assert configured.orchestrator._short_term_memory._max_messages_per_conversation == 1000


def test_default_application_wires_conversation_archive(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret")
    monkeypatch.setenv("CONVERSATION_ARCHIVE_MAX_MESSAGES_PER_CONVERSATION", "12")
    monkeypatch.setenv("CONVERSATION_ARCHIVE_TOP_K", "3")
    monkeypatch.setenv("CONVERSATION_ARCHIVE_CANDIDATE_K", "9")
    monkeypatch.setattr("qq_group_chatter.app.create_default_mem0_client", lambda **kwargs: NoopMem0Client())

    application = create_default_application()

    assert application.conversation_archive is not None
    assert application.orchestrator._conversation_archive is application.conversation_archive
    assert application.conversation_archive._max_messages_per_conversation == 12
    assert application.conversation_archive._top_k == 3
    assert application.conversation_archive._candidate_k == 9


def test_default_application_accepts_conversation_archive_mem0_client(monkeypatch):
    long_term_client = NoopMem0Client()
    archive_client = NoopMem0Client()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret")
    monkeypatch.setattr(
        "qq_group_chatter.app.create_default_mem0_client",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("should use injected clients")),
    )

    application = create_default_application(
        mem0_client=long_term_client,
        conversation_archive_mem0_client=archive_client,
    )

    assert application.long_term_memory._mem0 is long_term_client
    assert application.conversation_archive is not None
    assert application.conversation_archive._mem0 is archive_client


def test_default_application_reuses_injected_mem0_client_for_archive(monkeypatch):
    client = NoopMem0Client()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret")
    monkeypatch.setattr(
        "qq_group_chatter.app.create_default_mem0_client",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("should reuse injected client")),
    )

    application = create_default_application(mem0_client=client)

    assert application.long_term_memory._mem0 is client
    assert application.conversation_archive is not None
    assert application.conversation_archive._mem0 is client


def test_default_application_can_disable_conversation_archive(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret")
    monkeypatch.setenv("CONVERSATION_ARCHIVE_ENABLED", "false")
    monkeypatch.setattr("qq_group_chatter.app.create_default_mem0_client", lambda **kwargs: NoopMem0Client())

    application = create_default_application()

    assert application.conversation_archive is None
    assert application.orchestrator._conversation_archive is None


def test_default_orchestrator_does_not_create_web_search(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret")
    monkeypatch.setattr(
        "qq_group_chatter.app.create_default_web_search_service",
        lambda: (_ for _ in ()).throw(AssertionError("should not create web search")),
    )

    orchestrator = create_default_orchestrator(mem0_client=NoopMem0Client())

    assert orchestrator._web_search is None


def test_default_orchestrator_uses_in_memory_short_term_memory(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret")

    orchestrator = create_default_orchestrator(mem0_client=NoopMem0Client())

    assert orchestrator._short_term_memory._path is None


class FakeLongTermMemory:
    def __init__(self):
        self.started = 0
        self.stopped = 0

    async def start(self):
        self.started += 1

    async def stop(self):
        self.stopped += 1


class FakeConversationArchive:
    def __init__(self):
        self.started = 0
        self.stopped = 0

    async def start(self):
        self.started += 1

    async def stop(self):
        self.stopped += 1


class FakeOrchestrator:
    def __init__(self):
        self.long_term_memory = FakeLongTermMemory()


async def test_chat_bot_application_starts_and_stops_long_term_memory():
    orchestrator = FakeOrchestrator()
    archive = FakeConversationArchive()
    app = ChatBotApplication(
        orchestrator=orchestrator,
        long_term_memory=orchestrator.long_term_memory,
        conversation_archive=archive,
    )

    await app.start()
    await app.stop()

    assert orchestrator.long_term_memory.started == 1
    assert orchestrator.long_term_memory.stopped == 1
    assert archive.started == 1
    assert archive.stopped == 1
