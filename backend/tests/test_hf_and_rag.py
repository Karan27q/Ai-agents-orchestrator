import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest


def _register_and_login(client, email: str, password: str, org_name: str):
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "organization_name": org_name},
    )
    assert reg.status_code == 200, reg.text
    login = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200, login.text
    return reg.json(), login.json()


def test_hf_client_query_prefix_and_document_raw(monkeypatch):
    import hf_client

    captured = []

    class FakeResponse:
        is_success = True
        status_code = 200

        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        def post(self, url, headers=None, json=None):
            captured.append((url, headers, json))
            inputs = json["input"]
            # Return reversed index order to verify sorting by index
            data = [
                {"index": idx, "embedding": [float(idx + 1)] * hf_client.EMBED_DIM}
                for idx in reversed(range(len(inputs)))
            ]
            return FakeResponse({"data": data})

    monkeypatch.setenv("HF_TOKEN", "hf_test_token")
    monkeypatch.setattr(hf_client, "_get_client", lambda: FakeClient())

    doc_vecs = hf_client.embed_texts(["doc alpha", "doc beta"], is_query=False)
    assert len(doc_vecs) == 2
    assert doc_vecs[0][0] == 1.0
    assert doc_vecs[1][0] == 2.0
    assert captured[0][0] == "https://router.huggingface.co/v1/embeddings"
    assert captured[0][1]["Authorization"] == "Bearer hf_test_token"
    assert captured[0][2]["model"] == "BAAI/bge-base-en-v1.5"
    assert captured[0][2]["input"] == ["doc alpha", "doc beta"]

    query_vecs = hf_client.embed_texts(["what is alpha?"], is_query=True)
    assert len(query_vecs) == 1
    assert captured[1][2]["input"] == [
        "Represent this sentence for searching relevant passages: what is alpha?"
    ]


