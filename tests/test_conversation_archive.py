from qq_group_chatter.models import ChatMessage, build_group_conversation_context
from qq_group_chatter.services.conversation_archive import ConversationArchiveService


class FakeMem0Client:
    def __init__(self, search_results=None, get_all_results=None):
        self.add_calls = []
        self.search_calls = []
        self.get_all_calls = []
        self.delete_calls = []
        self.search_results = search_results or []
        self.get_all_results = get_all_results or []

    def add(self, messages, *, user_id, metadata=None, infer=True):
        self.add_calls.append(
            {
                "messages": messages,
                "user_id": user_id,
                "metadata": metadata,
                "infer": infer,
            }
        )
        return {"id": "archive-1"}

    def search(self, query, *, filters=None, top_k=None):
        self.search_calls.append({"query": query, "filters": filters, "top_k": top_k})
        return self.search_results

    def get_all(self, *, filters=None, top_k=20):
        self.get_all_calls.append({"filters": filters, "top_k": top_k})
        return self.get_all_results

    def delete(self, memory_id):
        self.delete_calls.append(memory_id)
        return {"id": memory_id}


def message(*, content="苹果太酸了", message_id="m1", timestamp=1000.0):
    return ChatMessage(
        conversation_id="qq_group:888888",
        role="user",
        content=content,
        user_id="123456",
        nickname="阿咳",
        message_id=message_id,
        timestamp=timestamp,
    )


def context():
    return build_group_conversation_context(
        group_id=888888,
        user_id=123456,
        message_id="m2",
        nickname="阿咳",
        timestamp=2000.0,
    )


async def test_model_can_recall_and_page_old_text_in_the_current_conversation():
    old = {
        "id": "archived",
        "memory": "旧细节" * 1400 + "收尾编号",
        "metadata": {"message_id": "m1", "role": "user", "source_nickname": "阿咳",
                     "timestamp": 1000.0},
    }
    mem0 = FakeMem0Client(search_results={"results": [old]}, get_all_results={"results": [old]})
    tool = ConversationArchiveService(mem0_client=mem0).recall_tool()
    first = await tool.execute(query="收尾编号", context=context())
    second = await tool.execute(query="收尾编号", offset=first["next_offset"], context=context())
    assert len(first["messages"]) == 4
    assert second["messages"][-1]["text"].endswith("收尾编号")
    assert second["next_offset"] is None
    assert {call["filters"]["conversation_id"] for call in mem0.search_calls} == {"qq_group:888888"}


async def test_archive_enqueue_writes_message_with_archive_metadata():
    mem0 = FakeMem0Client()
    service = ConversationArchiveService(mem0_client=mem0)

    await service.enqueue_message(message())
    await service.join()

    assert mem0.add_calls == [
        {
            "messages": [{"role": "user", "content": "苹果太酸了"}],
            "user_id": "qq_archive:qq_group:888888",
            "metadata": {
                "archive_type": "conversation_message",
                "conversation_id": "qq_group:888888",
                "conversation_type": "group",
                "source_user_id": "123456",
                "source_nickname": "阿咳",
                "role": "user",
                "message_id": "m1",
                "timestamp": 1000.0,
            },
            "infer": False,
        }
    ]


async def test_archive_enqueue_prunes_old_messages_after_write():
    mem0 = FakeMem0Client(
        get_all_results=[
            {
                "id": "old",
                "memory": "旧消息",
                "metadata": {
                    "archive_type": "conversation_message",
                    "conversation_id": "qq_group:888888",
                    "message_id": "old",
                    "timestamp": 100.0,
                },
            },
            {
                "id": "new",
                "memory": "新消息",
                "metadata": {
                    "archive_type": "conversation_message",
                    "conversation_id": "qq_group:888888",
                    "message_id": "new",
                    "timestamp": 200.0,
                },
            },
        ]
    )
    service = ConversationArchiveService(
        mem0_client=mem0,
        max_messages_per_conversation=1,
    )

    await service.enqueue_message(message())
    await service.join()

    assert mem0.get_all_calls == [
        {
            "filters": {
                "user_id": "qq_archive:qq_group:888888",
                "conversation_id": "qq_group:888888",
                "archive_type": "conversation_message",
            },
            "top_k": 10000,
        }
    ]
    assert mem0.delete_calls == ["old"]


async def test_archive_enqueue_skips_prune_when_limit_is_disabled():
    mem0 = FakeMem0Client()
    service = ConversationArchiveService(
        mem0_client=mem0,
        max_messages_per_conversation=0,
    )

    await service.enqueue_message(message())
    await service.join()

    assert mem0.get_all_calls == []
    assert mem0.delete_calls == []


