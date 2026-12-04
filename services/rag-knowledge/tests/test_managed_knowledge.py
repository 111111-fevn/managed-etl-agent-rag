"""Unit & HTTP contract tests for managed multi-tenant knowledge adaptation."""
from fastapi.testclient import TestClient

from knowledge_platform.app import create_app
from knowledge_platform.config import Settings
from knowledge_platform.managed_knowledge.contract import content_digest

TOKEN = "managed-test-token-for-isolated-etl-rag-0123456789"


def _make_client(*, token: str | None = TOKEN) -> TestClient:
    settings = Settings(
        _env_file=None,
        database_url="postgresql://unused:unused@127.0.0.1:5432/unused",
        jwt_secret="test-jwt-secret-at-least-thirty-two-characters-long",
        managed_knowledge_token=token,
        managed_knowledge_storage="memory",
    )
    app = create_app(settings=settings)
    return TestClient(app)


def test_managed_token_auth_fail_closed():
    unconfigured = _make_client(token=None)
    assert unconfigured.get("/api/managed-knowledge/health").status_code == 503

    client = _make_client()
    assert client.get("/api/managed-knowledge/health").status_code == 401
    assert client.get("/api/managed-knowledge/health", headers={"X-Managed-Token": "wrong"}).status_code == 401
    resp = client.get("/api/managed-knowledge/health", headers={"X-Managed-Token": TOKEN})
    assert resp.status_code == 200
    assert resp.json()["storage"] == "memory"


def test_idempotent_upsert_and_stale_child_pruning():
    client = _make_client()
    headers = {"X-Managed-Token": TOKEN}
    content_v1 = "Table ods_orders columns: id BIGINT NOT NULL PRI, amount DECIMAL(12,2), status INT"
    payload = {
        "items": [
            {
                "ref_id": "profile:p1#table:ods_orders",
                "parent_ref_id": "profile:p1",
                "source_kind": "metadata_summary",
                "scope": "project_scoped",
                "tenant_id": "tenant-a",
                "project_id": "proj-1",
                "title": "mysql:crm (source) / ods_orders",
                "content": content_v1,
                "content_sha256": content_digest(content_v1),
            },
            {
                "ref_id": "profile:p1#table:legacy_tmp",
                "parent_ref_id": "profile:p1",
                "source_kind": "metadata_summary",
                "scope": "project_scoped",
                "tenant_id": "tenant-a",
                "project_id": "proj-1",
                "title": "mysql:crm (source) / legacy_tmp",
                "content": "Table legacy_tmp columns: id INT",
            },
        ]
    }
    r1 = client.post("/api/managed-knowledge/upsert", json=payload, headers=headers)
    assert r1.status_code == 200
    assert r1.json()["inserted"] == 2

    # Same digest -> skipped
    r2 = client.post("/api/managed-knowledge/upsert", json=payload, headers=headers)
    assert r2.status_code == 200
    assert r2.json()["skipped"] == 2
    assert r2.json()["updated"] == 0

    # Updated content + drop legacy_tmp under parent profile:p1 -> pruned=1
    content_v2 = content_v1 + ", updated_at_us BIGINT NOT NULL"
    r3 = client.post(
        "/api/managed-knowledge/upsert",
        json={
            "items": [
                {
                    "ref_id": "profile:p1#table:ods_orders",
                    "parent_ref_id": "profile:p1",
                    "source_kind": "metadata_summary",
                    "scope": "project_scoped",
                    "tenant_id": "tenant-a",
                    "project_id": "proj-1",
                    "title": "mysql:crm (source) / ods_orders",
                    "content": content_v2,
                }
            ],
            "prune_parent_refs": ["profile:p1"],
        },
        headers=headers,
    )
    assert r3.status_code == 200
    assert r3.json()["updated"] == 1
    assert r3.json()["pruned"] == 1

    listed = client.get(
        "/api/managed-knowledge/items",
        params={"tenant_id": "tenant-a", "project_id": "proj-1", "include_global": "false"},
        headers=headers,
    )
    assert [row["ref_id"] for row in listed.json()["items"]] == ["profile:p1#table:ods_orders"]


def test_secret_and_scope_redlines_fail_closed():
    client = _make_client()
    headers = {"X-Managed-Token": TOKEN}

    bad_payloads = [
        # Credential in content
        {
            "items": [
                {
                    "ref_id": "doc:bad-secret",
                    "source_kind": "glossary",
                    "scope": "global_readonly",
                    "title": "Leaked",
                    "content": "Connect via mysql://root:supersecret123@10.0.0.1:3306/prod",
                }
            ]
        },
        # Forbidden metadata field (raw samples)
        {
            "items": [
                {
                    "ref_id": "profile:bad-samples",
                    "source_kind": "metadata_summary",
                    "scope": "project_scoped",
                    "tenant_id": "tenant-a",
                    "project_id": "proj-1",
                    "title": "Bad metadata",
                    "content": "Table users",
                    "metadata": {"samples": [{"email": "a@b.com"}]},
                }
            ]
        },
        # Project-only source_kind masquerading as global_readonly
        {
            "items": [
                {
                    "ref_id": "profile:global-cheat",
                    "source_kind": "metadata_summary",
                    "scope": "global_readonly",
                    "title": "Cheat",
                    "content": "Table secret_table",
                }
            ]
        },
        # Digest mismatch
        {
            "items": [
                {
                    "ref_id": "doc:bad-digest",
                    "source_kind": "glossary",
                    "scope": "global_readonly",
                    "title": "Digest",
                    "content": "Valid order status in (2, 3)",
                    "content_sha256": "0" * 64,
                }
            ]
        },
    ]

    for body in bad_payloads:
        resp = client.post("/api/managed-knowledge/upsert", json=body, headers=headers)
        assert resp.status_code == 422


