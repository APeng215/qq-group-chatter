from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from mem0.vector_stores.qdrant import Qdrant
from qdrant_client import QdrantClient

from qq_group_chatter.models import (
    build_group_conversation_context,
    build_private_conversation_context,
    conversation_memory_id,
)
from qq_group_chatter.services.hybrid_search import HybridStore, terms
from qq_group_chatter.services.long_term_memory import LongTermMemoryService


@pytest.fixture
def store():
    client = QdrantClient(":memory:")
    raw = Qdrant("isolated", 2, client=client)
    raw._bm25_encoder = False
    try:
        yield raw
    finally:
        client.close()


def put(store, text, owner="a", group="here", vec=None):
    key = str(uuid4())
    store.insert(
        [vec or [0.8, 0.6]],
        [{"data": text, "user_id": owner, "conversation_id": group}],
        [key],
    )
    return key


def test_existing_and_new_candidates_and_scope(store):
    for i in range(30):
        put(store, f"游戏讨论{i}")
    key = put(store, "飞燕联赛密令 ZK-39581", vec=[0.6, 0.8])
    hybrid = HybridStore(store)
    put(hybrid, "飞燕联赛密令 ZK-39581", "b", vec=[1.0, 0.0])
    put(hybrid, "飞燕联赛密令 ZK-39581", group="there", vec=[1.0, 0.0])
    filters = {"user_id": "a", "conversation_id": "here"}

    def find(query):
        return hybrid.search(query, [1.0, 0.0], 3, filters)

    assert key not in {x.id for x in store.search("飞燕联赛", [1.0, 0.0], 3, filters)}
    assert find("飞燕联赛那个zk-39581")[0].id == key
    assert find("39581")[0].id == key
    assert all(
        x.payload["user_id"] == "a" and x.payload["conversation_id"] == "here"
        for x in find("飞燕联赛")
    )
    assert find("?!")[0].score == pytest.approx(0.8)
    hybrid.update(key, payload={"data": "改成彩虹队了"})
    assert find("彩虹队")[0].id == key
    assert key not in hybrid._matches("飞燕", filters, 3)
    hybrid.delete(key)
    assert key not in hybrid._matches("彩虹队", filters, 3)
    assert key not in {x.id for x in find("彩虹队")}


def test_filters_are_rechecked(store):
    h = HybridStore(store)
    put(h, "星空地图", vec=[1.0, 0.0])
    assert h.search("星空", [1.0, 0.0], 3, {"user_id": "a", "role": "assistant"}) == []


def put_rule(store, text, **fields):
    key = str(uuid4())
    payload = dict(
        data=text, user_id="a", conversation_id="here",
        kind="conversation_rule", scope="conversation",
    )
    store.insert([[0.8, 0.6]], [payload | fields], [key])
    return key


def test_conversation_rules_are_scoped_and_active_after_rebuild(store):
    put_rule(store, "出发前打招呼")
    put_rule(store, "返程时报平安", expiration_date="2999-01-01")
    put_rule(store, "已过期", expiration_date="2000-01-01")
    put_rule(store, "其他所有者", user_id="b")
    put_rule(store, "其他会话", conversation_id="there")
    put_rule(store, "个人约定", scope="user")
    put_rule(store, "普通偏好", kind="preference")
    put_rule(store, "历史原话", archive_type="conversation_message")
    hybrid = HybridStore(store)
    rules = hybrid.conversation_rules("a", "here")
    assert isinstance(rules, tuple)
    assert sorted(rules) == sorted(["出发前打招呼", "返程时报平安"])
    assert hybrid.conversation_rules("b", "here") == ("其他所有者",)
    assert hybrid.conversation_rules("a", "there") == ("其他会话",)
    assert hybrid.conversation_rules("b", "there") == ()