async def test_archive_search_filters_current_conversation_and_returns_records():
    mem0 = FakeMem0Client(
        search_results=[
            {
                "id": "r1",
                "memory": "苹果太酸了",
                "score": 0.91,
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": "m1",
                    "timestamp": 1000.0,
                },
            }
        ]
    )
    service = ConversationArchiveService(mem0_client=mem0)

    records = await service.search("苹果", context())

    assert mem0.search_calls == [
        {
            "query": "苹果",
            "filters": {
                "user_id": "qq_archive:qq_group:888888",
                "conversation_id": "qq_group:888888",
                "archive_type": "conversation_message",
            },
            "top_k": 20,
        }
    ]
    assert len(records) == 1
    assert records[0].content == "苹果太酸了"
    assert records[0].user_id == "123456"
    assert records[0].score is not None
    assert records[0].is_semantic_hit is True


async def test_archive_search_includes_two_previous_messages_for_semantic_hit():
    mem0 = FakeMem0Client(
        search_results=[
            {
                "id": "hit",
                "memory": "对，就是那个，之后都少辣点",
                "score": 0.95,
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": "m3",
                    "timestamp": 300.0,
                },
            }
        ],
        get_all_results=[
            {
                "id": "m1",
                "memory": "最近胃不太舒服",
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": "m1",
                    "timestamp": 100.0,
                },
            },
            {
                "id": "m2",
                "memory": "那先别吃太辣的",
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": None,
                    "source_nickname": "神奈",
                    "role": "assistant",
                    "message_id": "prev-2",
                    "timestamp": 200.0,
                },
            },
            {
                "id": "m3",
                "memory": "对，就是那个，之后都少辣点",
                "score": 0.95,
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": "m3",
                    "timestamp": 300.0,
                },
            },
        ],
    )
    service = ConversationArchiveService(mem0_client=mem0)

    records = await service.search("少辣", context())

    assert mem0.get_all_calls == [
        {
            "filters": {
                "user_id": "qq_archive:qq_group:888888",
                "conversation_id": "qq_group:888888",
                "archive_type": "conversation_message",
            },
            "top_k": 100_002,
        }
    ]
    assert [record.message_id for record in records] == ["m1", "prev-2", "m3"]
    assert [record.is_semantic_hit for record in records] == [False, False, True]


async def test_archive_search_dedupes_overlapping_context_windows_chronologically():
    mem0 = FakeMem0Client(
        search_results=[
            {
                "id": "m3",
                "memory": "命中三",
                "score": 0.95,
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": "prev-3",
                    "timestamp": 300.0,
                },
            },
            {
                "id": "m4",
                "memory": "命中四",
                "score": 0.94,
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": "prev-4",
                    "timestamp": 400.0,
                },
            },
        ],
        get_all_results=[
            {
                "id": f"m{index}",
                "memory": f"消息{index}",
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": f"prev-{index}",
                    "timestamp": float(index * 100),
                },
            }
            for index in range(1, 5)
        ],
    )
    service = ConversationArchiveService(mem0_client=mem0)

    records = await service.search("命中", context(), limit=2)

    assert [record.message_id for record in records] == [
        "prev-1",
        "prev-2",
        "prev-3",
        "prev-4",
    ]
    assert [record.is_semantic_hit for record in records] == [False, False, True, True]


async def test_archive_search_excludes_current_message_from_expanded_context():
    mem0 = FakeMem0Client(
        search_results=[
            {
                "id": "hit",
                "memory": "旧消息",
                "score": 0.91,
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": "m1",
                    "timestamp": 1000.0,
                },
            }
        ],
        get_all_results=[
            {
                "id": "current",
                "memory": "当前消息",
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": "m2",
                    "timestamp": 2000.0,
                },
            },
            {
                "id": "old",
                "memory": "旧消息",
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": "m1",
                    "timestamp": 1000.0,
                },
            },
        ],
    )
    service = ConversationArchiveService(mem0_client=mem0)

    records = await service.search("旧消息", context(), limit=1)

    assert [record.message_id for record in records] == ["m1"]


async def test_archive_search_expands_context_by_timestamp_when_message_id_is_missing():
    mem0 = FakeMem0Client(
        search_results=[
            {
                "id": "hit",
                "memory": "没有 message id 的命中",
                "score": 0.95,
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": None,
                    "timestamp": 300.0,
                },
            }
        ],
        get_all_results=[
            {
                "id": "m1",
                "memory": "前文一",
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": "m1",
                    "timestamp": 100.0,
                },
            },
            {
                "id": "m2",
                "memory": "前文二",
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": "prev-2",
                    "timestamp": 200.0,
                },
            },
            {
                "id": "hit",
                "memory": "没有 message id 的命中",
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": None,
                    "timestamp": 300.0,
                },
            },
        ],
    )
    service = ConversationArchiveService(mem0_client=mem0)

    records = await service.search("命中", context(), limit=1)

    assert [record.content for record in records] == ["前文一", "前文二", "没有 message id 的命中"]
    assert [record.is_semantic_hit for record in records] == [False, False, True]