def test_hard_tenant_project_isolation_and_error_code_recall():
    client = _make_client()
    headers = {"X-Managed-Token": TOKEN}

    upsert = client.post(
        "/api/managed-knowledge/upsert",
        json={
            "items": [
                {
                    "ref_id": "profile:a1#table:ods_orders",
                    "source_kind": "metadata_summary",
                    "scope": "project_scoped",
                    "tenant_id": "tenant-a",
                    "project_id": "proj-1",
                    "title": "Project 1 Orders",
                    "content": "Table ods_orders has nullable customer_note mapped to non-null dwd_orders.customer_note",
                },
                {
                    "ref_id": "profile:b1#table:ods_orders",
                    "source_kind": "metadata_summary",
                    "scope": "project_scoped",
                    "tenant_id": "tenant-b",
                    "project_id": "proj-9",
                    "title": "Tenant B Secret Orders",
                    "content": "Tenant B private ods_orders confidential schema",
                },
                {
                    "ref_id": "playbook:gate-errors#nullability",
                    "source_kind": "error_playbook",
                    "scope": "global_readonly",
                    "title": "Gate error nullability diagnostic",
                    "content": "nullability: 可空源列映射到非空目标列缺少 quality.not_null 规则",
                },
                {
                    "ref_id": "playbook:gate-errors#budget_exceeded",
                    "source_kind": "error_playbook",
                    "scope": "global_readonly",
                    "title": "Gate error budget_exceeded diagnostic",
                    "content": "budget_exceeded: 预算超出上限 max_rows<=100000 max_bytes<=268435456",
                },
            ]
        },
        headers=headers,
    )
    assert upsert.status_code == 200

    # Query as tenant-a / proj-1 with error_codes=["nullability"]
    q = client.post(
        "/api/managed-knowledge/query",
        json={
            "tenant_id": "tenant-a",
            "project_id": "proj-1",
            "query": "修复 ods_orders 同步计划的非空门禁失败",
            "exact_terms": ["ods_orders", "customer_note"],
            "error_codes": ["nullability"],
            "top_k": 5,
        },
        headers=headers,
    )
    assert q.status_code == 200
    body = q.json()
    ref_ids = [item["ref_id"] for item in body["items"]]
    assert "profile:b1#table:ods_orders" not in ref_ids
    assert "playbook:gate-errors#nullability" in ref_ids
    assert "profile:a1#table:ods_orders" in ref_ids
    assert body["retrieval_mode"] == "lexical_hybrid"
    assert body["embedding_mode"] == "lexical_hash_fallback"
    assert body["retrieval_ms"] >= 0


def test_empty_prune_parent_refs_does_not_delete_siblings():
    client = _make_client()
    headers = {"X-Managed-Token": TOKEN}
    r1 = client.post(
        "/api/managed-knowledge/upsert",
        json={
            "items": [
                {
                    "ref_id": "connection:c1#table:t1",
                    "parent_ref_id": "connection:c1",
                    "source_kind": "metadata_summary",
                    "scope": "project_scoped",
                    "tenant_id": "tenant-a",
                    "project_id": "proj-1",
                    "title": "Table t1",
                    "content": "Table t1 columns: id BIGINT",
                },
                {
                    "ref_id": "connection:c1#table:t2",
                    "parent_ref_id": "connection:c1",
                    "source_kind": "metadata_summary",
                    "scope": "project_scoped",
                    "tenant_id": "tenant-a",
                    "project_id": "proj-1",
                    "title": "Table t2",
                    "content": "Table t2 columns: id BIGINT",
                },
            ],
            "prune_parent_refs": [],
        },
        headers=headers,
    )
    assert r1.status_code == 200
    assert r1.json()["inserted"] == 2

    # Second batch sends only t3 under same parent with prune_parent_refs=[] -> must NOT delete t1/t2
    r2 = client.post(
        "/api/managed-knowledge/upsert",
        json={
            "items": [
                {
                    "ref_id": "connection:c1#table:t3",
                    "parent_ref_id": "connection:c1",
                    "source_kind": "metadata_summary",
                    "scope": "project_scoped",
                    "tenant_id": "tenant-a",
                    "project_id": "proj-1",
                    "title": "Table t3",
                    "content": "Table t3 columns: id BIGINT",
                }
            ],
            "prune_parent_refs": [],
        },
        headers=headers,
    )
    assert r2.status_code == 200
    assert r2.json()["pruned"] == 0

    listed = client.get(
        "/api/managed-knowledge/items",
        params={"tenant_id": "tenant-a", "project_id": "proj-1", "include_global": "false"},
        headers=headers,
    )
    assert {row["ref_id"] for row in listed.json()["items"]} == {
        "connection:c1#table:t1",
        "connection:c1#table:t2",
        "connection:c1#table:t3",
    }

    # Explicit /prune reconciles active_ref_ids
    prune_resp = client.post(
        "/api/managed-knowledge/prune",
        json={
            "scope": "project_scoped",
            "tenant_id": "tenant-a",
            "project_id": "proj-1",
            "parent_ref_id": "connection:c1",
            "active_ref_ids": ["connection:c1#table:t1", "connection:c1#table:t3"],
        },
        headers=headers,
    )
    assert prune_resp.status_code == 200
    assert prune_resp.json()["pruned"] == 1