def test_conversation_rules_follow_edits_and_deletion(store):
    hybrid = HybridStore(store)
    key = put_rule(hybrid, "旧约定")
    snapshot = hybrid.conversation_rules("a", "here")
    assert snapshot == ("旧约定",)
    hybrid.update(key, payload={"data": "新约定"})
    assert hybrid.conversation_rules("a", "here") == ("新约定",)
    assert snapshot == ("旧约定",)
    for field, disabled, restored in [
        ("kind", "preference", "conversation_rule"),
        ("scope", "user", "conversation"),
        ("expiration_date", "2000-01-01", None),
        ("user_id", "b", "a"),
        ("conversation_id", "there", "here"),
    ]:
        hybrid.update(key, payload={field: disabled})
        assert hybrid.conversation_rules("a", "here") == ()
        hybrid.update(key, payload={field: restored})
        assert hybrid.conversation_rules("a", "here") == ("新约定",)
    assert hybrid.conversation_rules("b", "here") == ()
    assert hybrid.conversation_rules("a", "there") == ()
    assert HybridStore(store).conversation_rules("a", "here") == ("新约定",)
    hybrid.delete(key)
    assert hybrid.conversation_rules("a", "here") == ()
    assert HybridStore(store).conversation_rules("a", "here") == ()


async def test_extra_rules_are_group_only_and_outside_normal_recall(store, monkeypatch):
    fields = dict(user_id="42", message_id="m", nickname="小林", timestamp=1700000000)
    group = build_group_conversation_context(group_id="7", **fields)
    private = build_private_conversation_context(**fields)
    hybrid = HybridStore(store)
    rule = "出发前先招呼一声"
    put_rule(
        hybrid, rule, user_id=conversation_memory_id(group),
        conversation_id=group.conversation_id,
    )
    lookup = Mock(wraps=hybrid.conversation_rules)
    monkeypatch.setattr(hybrid, "conversation_rules", lookup)

    def recall(query, *, filters, top_k):
        if filters["user_id"] == conversation_memory_id(group):
            return [{"id": "regular", "memory": "周日一起露营"}]
        return []

    mem0 = SimpleNamespace(vector_store=hybrid, search=recall)
    service = LongTermMemoryService(mem0_client=mem0, planner=None, top_k=1)
    bundle = await service.search("哪天露营？", group)
    lookup.assert_called_once_with(conversation_memory_id(group), group.conversation_id)
    assert bundle.conversation_rules == (rule,)
    prompt = bundle.as_prompt_section(group)
    assert "周日一起露营" in prompt and rule not in prompt
    lookup.reset_mock()
    assert (await service.search("哪天露营？", private)).conversation_rules == ()
    lookup.assert_not_called()
    lookup.side_effect = RuntimeError("unavailable")
    degraded = await service.search("哪天露营？", group)
    assert degraded.conversation_rules == ()
    assert degraded.as_prompt_section(group) == prompt


def test_chinese_and_identifiers():
    assert list(terms("青苹果 ＸＹ-３２")) == ["青苹", "苹果", "xy-32", "xy", "32"]


def test_archive_cosine_matches_qdrant_after_changes_and_restart(store):
    import numpy as np

    rng = np.random.default_rng(21)
    filters = {
        "user_id": "qq_archive:test",
        "conversation_id": "test",
        "archive_type": "conversation_message",
    }
    keys = [str(uuid4()) for _ in range(100)]
    store.insert(
        rng.normal(size=(100, 2)).tolist(),
        [dict(filters, data="今晚打游戏") for _ in keys],
        keys,
    )
    h = HybridStore(store)
    h.delete(keys[2])
    h.update(keys[5], vector=[0.99, 0.02], payload=dict(filters, data="修改"))
    h.insert(
        [[1.0, 0.0]],
        [dict(filters, conversation_id="other", data="修改")],
        [str(uuid4())],
    )
    for current in [h, HybridStore(store)]:
        assert current._archive_dense(np.asarray([1.0, 0.0]), 20, filters) is not None
        expected = store.search("无关", [1.0, 0.0], 20, filters)
        got = current.search("无关", [1.0, 0.0], 20, filters)
        assert [x.id for x in got] == [x.id for x in expected]
        assert [x.score for x in got] == pytest.approx(
            [x.score for x in expected], abs=1e-6
        )