async def test_archive_search_treats_legacy_senderless_reply_as_assistant():
    mem0 = FakeMem0Client(
        search_results=[
            {
                "id": "r1",
                "memory": "老大，吃碗热馄饨面吧",
                "score": 0.91,
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": None,
                    "source_nickname": None,
                    "message_id": None,
                    "timestamp": 1000.0,
                },
            }
        ]
    )
    service = ConversationArchiveService(mem0_client=mem0)

    records = await service.search("馄饨面", context())

    assert len(records) == 1
    assert records[0].role == "assistant"
    assert records[0].user_id is None
    assert records[0].nickname == "神奈"


async def test_archive_search_excludes_current_message():
    mem0 = FakeMem0Client(
        search_results=[
            {
                "id": "current",
                "memory": "苹果",
                "score": 0.99,
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": "m2",
                    "timestamp": 2000.0,
                },
            },
            {
                "id": "old",
                "memory": "我买的苹果太酸了",
                "score": 0.91,
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": "m1",
                    "timestamp": 1000.0,
                },
            },
        ]
    )
    service = ConversationArchiveService(mem0_client=mem0)

    records = await service.search("苹果", context(), limit=2)

    assert [record.message_id for record in records] == ["m1"]


async def test_archive_rerank_keeps_old_highly_relevant_record_above_recent_weak_record():
    mem0 = FakeMem0Client(
        search_results=[
            {
                "id": "old",
                "memory": "我买的苹果太酸了",
                "score": 0.95,
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": "old",
                    "timestamp": 1000.0,
                },
            },
            {
                "id": "new",
                "memory": "我今天吃了香蕉",
                "score": 0.70,
                "metadata": {
                    "conversation_id": "qq_group:888888",
                    "source_user_id": "123456",
                    "source_nickname": "阿咳",
                    "role": "user",
                    "message_id": "new",
                    "timestamp": 2000.0,
                },
            },
        ]
    )
    service = ConversationArchiveService(
        mem0_client=mem0,
        semantic_weight=0.9,
        recency_weight=0.1,
        time_decay_days=90,
    )

    records = await service.search("苹果", context(), now=2000.0, limit=2)

    assert [record.message_id for record in records] == ["old", "new"]


class IndexedArchive(FakeMem0Client):
    """Isolated Mem0 shape, including promoted role and incremental IDs."""

    def __init__(self, count):
        super().__init__()
        self.rows = {str(i): self.row(i) for i in range(count)}
        self.lookups = []

    @staticmethod
    def row(i):
        return {"id": str(i), "role": "assistant" if i % 2 else "user",
                "memory": f"原话{i}", "user_id": "qq_archive:qq_group:888888",
                "metadata": {"conversation_id": "qq_group:888888", "archive_type": "conversation_message",
                             "source_nickname": "模拟", "message_id": f"old{i}", "timestamp": float(i)}}

    def get_all(self, *, filters, top_k):
        self.get_all_calls.append(filters)
        return {"results": list(self.rows.values())[:top_k]}

    def get(self, point):
        self.lookups.append(point)
        return self.rows.get(point)

    def add(self, messages, *, user_id, metadata, infer):
        key = metadata["message_id"]
        self.rows[key] = {"id": key, "role": messages[0]["role"], "memory": messages[0]["content"],
                          "user_id": user_id, "metadata": metadata}
        return {"results": [{"id": key, "event": "ADD"}]}

    def delete(self, memory_id):
        super().delete(memory_id)
        del self.rows[memory_id]


async def test_archive_100k_retains_old_context_and_indexes_once():
    mem = IndexedArchive(99999)
    service = ConversationArchiveService(mem0_client=mem)
    await service.enqueue_message(message(message_id="latest", timestamp=100000))
    assert not mem.delete_calls and len(mem.rows) == 100000
    mem.search_results = [mem.rows["2"], mem.rows["latest"]]
    for _ in range(2):
        hits = await service.search("查原话", context())
        assert [r.message_id for r in hits] == [
            "old0", "old1", "old2", "old99997", "old99998", "latest"]
        assert hits[1].role == "assistant"
    assert len(mem.lookups) == 12
    await service.enqueue_message(message(message_id="extra", timestamp=100001))
    assert mem.delete_calls == ["0"]
    mem.search_results = [mem.rows["extra"]]
    assert [r.message_id for r in await service.search("追问", context())] == [
        "old99998", "latest", "extra"]
    assert len(mem.get_all_calls) == 1
    restarted = ConversationArchiveService(mem0_client=mem)
    assert await restarted.search("追问", context()) == await service.search("追问", context())