def test_empty_env_vars_normalized_to_none_and_idempotency_checks_source_kind():
    settings = Settings(
        database_url="postgresql://unused:unused@127.0.0.1:5432/unused",
        jwt_secret="test-jwt-secret-at-least-thirty-two-characters-long",
        managed_knowledge_token=TOKEN,
        managed_knowledge_storage="memory",
        embedding_base_url="   ",
        embedding_api_key="",
        embedding_model=" ",
        rerank_base_url="",
        rerank_api_key="  ",
    )
    assert settings.embedding_base_url is None
    assert settings.embedding_api_key is None
    assert settings.embedding_model is None
    assert settings.rerank_base_url is None
    assert settings.rerank_api_key is None

    app = create_app(settings=settings)
    client = TestClient(app)
    headers = {"X-Managed-Token": TOKEN}
    base_item = {
        "ref_id": "doc:rule-1",
        "source_kind": "glossary",
        "scope": "global_readonly",
        "title": "Rule 1",
        "content": "Valid order status in (2, 3)",
    }
    assert client.post("/api/managed-knowledge/upsert", json={"items": [base_item]}, headers=headers).json()["inserted"] == 1
    # Changing source_kind with identical title/content must update, not skip
    updated_item = {**base_item, "source_kind": "engine_rule"}
    r2 = client.post("/api/managed-knowledge/upsert", json={"items": [updated_item]}, headers=headers)
    assert r2.status_code == 200
    assert r2.json()["updated"] == 1
    assert r2.json()["skipped"] == 0


def test_empty_pg_bm25_scores_falls_back_to_okapi_bm25_and_savepoint_protects_pgvector(monkeypatch):
    from contextlib import contextmanager
    from knowledge_platform.managed_knowledge.contract import QueryManagedKnowledgeRequest
    from knowledge_platform.managed_knowledge.retrieval import RankInput, StoredChunk, hybrid_rank_chunks
    from knowledge_platform.managed_knowledge.store import PostgresManagedKnowledgeStore

    settings = Settings(
        database_url="postgresql://unused:unused@127.0.0.1:5432/unused",
        jwt_secret="test-jwt-secret-at-least-thirty-two-characters-long",
        managed_knowledge_token=TOKEN,
        managed_knowledge_storage="postgres",
    )
    chunks = [
        StoredChunk(
            id="c1",
            scope="project_scoped",
            tenant_id="tenant-a",
            project_id="proj-1",
            source_kind="glossary",
            ref_id="glossary:gmv",
            parent_ref_id=None,
            title="成交额 GMV 口径",
            content="有效订单成交额仅统计已支付状态 status in (2, 3)",
            content_sha256=content_digest("有效订单成交额仅统计已支付状态 status in (2, 3)"),
            metadata={},
        )
    ]
    hits, meta = hybrid_rank_chunks(
        settings,
        RankInput(
            query="有效订单成交额",
            chunks=chunks,
            top_k=5,
            pg_bm25_scores={},  # empty dict from pg_search must fallback to okapi_bm25
        ),
    )
    assert len(hits) == 1
    assert hits[0].bm25_score > 0.0
    assert "okapi_bm25" in meta["active_routes"]

    # Verify PostgresManagedKnowledgeStore.query wraps pg_search and pgvector in separate savepoints
    savepoints: list[str] = []
    pgvector_called = {"called": False}

    class _FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        @contextmanager
        def transaction(self):
            savepoints.append("enter")
            try:
                yield
            finally:
                savepoints.append("exit")

        def execute(self, sql, params=None):
            if "FROM pg_extension" in sql:
                return _FakeCursor([{"extname": "vector"}, {"extname": "pg_search"}])
            if "paradedb.score" in sql:
                raise RuntimeError("simulated Tantivy syntax error on special chars")
            if "embedding <=>" in sql:
                pgvector_called["called"] = True
                return _FakeCursor([{"id": "c1", "score": 0.92}])
            return _FakeCursor(
                [
                    {
                        "id": "c1",
                        "scope": "project_scoped",
                        "tenant_id": "tenant-a",
                        "project_id": "proj-1",
                        "source_kind": "glossary",
                        "ref_id": "glossary:gmv",
                        "parent_ref_id": None,
                        "title": "成交额 GMV 口径",
                        "content": "有效订单成交额仅统计已支付状态",
                        "content_sha256": content_digest("有效订单成交额仅统计已支付状态"),
                        "metadata": {},
                        "embedding_json": [0.1, 0.2],
                        "embedding_model": "bge-m3",
                        "updated_at": None,
                    }
                ]
            )

    import knowledge_platform.managed_knowledge.store as store_mod

    store = PostgresManagedKnowledgeStore(settings)
    monkeypatch.setattr(store_mod, "connect", lambda _s: _FakeConn())
    monkeypatch.setattr(store.embedder, "embed", lambda texts: ([[0.1, 0.2] for _ in texts], "openai_compatible"))

    res = store.query(
        QueryManagedKnowledgeRequest(
            tenant_id="tenant-a",
            project_id="proj-1",
            query="成交额:(特殊符号)",
            top_k=5,
        )
    )
    assert pgvector_called["called"] is True
    assert savepoints.count("enter") == 2
    assert "pgvector_cosine" in res["active_routes"]
    assert "okapi_bm25" in res["active_routes"]


