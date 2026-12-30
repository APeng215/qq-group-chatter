"""Process-local Chinese BM25 index for the two local Mem0 Qdrant stores."""

import logging
import math
import re
import sqlite3
import threading
import unicodedata
from time import perf_counter

_LOG = logging.getLogger(__name__)


def terms(text):
    normalized = unicodedata.normalize("NFKC", text).casefold()
    for word in re.findall(r"[㐀-鿿]+|[a-z0-9]+(?:[._-][a-z0-9]+)*|[^\W_]", normalized):
        if "㐀" <= word[0] <= "鿿":
            if len(word) == 1:
                yield word
            for i in range(len(word) - 1):
                yield word[i : i + 2]
        else:
            yield word
            if not word.isalnum():
                yield from re.split(r"[._-]", word)


class HybridStore:
    """Keep Qdrant authoritative. Rebuild on restart, never write the index to disk."""

    def __init__(self, store):
        self._store = store
        self._archive = {}
        self._rules = {}
        self._lock = threading.RLock()
        self._db = sqlite3.connect(
            ":memory:", check_same_thread=False, isolation_level=None
        )
        self._db.execute("CREATE TABLE docs(id PRIMARY KEY, owner, cid, kind)")
        self._db.execute("CREATE VIRTUAL TABLE idx USING fts5(body)")
        start = perf_counter()
        cursor = None
        count = 0
        self._db.execute("BEGIN")
        while True:
            rows, cursor = store.client.scroll(
                store.collection_name,
                offset=cursor,
                limit=4096,
                with_vectors=False,
                with_payload=["user_id", "conversation_id", "archive_type", "data",
                              "kind", "scope", "expiration_date"],
            )
            for row in rows:
                self._put(row.id, row.payload or {})
            count += len(rows)
            if cursor is None:
                break
        self._db.commit()
        # Skip the optional English sparse encoder and Mem0's second keyword boost.
        store._bm25_encoder = False
        _LOG.info(
            "bm25_ready documents=%d elapsed_ms=%.1f",
            count,
            (perf_counter() - start) * 1000,
        )

    def __getattr__(self, name):
        return getattr(self._store, name)

    def _remove(self, key):
        row = self._db.execute(
            "DELETE FROM docs WHERE id=? RETURNING rowid,owner,cid,kind", (key,)
        ).fetchone()
        if row:
            self._db.execute("DELETE FROM idx WHERE rowid=?", (row[0],))
            self._archive.get(row[1:], {}).pop(key, None)
            self._rules.get(row[1:3], {}).pop(key, None)

    def _put(self, key, payload):
        if payload.get("archive_type") == "conversation_message":
            scope = (
                payload.get("user_id"),
                payload.get("conversation_id"),
                payload["archive_type"],
            )
            self._archive.setdefault(scope, {})[key] = None
        elif (payload.get("kind") == "conversation_rule" and payload.get("scope") == "conversation"
              and isinstance(payload.get("data"), str)):
            owner = (payload.get("user_id"), payload.get("conversation_id"))
            self._rules.setdefault(owner, {})[key] = {
                "data": payload["data"], "expiration_date": payload.get("expiration_date")
            }
        row = self._db.execute(
            "INSERT INTO docs VALUES(?,?,?,?)",
            (
                key,
                payload.get("user_id"),
                payload.get("conversation_id"),
                payload.get("archive_type"),
            ),
        )
        self._db.execute(
            "INSERT INTO idx(rowid,body) VALUES(?,?)",
            (row.lastrowid, " ".join(terms(payload.get("data") or ""))),
        )

    def insert(self, vectors, payloads=None, ids=None):
        with self._lock:
            result = self._store.insert(vectors, payloads=payloads, ids=ids)
            for key, payload in zip(
                ids if ids is not None else range(len(vectors)), payloads or ()
            ):
                self._remove(key)
                self._put(key, payload)
            return result

    def update(self, vector_id, vector=None, payload=None):
        with self._lock:
            result = self._store.update(vector_id, vector=vector, payload=payload)
            if (
                vector is not None
                or payload
                and payload.keys()
                & {"data", "user_id", "conversation_id", "archive_type", "kind", "scope", "expiration_date"}
            ):
                self._remove(vector_id)
                point = self._store.get(vector_id)
                if point:
                    self._put(vector_id, point.payload)
            return result

    def delete(self, vector_id):
        with self._lock:
            result = self._store.delete(vector_id)
            self._remove(vector_id)
            return result

    def conversation_rules(self, owner, cid):
        """Read the same live group rules even when the topic has no semantic overlap."""
        from mem0.memory.main import _payload_is_expired

        with self._lock:
            rules = tuple(self._rules.get((owner, cid), {}).values())
        return tuple(item["data"] for item in rules if not _payload_is_expired(item))

    def keyword_search(self, query, top_k=5, filters=None):
        return None  # Already fused in search, including hits outside the dense pool.

    def _matches(self, query, filters, limit):
        tokens = dict.fromkeys(terms(query))
        if not tokens:
            return {}
        match = " OR ".join(f'"{token}"' for token in tokens)
        sql = "SELECT id, -rank FROM idx JOIN docs ON docs.rowid=idx.rowid WHERE idx MATCH ?"
        args = [match]
        for field, col in (
            ("user_id", "owner"),
            ("conversation_id", "cid"),
            ("archive_type", "kind"),
        ):
            value = filters.get(field)
            if isinstance(value, str) and value != "*":
                sql += f" AND {col}=?"
                args.append(value)
        return dict(self._db.execute(sql + " ORDER BY rank LIMIT ?", (*args, limit)))

    def _archive_dense(self, direction, top_k, filters):
        """Use the local cosine matrix directly only for the exact archive scope.

        No duplicate vector cache. If the local layout changes or a point fails
        validation, defer to the public Qdrant search. Caller holds the write lock.
        """
        import numpy as np
        from qdrant_client.local.payload_filters import check_filter
        from qdrant_client.models import Distance, ScoredPoint

        fields = ("user_id", "conversation_id", "archive_type")
        if (
            not filters
            or set(filters) != set(fields)
            or not all(isinstance(filters[k], str) for k in fields)
        ):
            return None
        keys = self._archive.get(tuple(filters[k] for k in fields))
        if not keys:
            return None
        try:
            local = self.client._client.collections[self.collection_name]
            if local.vectors_config[""].distance != Distance.COSINE:
                return None
            indices = np.fromiter(
                map(local.ids.__getitem__, keys), dtype=np.intp, count=len(keys)
            )
            if (
                local.deleted[indices].any()
                or local.deleted_per_vector[""][indices].any()
            ):
                return None
            # Qdrant local normalizes cosine vectors on insertion.
            scores = np.einsum("ij,j->i", local.vectors[""], direction)[indices]
            count = min(top_k, len(keys))
            best = np.argpartition(-scores, count - 1)[:count]
            selected = {local.ids_inv[indices[i]]: float(scores[i]) for i in best}
            if not selected.keys() <= keys.keys():
                return None
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            return None
        rows = self.client.retrieve(
            self.collection_name, ids=list(selected), with_payload=True
        )
        predicate = self._store._create_filter(filters)
        if len(rows) != count or not all(
            check_filter(predicate, r.payload, r.id, {"": True}) for r in rows
        ):
            return None
        return sorted(
            [
                ScoredPoint(id=r.id, version=0, payload=r.payload, score=selected[r.id])
                for r in rows
            ],
            key=lambda hit: hit.score,
            reverse=True,
        )

    def search(self, query, vectors, top_k=5, filters=None):
        import numpy as np
        from qdrant_client.local.payload_filters import check_filter
        from qdrant_client.models import ScoredPoint

        direction = np.asarray(vectors, dtype=np.float32)
        direction = direction / max(float(np.linalg.norm(direction)), 1e-12)
        with self._lock:
            dense = self._archive_dense(direction, top_k, filters)
            if dense is None:
                dense = self._store.search(
                    query=query, vectors=vectors, top_k=top_k, filters=filters
                )
            if not query or not filters:
                return dense
            scores = self._matches(query, filters, top_k)
            if not scores:
                return dense
            missing = scores.keys() - {hit.id for hit in dense}
            extra = (
                self.client.retrieve(
                    self.collection_name,
                    ids=list(missing),
                    with_vectors=[""],
                    with_payload=True,
                )
                if missing
                else []
            )
        # SQL narrows the candidate pool only. Apply the full original Qdrant predicate.
        predicate = self._store._create_filter(filters)
        if predicate is None:
            return dense
        hits = list(dense)
        for point in extra:
            if not check_filter(predicate, point.payload, point.id, {"": True}):
                continue
            vec = point.vector[""] if isinstance(point.vector, dict) else point.vector
            hits.append(
                ScoredPoint(
                    id=point.id,
                    version=0,
                    payload=point.payload,
                    score=float(np.dot(direction, vec)),
                )
            )
        identifiers = {
            t for t in terms(query) if len(t) >= 4 and any(c.isdigit() for c in t)
        }
        for hit in hits:
            # Saturating bonus keeps the original cosine scale and weak common terms near zero.
            weight = 1 - math.exp(-scores.get(hit.id, 0) / 2.5)
            if (
                identifiers
                and hit.id in scores
                and identifiers.intersection(terms(hit.payload.get("data", "")))
            ):
                weight = max(weight, 0.9)
            hit.score += (1 - hit.score) * 0.6 * weight
        return sorted(hits, key=lambda hit: hit.score, reverse=True)[:top_k]