async def test_timeline_matches_full_read_on_disorder_and_hides_current_message():
    mem = IndexedArchive(5)
    service = ConversationArchiveService(mem0_client=mem, max_messages_per_conversation=6)
    await service.enqueue_message(message(message_id="m2", timestamp=3.8))
    await service.enqueue_message(message(message_id="late", timestamp=3.5))
    mem.search_results = [mem.rows["4"]]
    result = await service.search("接着呢", context())
    assert [r.message_id for r in result] == ["old3", "late", "old4"]
    assert mem.delete_calls == ["0"]
    # A failed or mismatched lookup must not pull another conversation into the window.
    mem.rows["late"]["metadata"]["conversation_id"] = "qq_private:888888"
    result = await service.search("接着呢", context())
    assert [r.message_id for r in result] == ["old2", "old3", "old4"]
    assert not service._timelines


async def test_archive_role_on_search_and_missing_receipt_rebuild():
    mem = IndexedArchive(5)
    service = ConversationArchiveService(mem0_client=mem)
    mem.search_results = [mem.rows["3"]]
    hits = await service.search("谁说过", context())
    assert hits[-1].role == "assistant" and hits[-1].is_semantic_hit
    add = mem.add

    def no_receipt(*args, **kwargs):
        add(*args, **kwargs)
        return {}

    mem.add = no_receipt
    await service.enqueue_message(message(message_id="inserted", timestamp=2.5))
    hits = await service.search("谁说过", context())
    assert [r.message_id for r in hits] == ["old2", "inserted", "old3"]
    assert len(mem.get_all_calls) == 2


async def test_archive_rollover_ties_use_storage_id_and_failed_delete_reloads():
    import pytest

    mem = IndexedArchive(3)
    mem.rows["1"]["metadata"].update(timestamp=0, message_id="aaa")
    service = ConversationArchiveService(mem0_client=mem, max_messages_per_conversation=3)
    delete = mem.delete

    def failed(point):
        delete(point)
        raise OSError("lost reply")

    mem.delete = failed
    with pytest.raises(OSError):
        await service.enqueue_message(message(message_id="new"))
    assert mem.delete_calls == ["0"]
    assert not service._timelines
    mem.delete = delete
    await service.enqueue_message(message(message_id="newer"))
    assert mem.delete_calls == ["0", "1"]
    assert len(mem.rows) == 3


async def test_archive_search_waits_for_inflight_storage_write():
    import asyncio
    from threading import Event

    writing = Event()
    finish_write = Event()
    search_called = Event()

    class LocalStore(FakeMem0Client):
        def add(self, *args, **kwargs):
            writing.set()
            assert finish_write.wait(5)
            return super().add(*args, **kwargs)

        def search(self, *args, **kwargs):
            search_called.set()
            assert finish_write.is_set()
            return super().search(*args, **kwargs)

    service = ConversationArchiveService(mem0_client=LocalStore())
    write = asyncio.create_task(service.enqueue_message(message()))
    read = None
    try:
        assert await asyncio.to_thread(writing.wait, 2)
        read = asyncio.create_task(service.search("旧聊天", context()))
        assert not await asyncio.to_thread(search_called.wait, 0.1)
    finally:
        finish_write.set()
        await asyncio.gather(write, *([read] if read is not None else []))
    assert search_called.is_set()


async def test_active_recall_grows_beyond_candidate_window():
    from qq_group_chatter.agent.tools import turn_data
    rows = [dict(id=str(i), memory=f"hit{i}", score=1-i/100,
                 metadata=dict(role="user",timestamp=1000+i,message_id=f"test{i}")) for i in range(45)]
    class Client(FakeMem0Client):
        def search(self, *args, **kw):
            return super().search(*args, **kw)[:kw["top_k"]]
    client = Client(rows, rows)
    tool = ConversationArchiveService(mem0_client=client).recall_tool()
    token = turn_data.set({})
    try:
        offset, found = 0, []
        while offset is not None:
            result = await tool.execute("hit", offset, context=context())
            found.extend(i["text"] for i in result["messages"] if i["matched"])
            offset = result["next_offset"]
        assert sorted(found) == sorted(i["memory"] for i in rows)
        assert [c["top_k"] for c in client.search_calls] == [20, 40, 80]
    finally:
        turn_data.reset(token)