def test_endpoint_allowlist_token_length_and_metadata_guards():
    from pathlib import Path
    import pytest
    from pydantic import ValidationError
    from knowledge_platform.managed_knowledge.retrieval import _external_rerank, _is_endpoint_allowed
    from knowledge_platform.managed_knowledge.routes import create_managed_app

    # 1. Token length < 32 rejected
    with pytest.raises(ValidationError):
        Settings(
            database_url="postgresql://unused:unused@127.0.0.1:5432/unused",
            jwt_secret="test-jwt-secret-at-least-thirty-two-characters-long",
            managed_knowledge_token="too-short-token",
            managed_knowledge_storage="memory",
        )

    # 2. Empty allowlist is strictly fail-closed for both embedding and external rerank
    empty_allowlist_settings = Settings(
        database_url="postgresql://unused:unused@127.0.0.1:5432/unused",
        jwt_secret="test-jwt-secret-at-least-thirty-two-characters-long",
        managed_knowledge_token=TOKEN,
        managed_knowledge_storage="memory",
        model_endpoint_allowlist="",
        rerank_base_url="http://127.0.0.1:9999",
    )
    assert _is_endpoint_allowed("http://127.0.0.1:18081/v1/embeddings", empty_allowlist_settings) is False
    scores, mode = _external_rerank(empty_allowlist_settings, "test", ["doc1"], top_n=1)
    assert scores is None
    assert mode == "rrf_mmr_allowlist_blocked"

    # 3. Secret in ref_id, parent_ref_id, forbidden metadata keys (dsn/rows/access_token), and oversized metadata
    client = TestClient(create_managed_app(empty_allowlist_settings))
    headers = {"X-Managed-Token": TOKEN}
    bad_items = [
        {
            "ref_id": "doc:sk-1234567890abcdef123456",
            "source_kind": "glossary",
            "scope": "global_readonly",
            "title": "Clean",
            "content": "Safe body",
        },
        {
            "ref_id": "doc:clean-1",
            "parent_ref_id": "parent:AKIAIOSFODNN7EXAMPLE",
            "source_kind": "glossary",
            "scope": "global_readonly",
            "title": "Clean",
            "content": "Safe body",
        },
        {
            "ref_id": "doc:clean-2",
            "source_kind": "glossary",
            "scope": "global_readonly",
            "title": "Clean",
            "content": "Safe body",
            "metadata": {"dsn": "safe-looking-value"},
        },
        {
            "ref_id": "doc:clean-3",
            "source_kind": "glossary",
            "scope": "global_readonly",
            "title": "Clean",
            "content": "Safe body",
            "metadata": {"rows": [{"a": 1}]},
        },
        {
            "ref_id": "doc:clean-4",
            "source_kind": "glossary",
            "scope": "global_readonly",
            "title": "Clean",
            "content": "Safe body",
            "metadata": {"blob": "x" * 9000},
        },
    ]
    for item in bad_items:
        resp = client.post("/api/managed-knowledge/upsert", json={"items": [item]}, headers=headers)
        assert resp.status_code == 422

    # 4. Request body budget middleware enforces 2MiB limit on /api/managed-knowledge/*
    huge_body = b"{" + b" " * (2 * 1024 * 1024 + 64) + b"}"
    oversize_resp = client.post(
        "/api/managed-knowledge/upsert",
        content=huge_body,
        headers={**headers, "Content-Type": "application/json"},
    )
    assert oversize_resp.status_code == 413

    # 5. Dockerfile.web explicitly blocks /api/managed-knowledge/
    dockerfile_web = (Path(__file__).resolve().parents[1] / "Dockerfile.web").read_text(encoding="utf-8")
    assert "location ^~ /api/managed-knowledge/" in dockerfile_web
    assert "return 404;" in dockerfile_web