def test_hf_client_fails_loudly_on_errors(monkeypatch):
    import hf_client

    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.delenv("HUGGINGFACE_API_KEY", raising=False)
    monkeypatch.delenv("HF_API_KEY", raising=False)

    with pytest.raises(hf_client.HFEmbeddingError, match="HF_TOKEN"):
        hf_client.embed_texts(["hello"])

    monkeypatch.setenv("HF_TOKEN", "hf_test_token")

    class ErrorResponse:
        is_success = False
        status_code = 502
        text = "Bad Gateway"

        def json(self):
            return {"error": {"message": "Upstream model loading"}}

    class ErrorClient:
        def post(self, url, headers=None, json=None):
            return ErrorResponse()

    monkeypatch.setattr(hf_client, "_get_client", lambda: ErrorClient())
    with pytest.raises(hf_client.HFEmbeddingError, match="502"):
        hf_client.embed_texts(["hello"])

    # Wrong dimensionality must fail loudly instead of corrupting DB
    class BadDimResponse:
        is_success = True
        status_code = 200

        def json(self):
            return {"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}]}

    class BadDimClient:
        def post(self, url, headers=None, json=None):
            return BadDimResponse()

    monkeypatch.setattr(hf_client, "_get_client", lambda: BadDimClient())
    with pytest.raises(hf_client.HFEmbeddingError, match="dimension mismatch"):
        hf_client.embed_texts(["hello"])


def test_embeddings_provider_switching_and_loud_prod_error(monkeypatch):
    import embeddings
    import hf_client
    import models

    assert models.EMBED_DIM == embeddings.EMBED_DIM == 768

    seen_calls = []

    def fake_hf_embed(texts, is_query=False, **kwargs):
        seen_calls.append((texts, is_query))
        return [[0.25] * embeddings.EMBED_DIM for _ in texts]

    monkeypatch.setenv("EMBED_PROVIDER", "hf")
    monkeypatch.setenv("HF_TOKEN", "hf_test_token")
    monkeypatch.setattr(hf_client, "embed_texts", fake_hf_embed)

    q_vec = embeddings.get_embedding("search query")
    assert len(q_vec) == embeddings.EMBED_DIM
    assert seen_calls[-1] == (["search query"], True)

    d_vecs = embeddings.get_embeddings_batch(["chunk text"], task_type="RETRIEVAL_DOCUMENT")
    assert len(d_vecs) == 1
    assert seen_calls[-1] == (["chunk text"], False)

    # In production with no HF_TOKEN and ALLOW_MOCK_EMBEDDINGS unset, fail loudly
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.delenv("ALLOW_MOCK_EMBEDDINGS", raising=False)
    monkeypatch.setenv("ENV", "production")
    with pytest.raises(RuntimeError, match="HF_TOKEN"):
        embeddings.get_embeddings_batch(["chunk text"])


def test_retrieve_context_tenant_isolation_and_empty_org_fast_path(client, monkeypatch):
    import database
    import embeddings
    import models
    import vector_store

    _, tok_a = _register_and_login(client, "rag_a@example.com", "StrongPass123!", "RAG Org A")
    _, tok_b = _register_and_login(client, "rag_b@example.com", "StrongPass123!", "RAG Org B")
    org_a = tok_a["organization_id"]
    org_b = tok_b["organization_id"]

    with database.SessionLocal() as db:
        doc_a = models.Document(
            owner_id=1,
            organization_id=org_a,
            file_name="alpha_runbook.md",
            file_path="alpha_runbook.md",
            file_type="text/markdown",
            embedding_status="completed",
        )
        db.add(doc_a)
        db.commit()
        db.refresh(doc_a)

        vector_store.store_chunks_batch(
            db,
            doc_a.id,
            ["Alpha deployment uses Supabase session pooler on port 5432."],
            organization_id=org_a,
        )

        # Org A retrieves its own chunk with filename and similarity
        contexts_a = vector_store.retrieve_context(db, "Supabase session pooler", org_a, k=5)
        assert len(contexts_a) == 1
        assert contexts_a[0]["file_name"] == "alpha_runbook.md"
        assert "Supabase session pooler" in contexts_a[0]["chunk_text"]
        assert isinstance(contexts_a[0]["similarity"], float)

        # Org B has no chunks -> returns [] WITHOUT even calling embedding API
        monkeypatch.setattr(
            embeddings,
            "get_embedding",
            lambda _: (_ for _ in ()).throw(AssertionError("Should not embed when org has no chunks")),
        )
        assert vector_store.retrieve_context(db, "Supabase session pooler", org_b, k=5) == []
        assert vector_store.retrieve_context(db, "Supabase session pooler", None, k=5) == []


def test_workflow_llm_node_rag_and_sources(client, monkeypatch):
    import database
    import llm_fallback
    import models
    import vector_store
    from workflow_engine import WorkflowExecutionEngine

    _, tok_a = _register_and_login(client, "wf_rag_a@example.com", "StrongPass123!", "WF RAG A")
    _, tok_b = _register_and_login(client, "wf_rag_b@example.com", "StrongPass123!", "WF RAG B")
    org_a = tok_a["organization_id"]
    org_b = tok_b["organization_id"]

    captured_calls = []

    def fake_generate(prompt, system_instruction="", **kwargs):
        captured_calls.append({"prompt": prompt, "system_instruction": system_instruction})
        return "Grounded answer [Source 1]", "gemini", "gemini-4-hydrogen"

    monkeypatch.setenv("EMBED_PROVIDER", "hf")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(llm_fallback, "generate_with_fallback", fake_generate)

    with database.SessionLocal() as db:
        doc_a = models.Document(
            owner_id=1,
            organization_id=org_a,
            file_name="org_a_policy.txt",
            file_path="org_a_policy.txt",
            file_type="text/plain",
            embedding_status="completed",
        )
        db.add(doc_a)
        db.commit()
        db.refresh(doc_a)
        vector_store.store_chunks_batch(
            db,
            doc_a.id,
            ["Org A retention policy is 90 days for logs."],
            organization_id=org_a,
        )

        wf_a = models.Workflow(
            name="RAG WF A",
            workflow_json=json.dumps({
                "nodes": [
                    {"id": "n1", "type": "llm_prompt", "data": {"prompt": "What is the log retention policy?"}}
                ],
                "edges": [],
            }),
            organization_id=org_a,
        )
        wf_b = models.Workflow(
            name="RAG WF B",
            workflow_json=json.dumps({
                "nodes": [
                    {"id": "n1", "type": "llm_prompt", "data": {"prompt": "What is the log retention policy?"}}
                ],
                "edges": [],
            }),
            organization_id=org_b,
        )
        db.add_all([wf_a, wf_b])
        db.commit()
        db.refresh(wf_a)
        db.refresh(wf_b)

        run_a = models.WorkflowRun(workflow_id=wf_a.id, status="pending")
        run_b = models.WorkflowRun(workflow_id=wf_b.id, status="pending")
        db.add_all([run_a, run_b])
        db.commit()
        db.refresh(run_a)
        db.refresh(run_b)

        asyncio.run(WorkflowExecutionEngine(db, run_a.id).execute())
        db.refresh(run_a)
        assert run_a.status == "completed"
        results_a = json.loads(run_a.results)
        assert results_a["n1"]["sources"][0]["file_name"] == "org_a_policy.txt"
        assert "org_a_policy.txt" in captured_calls[0]["system_instruction"]
        assert "90 days for logs" in captured_calls[0]["system_instruction"]

        asyncio.run(WorkflowExecutionEngine(db, run_b.id).execute())
        db.refresh(run_b)
        assert run_b.status == "completed"
        results_b = json.loads(run_b.results)
        assert results_b["n1"]["sources"] == []
        assert captured_calls[1]["system_instruction"] == ""


def test_research_agent_sse_sources_and_isolation(client, monkeypatch):
    import database
    import llm_fallback
    import models
    import vector_store

    _, tok_a = _register_and_login(client, "res_rag_a@example.com", "StrongPass123!", "Research RAG A")
    _, tok_b = _register_and_login(client, "res_rag_b@example.com", "StrongPass123!", "Research RAG B")
    headers_a = {"Authorization": f"Bearer {tok_a['access_token']}"}
    headers_b = {"Authorization": f"Bearer {tok_b['access_token']}"}

    with database.SessionLocal() as db:
        doc_a = models.Document(
            owner_id=1,
            organization_id=tok_a["organization_id"],
            file_name="india_deeptech_2026.pdf",
            file_path="india_deeptech_2026.pdf",
            file_type="application/pdf",
            embedding_status="completed",
        )
        db.add(doc_a)
        db.commit()
        db.refresh(doc_a)
        vector_store.store_chunks_batch(
            db,
            doc_a.id,
            ["Indian deeptech funding reached $2.4B in Q1 2026."],
            organization_id=tok_a["organization_id"],
        )

    monkeypatch.setattr(llm_fallback, "any_provider_configured", lambda: False)

    resp_a = client.post(
        "/api/v1/agents/research",
        headers=headers_a,
        json={"topic": "Indian deeptech funding"},
    )
    assert resp_a.status_code == 200
    events_a = [
        json.loads(line[6:])
        for line in resp_a.text.splitlines()
        if line.startswith("data: ")
    ]
    sources_events_a = [ev for ev in events_a if ev.get("type") == "sources"]
    completed_a = [ev for ev in events_a if ev.get("type") == "completed"]
    assert len(sources_events_a) == 1
    assert sources_events_a[0]["sources"][0]["file_name"] == "india_deeptech_2026.pdf"
    assert completed_a[0]["sources"][0]["file_name"] == "india_deeptech_2026.pdf"

    resp_b = client.post(
        "/api/v1/agents/research",
        headers=headers_b,
        json={"topic": "Indian deeptech funding"},
    )
    assert resp_b.status_code == 200
    events_b = [
        json.loads(line[6:])
        for line in resp_b.text.splitlines()
        if line.startswith("data: ")
    ]
    assert not any(ev.get("type") == "sources" for ev in events_b)
    completed_b = [ev for ev in events_b if ev.get("type") == "completed"]
    assert completed_b[0]["sources"] == []


def test_postgres_pgvector_validation_and_hnsw_sql():
    import database
    import vector_store

    executed_sql = []

    class FakeResult:
        def __init__(self, val):
            self._val = val

        def scalar(self):
            return self._val

    class FakeConn:
        def __init__(self, has_vector=True):
            self.has_vector = has_vector

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, stmt):
            sql_str = str(stmt)
            executed_sql.append(sql_str)
            if "pg_extension" in sql_str:
                return FakeResult(self.has_vector)
            return FakeResult(1)

    class FakeEngine:
        def __init__(self, dialect_name="postgresql", has_vector=True):
            self.dialect = SimpleNamespace(name=dialect_name)
            self._has_vector = has_vector

        def connect(self):
            return FakeConn(self._has_vector)

        def begin(self):
            return FakeConn(self._has_vector)

    assert database.validate_postgres_pgvector(FakeEngine(has_vector=True)) is True
    with pytest.raises(RuntimeError, match="pgvector"):
        database.validate_postgres_pgvector(FakeEngine(has_vector=False))

    executed_sql.clear()
    assert vector_store.ensure_pgvector_hnsw_index(FakeEngine()) is True
    assert any(
        "document_chunks_embedding_hnsw" in sql and "USING hnsw" in sql
        for sql in executed_sql
    )
