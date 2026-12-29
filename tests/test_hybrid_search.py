from uuid import uuid4

import pytest
from mem0.vector_stores.qdrant import Qdrant
from qdrant_client import QdrantClient

from qq_group_chatter.services.hybrid_search import HybridStore, terms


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