def test_query_projection_hash_delete_mmr_and_embedding_batching(monkeypatch):
    from knowledge_platform.managed_knowledge.retrieval import (
        EmbeddingClient,
        RankInput,
        ScoredHit,
        StoredChunk,
        _mmr_select,
    )
    from knowledge_platform.managed_knowledge.store import PostgresManagedKnowledgeStore
    import knowledge_platform.managed_knowledge.store as store_mod

    client = _make_client()
    headers = {"X-Managed-Token": TOKEN}
    r = client.post(
        "/api/managed-knowledge/upsert",
        json={
            "items": [
                {
                    "ref_id": "profile:p1#table:ods_orders",
                    "parent_ref_id": "connection:c1",
                    "source_kind": "metadata_summary",
                    "scope": "project_scoped",
                    "tenant_id": "tenant-a",
                    "project_id": "proj-1",
                    "title": "Orders table",
                    "content": "Table ods_orders has order_id BIGINT",
                    "metadata": {"table": "ods_orders"},
                }
            ]
        },
        headers=headers,
    )
    assert r.status_code == 200

    # Default /query omits parent_ref_id, metadata, and score_breakdown
    q1 = client.post(
        "/api/managed-knowledge/query",
        json={"tenant_id": "tenant-a", "project_id": "proj-1", "query": "ods_orders", "top_k": 5},
        headers=headers,
    )
    assert q1.status_code == 200
    hit1 = q1.json()["items"][0]
    assert "parent_ref_id" not in hit1
    assert "metadata" not in hit1
    assert "score_breakdown" not in hit1

    # include_metadata=True restores parent_ref_id, metadata, and score_breakdown
    q2 = client.post(
        "/api/managed-knowledge/query",
        json={
            "tenant_id": "tenant-a",
            "project_id": "proj-1",
            "query": "ods_orders",
            "top_k": 5,
            "include_metadata": True,
        },
        headers=headers,
    )
    hit2 = q2.json()["items"][0]
    assert hit2["parent_ref_id"] == "connection:c1"
    assert hit2["metadata"] == {"table": "ods_orders"}
    assert "score_breakdown" in hit2 and "bm25" in hit2["score_breakdown"]

    # DELETE /items?ref_id=... safely deletes ref_id containing '#'
    d = client.delete(
        "/api/managed-knowledge/items",
        params={
            "ref_id": "profile:p1#table:ods_orders",
            "scope": "project_scoped",
            "tenant_id": "tenant-a",
            "project_id": "proj-1",
        },
        headers=headers,
    )
    assert d.status_code == 200
    assert d.json()["ref_id"] == "profile:p1#table:ods_orders"

    # Negative-score MMR must preserve descending relevance order (no inversion) + mixed dim safety
    c_best = StoredChunk("1", "global_readonly", None, None, "glossary", "r1", None, "A", "order amount gmv", "0" * 64, {}, embedding=(1.0, 0.0))
    c_mid = StoredChunk("2", "global_readonly", None, None, "glossary", "r2", None, "B", "customer note null", "0" * 64, {}, embedding=(1.0, 0.0, 0.0))
    c_low = StoredChunk("3", "global_readonly", None, None, "glossary", "r3", None, "C", "budget rows limit", "0" * 64, {}, embedding=(0.0, 1.0))
    selected = _mmr_select(
        [
            ScoredHit(c_best, -0.2, 0.0, 0.0, 0.0, -0.2, (), ("rerank",)),
            ScoredHit(c_mid, -1.0, 0.0, 0.0, 0.0, -1.0, (), ("rerank",)),
            ScoredHit(c_low, -3.5, 0.0, 0.0, 0.0, -3.5, (), ("rerank",)),
        ],
        top_k=3,
        lam=0.9,
    )
    assert [s.chunk.ref_id for s in selected] == ["r1", "r2", "r3"]

    # EmbeddingClient chunks >8 texts into multiple batches
    emb_settings = Settings(
        database_url="postgresql://unused:unused@127.0.0.1:5432/unused",
        jwt_secret="test-jwt-secret-at-least-thirty-two-characters-long",
        managed_knowledge_token=TOKEN,
        managed_knowledge_storage="memory",
        embedding_base_url="http://127.0.0.1:18081/v1",
        embedding_model="bge-m3",
        model_endpoint_allowlist="http://127.0.0.1:18081/v1/embeddings",
    )
    ec = EmbeddingClient(emb_settings)
    batches = ec._chunk_batches([f"chunk-{i} " + ("x" * 300) for i in range(12)])
    assert len(batches) >= 2
    assert all(len(b) <= 8 for b in batches)

    # PostgresManagedKnowledgeStore.upsert_batch closes read conn BEFORE calling embedder.embed
    events: list[str] = []

    class _OrderConn:
        def __enter__(self):
            events.append("conn_open")
            return self

        def __exit__(self, *args):
            events.append("conn_close")
            return False

        def execute(self, sql, params=None):
            class _Cur:
                rowcount = 0

                def fetchall(self_inner):
                    if "FROM pg_extension" in sql:
                        return [{"extname": "vector"}]
                    if "information_schema.columns" in sql:
                        return [{"?column?": 1}]
                    return []

            if "INSERT INTO managed_knowledge_chunks" in sql:
                assert "%s, %s::vector" in sql
                assert params is not None
                assert params[-3] is None  # embedding_json is NULL when pgvector active
                assert isinstance(params[-2], str) and params[-2].startswith("[")
            return _Cur()

    pg_store = PostgresManagedKnowledgeStore(emb_settings)
    monkeypatch.setattr(store_mod, "connect", lambda _s: _OrderConn())

    def _fake_embed(texts):
        events.append("embed_call")
        return [[0.1, 0.2] for _ in texts], "openai_compatible"

    monkeypatch.setattr(pg_store.embedder, "embed", _fake_embed)
    from knowledge_platform.managed_knowledge.contract import ManagedKnowledgeItemInput

    pg_store.upsert_batch(
        [
            ManagedKnowledgeItemInput(
                ref_id="doc:order-test",
                source_kind="glossary",
                scope="global_readonly",
                title="Order Test",
                content="Verify DB conn released before HTTP embed",
            )
        ]
    )
    assert events == ["conn_open", "conn_close", "embed_call", "conn_open", "conn_close"]


def test_docker_and_nginx_security_configs():
    from pathlib import Path

    rag_root = Path(__file__).resolve().parents[1]
    assert (rag_root / ".dockerignore").is_file()
    df_api = (rag_root / "Dockerfile.api").read_text(encoding="utf-8")
    assert "PIP_TRUSTED_HOST" not in df_api
    assert "USER appuser" in df_api
    assert "exec uvicorn" in df_api
    assert "libgl1" in df_api and "libglib2.0-0" in df_api and "libgomp1" in df_api

    df_web = (rag_root / "Dockerfile.web").read_text(encoding="utf-8")
    assert "client_max_body_size 20m;" in df_web


def test_empty_pg_vector_fallback_long_ids_and_candidate_pool_size(monkeypatch):
    from contextlib import contextmanager
    from knowledge_platform.managed_knowledge.contract import QueryManagedKnowledgeRequest
    from knowledge_platform.managed_knowledge.retrieval import RankInput, StoredChunk, hybrid_rank_chunks
    from knowledge_platform.managed_knowledge.store import PostgresManagedKnowledgeStore
    import knowledge_platform.managed_knowledge.store as store_mod

    # 1. Empty pg_vector_scores={} falls back to Python vector channel (even when real query_vector dim != chunk)
    settings = Settings(
        database_url="postgresql://unused:unused@127.0.0.1:5432/unused",
        jwt_secret="test-jwt-secret-at-least-thirty-two-characters-long",
        managed_knowledge_token=TOKEN,
        managed_knowledge_storage="memory",
    )
    chunk = StoredChunk(
        id="c1",
        scope="project_scoped",
        tenant_id="tenant-a",
        project_id="proj-1",
        source_kind="glossary",
        ref_id="glossary:gmv",
        parent_ref_id=None,
        title="成交额 GMV",
        content="有效订单成交额 GMV 口径 status in (2, 3)",
        content_sha256=content_digest("有效订单成交额 GMV 口径 status in (2, 3)"),
        metadata={},
        embedding=None,  # simulate missing stored vector
    )
    hits, meta = hybrid_rank_chunks(
        settings,
        RankInput(
            query="有效订单成交额 GMV",
            chunks=[chunk],
            top_k=5,
            pg_vector_scores={},  # empty dict must trigger fallback
            query_vector=[0.1, 0.2, 0.3, 0.4],
            embedding_mode="openai_compatible",
        ),
    )
    assert len(hits) == 1
    assert hits[0].vector_score > 0.0
    assert "lexical_hash_vector" in meta["active_routes"]
    assert "pgvector_cosine" not in meta["active_routes"]

    # 2. tenant_id / project_id up to 64 chars accepted consistently on /upsert and GET /items
    client = _make_client()
    headers = {"X-Managed-Token": TOKEN}
    long_tid = "t" * 50
    long_pid = "p" * 50
    up = client.post(
        "/api/managed-knowledge/upsert",
        json={
            "items": [
                {
                    "ref_id": "doc:long-id-test",
                    "source_kind": "glossary",
                    "scope": "project_scoped",
                    "tenant_id": long_tid,
                    "project_id": long_pid,
                    "title": "Long ID",
                    "content": "Supports 64 char tenant and project IDs",
                }
            ]
        },
        headers=headers,
    )
    assert up.status_code == 200
    listed = client.get(
        "/api/managed-knowledge/items",
        params={"tenant_id": long_tid, "project_id": long_pid, "include_global": "false"},
        headers=headers,
    )
    assert listed.status_code == 200
    assert listed.json()["total"] == 1

    # 3. Candidate-ID branch in PostgresManagedKnowledgeStore.query computes true in-scope candidate_pool_size
    class _PoolCur:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

        def fetchone(self):
            return self._rows[0] if self._rows else None

    class _PoolConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        @contextmanager
        def transaction(self):
            yield

        def execute(self, sql, params=None):
            if "FROM pg_extension" in sql:
                return _PoolCur([{"extname": "pg_search"}])
            if "FROM pg_indexes" in sql:
                return _PoolCur([{"?column?": 1}])
            if "paradedb.score" in sql:
                return _PoolCur([{"id": "c1", "score": 3.5}])
            if "SELECT count(*) AS n" in sql:
                return _PoolCur([{"n": 42}])
            return _PoolCur(
                [
                    {
                        "id": "c1",
                        "scope": "project_scoped",
                        "tenant_id": "tenant-a",
                        "project_id": "proj-1",
                        "source_kind": "glossary",
                        "ref_id": "glossary:gmv",
                        "title": "成交额 GMV",
                        "content": "有效订单成交额 GMV",
                        "content_sha256": content_digest("有效订单成交额 GMV"),
                        "embedding_json": None,
                        "embedding_model": "lexical_hash_fallback",
                        "updated_at": None,
                    }
                ]
            )

    pg_store = PostgresManagedKnowledgeStore(settings)
    monkeypatch.setattr(store_mod, "connect", lambda _s: _PoolConn())
    # Default query reports actual fetched candidate count (no wasted full-scope SELECT count(*))
    pg_res = pg_store.query(QueryManagedKnowledgeRequest(tenant_id="tenant-a", project_id="proj-1", query="GMV", top_k=5))
    assert pg_res["candidate_pool_size"] == 1
    assert "scope_total_count" not in pg_res
    # Opt-in include_scope_total=True returns full in-scope total alongside candidate_pool_size
    pg_res_total = pg_store.query(
        QueryManagedKnowledgeRequest(
            tenant_id="tenant-a", project_id="proj-1", query="GMV", top_k=5, include_scope_total=True
        )
    )
    assert pg_res_total["scope_total_count"] == 42


def test_pg_retrieval_escaping_backfill_glossary_conflict_and_request_id(monkeypatch):
    from contextlib import contextmanager
    from typing import Any
    from knowledge_platform.managed_knowledge.contract import (
        ManagedKnowledgeItemInput,
        QueryManagedKnowledgeRequest,
    )
    from knowledge_platform.managed_knowledge.retrieval import (
        StoredChunk,
        _exact_term_scores,
        build_embedding_query_text,
    )
    from knowledge_platform.managed_knowledge.routes import create_managed_app
    from knowledge_platform.managed_knowledge.store import PostgresManagedKnowledgeStore
    import knowledge_platform.managed_knowledge.store as store_mod

    # 1. Manual glossary overwrite of synced metadata_summary is rejected with 409
    client = _make_client()
    headers = {"X-Managed-Token": TOKEN}
    r_sync = client.post(
        "/api/managed-knowledge/upsert",
        json={
            "items": [
                {
                    "ref_id": "profile:p1#table:ods_orders",
                    "parent_ref_id": "connection:c1",
                    "source_kind": "metadata_summary",
                    "scope": "project_scoped",
                    "tenant_id": "tenant-a",
                    "project_id": "proj-1",
                    "title": "Orders",
                    "content": "Table ods_orders columns: id BIGINT",
                }
            ]
        },
        headers=headers,
    )
    assert r_sync.status_code == 200
    r_hijack = client.post(
        "/api/managed-knowledge/upsert",
        json={
            "items": [
                {
                    "ref_id": "profile:p1#table:ods_orders",
                    "parent_ref_id": "manual_glossary",
                    "source_kind": "glossary",
                    "scope": "project_scoped",
                    "tenant_id": "tenant-a",
                    "project_id": "proj-1",
                    "title": "Hijacked",
                    "content": "Manual overwrite",
                    "metadata": {"origin": "fusion_glossary_api"},
                }
            ]
        },
        headers=headers,
    )
    assert r_hijack.status_code == 409
    assert r_hijack.json()["code"] == "managed_source_conflict"

    # 2. Exact term ASCII boundary avoids short-column substring false positives ('id' != 'profile_id')
    c_irrelevant = StoredChunk(
        "1", "project_scoped", "t", "p", "metadata_summary", "profile:p1", None,
        "Valid profile_id schema", "connection_id=c1 valid=true", "0" * 64, {},
    )
    c_real_id = StoredChunk(
        "2", "project_scoped", "t", "p", "metadata_summary", "profile:p2", None,
        "Orders", "Columns:\n- id: BIGINT (NOT NULL)", "0" * 64, {},
    )
    scores, matched = _exact_term_scores(["id"], [], [c_irrelevant, c_real_id])
    assert "1" not in scores
    assert "2" in scores and "id" in matched["2"]

    # 3. build_embedding_query_text caps oversized query + terms <= 1600 chars for TEI
    bounded = build_embedding_query_text("A" * 3500, ["col_" + str(i) for i in range(40)], ["budget_exceeded"])
    assert len(bounded) <= 1600
    assert bounded.startswith("budget_exceeded")

    # 4. Inbound X-Request-ID preserved across create_app and create_managed_app
    settings = Settings(
        database_url="postgresql://unused:unused@127.0.0.1:5432/unused",
        jwt_secret="test-jwt-secret-at-least-thirty-two-characters-long",
        managed_knowledge_token=TOKEN,
        managed_knowledge_storage="memory",
        embedding_base_url="http://127.0.0.1:18081/v1",
        embedding_model="bge-m3",
        model_endpoint_allowlist="http://127.0.0.1:18081/v1/embeddings",
    )
    managed_client = TestClient(create_managed_app(settings))
    rid = "trace-req-123456"
    h_resp = managed_client.get("/api/managed-knowledge/health", headers={**headers, "X-Request-ID": rid})
    assert h_resp.status_code == 200
    assert h_resp.headers["X-Request-ID"] == rid
    full_resp = client.get("/api/managed-knowledge/health", headers={**headers, "X-Request-ID": rid})
    assert full_resp.headers["X-Request-ID"] == rid

    # 5. Postgres query: empty BM25 + non-empty pgvector stays in candidate-ID fetch (no full scan),
    #    escapes LIKE '_', prioritizes error_codes, reads embedding_vec for MMR, caches extension flags,
    #    and health() avoids SELECT count(*)
    executed_sqls: list[tuple[str, Any]] = []

    class _AuditCur:
        def __init__(self, rows, rowcount=0):
            self._rows = rows
            self.rowcount = rowcount

        def fetchall(self):
            return self._rows

        def fetchone(self):
            return self._rows[0] if self._rows else None

    class _AuditConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        @contextmanager
        def transaction(self):
            yield

        def execute(self, sql, params=None):
            executed_sqls.append((sql, params))
            if "FROM pg_extension" in sql:
                return _AuditCur([{"extname": "vector"}, {"extname": "pg_search"}])
            if "information_schema.columns" in sql or "FROM pg_indexes" in sql:
                return _AuditCur([{"?column?": 1}])
            if "paradedb.score" in sql:
                return _AuditCur([])  # empty BM25 (succeeded with 0 hits)
            if "embedding <=>" in sql:
                return _AuditCur([{"id": "c-vec", "score": 0.91}])
            if "ref_id = ANY" in sql:
                return _AuditCur([{"id": "c-err"}])
            if "ILIKE ANY" in sql:
                return _AuditCur([])
            if "SELECT 1 FROM managed_knowledge_chunks LIMIT 1" in sql:
                return _AuditCur([{"?column?": 1}])
            if "FROM pg_class" in sql:
                return _AuditCur([{"n": 120}])
            if "WHERE embedding_model LIKE" in sql:
                return _AuditCur([{"id": "c-deg", "title": "Degraded", "content": "Needs vector", "content_sha256": "a" * 64}])
            if "UPDATE managed_knowledge_chunks" in sql:
                return _AuditCur([], rowcount=1)
            return _AuditCur(
                [
                    {
                        "id": "c-vec",
                        "scope": "project_scoped",
                        "tenant_id": "tenant-a",
                        "project_id": "proj-1",
                        "source_kind": "metadata_summary",
                        "ref_id": "profile:p1#table:ods_orders",
                        "title": "Orders",
                        "content": "Table ods_orders",
                        "content_sha256": content_digest("Table ods_orders"),
                        "embedding_vec": "[0.6,0.8]",
                        "embedding_json": None,
                        "embedding_model": "bge-m3",
                        "updated_at": None,
                    },
                    {
                        "id": "c-err",
                        "scope": "global_readonly",
                        "tenant_id": "",
                        "project_id": "",
                        "source_kind": "error_playbook",
                        "ref_id": "playbook:gate-errors#unknown_field",
                        "title": "门禁错误码排障：unknown_field",
                        "content": "unknown_field: 字段不存在",
                        "content_sha256": content_digest("unknown_field: 字段不存在"),
                        "embedding_vec": "[0.8,0.6]",
                        "embedding_json": None,
                        "embedding_model": "bge-m3",
                        "updated_at": None,
                    },
                ]
            )

    pg_store = PostgresManagedKnowledgeStore(settings)
    monkeypatch.setattr(store_mod, "connect", lambda _s: _AuditConn())
    monkeypatch.setattr(pg_store.embedder, "embed", lambda texts: ([[0.6, 0.8] for _ in texts], "openai_compatible"))

    res1 = pg_store.query(
        QueryManagedKnowledgeRequest(
            tenant_id="tenant-a",
            project_id="proj-1",
            query="字段错误",
            exact_terms=["ods_orders"],
            error_codes=["unknown_field"],
            top_k=5,
        )
    )
    assert any(it["ref_id"] == "playbook:gate-errors#unknown_field" for it in res1["items"])
    # Verify candidate-ID fetch used (no fallback full-scope ORDER BY updated_at scan)
    assert any("AND id = ANY(%s)" in sql for sql, _ in executed_sqls)
    assert not any("ORDER BY updated_at DESC" in sql for sql, _ in executed_sqls)
    # Verify native embedding column selected and LIKE '_' escaped with ESCAPE '\'
    assert any("embedding::text AS embedding_vec" in sql for sql, _ in executed_sqls)
    ilike_calls = [(sql, params) for sql, params in executed_sqls if "ILIKE ANY" in sql]
    assert ilike_calls and all("ESCAPE '\\'" in sql for sql, _ in ilike_calls)
    all_ilike_patterns = [
        pat for _, params in ilike_calls for p in (params or []) if isinstance(p, list) for pat in p
    ]
    assert "%unknown\\_field%" in all_ilike_patterns
    assert "%ods\\_orders%" in all_ilike_patterns

    # Extension flags are cached on 2nd query (pg_extension queried only once!)
    pg_store.query(QueryManagedKnowledgeRequest(tenant_id="tenant-a", project_id="proj-1", query="字段错误", top_k=5))
    ext_queries = [sql for sql, _ in executed_sqls if "FROM pg_extension" in sql]
    assert len(ext_queries) == 1

    # health() never runs full-table SELECT count(*)
    h_pg = pg_store.health()
    assert h_pg["status"] == "ok" and h_pg["item_count_estimate"] == 120
    assert not any("SELECT count(*)" in sql for sql, _ in executed_sqls)

    # backfill_degraded_embeddings upgrades lexical_hash_fallback rows once TEI recovers
    assert pg_store.backfill_degraded_embeddings(limit=10) == 1
    assert any("UPDATE managed_knowledge_chunks" in sql for sql, _ in executed_sqls)


import os
import pytest


@pytest.mark.postgres
@pytest.mark.skipif(not os.environ.get("TEST_MANAGED_POSTGRES_URL"), reason="TEST_MANAGED_POSTGRES_URL not configured")
def test_postgres_live_integration_isolation_and_special_char_query():
    from knowledge_platform.db import migrate
    from knowledge_platform.managed_knowledge.contract import ManagedKnowledgeItemInput, QueryManagedKnowledgeRequest
    from knowledge_platform.managed_knowledge.store import PostgresManagedKnowledgeStore

    settings = Settings(
        database_url=os.environ["TEST_MANAGED_POSTGRES_URL"],
        jwt_secret="test-jwt-secret-at-least-thirty-two-characters-long",
        managed_knowledge_token=TOKEN,
        managed_knowledge_storage="postgres",
    )
    migrate(settings)
    store = PostgresManagedKnowledgeStore(settings)
    store.upsert_batch(
        [
            ManagedKnowledgeItemInput(
                ref_id="pgtest:orders:a1",
                parent_ref_id="connection:pg-test-a1",
                source_kind="metadata_summary",
                scope="project_scoped",
                tenant_id="tenant-pg-a",
                project_id="proj-pg-1",
                title="订单表 ods_orders",
                content="Table ods_orders has order_id BIGINT and customer_note VARCHAR",
            ),
            ManagedKnowledgeItemInput(
                ref_id="pgtest:orders:a2-other-proj",
                parent_ref_id="connection:pg-test-a2",
                source_kind="metadata_summary",
                scope="project_scoped",
                tenant_id="tenant-pg-a",
                project_id="proj-pg-2",
                title="同租户异项目 ods_orders",
                content="Table ods_orders confidential project 2 schema",
            ),
            ManagedKnowledgeItemInput(
                ref_id="pgtest:orders:b1-other-tenant",
                parent_ref_id="connection:pg-test-b1",
                source_kind="metadata_summary",
                scope="project_scoped",
                tenant_id="tenant-pg-b",
                project_id="proj-pg-1",
                title="异租户同名项目 ods_orders",
                content="Table ods_orders confidential tenant B schema",
            ),
            ManagedKnowledgeItemInput(
                ref_id="playbook:gate-errors#nullability",
                parent_ref_id="playbook:gate-errors:diagnostics",
                source_kind="error_playbook",
                scope="global_readonly",
                title="门禁错误码排障：nullability",
                content="nullability: 可空源列映射到非空目标列缺少 quality.not_null 规则 ods_orders",
            ),
        ],
    )
    res = store.query(
        QueryManagedKnowledgeRequest(
            tenant_id="tenant-pg-a",
            project_id="proj-pg-1",
            query="订单表:(特殊符号) ods_orders",
            exact_terms=["ods_orders"],
            error_codes=["nullability"],
            top_k=10,
        )
    )
    returned_ids = {item["ref_id"] for item in res["items"]}
    assert "pgtest:orders:a1" in returned_ids
    assert "playbook:gate-errors#nullability" in returned_ids
    assert "pgtest:orders:a2-other-proj" not in returned_ids
    assert "pgtest:orders:b1-other-tenant" not in returned_ids
