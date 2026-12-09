import asyncio
import datetime
import json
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


def test_postgres_ssl_helper(monkeypatch):
    import database

    monkeypatch.delenv("DB_SSLMODE", raising=False)
    monkeypatch.setenv("ENV", "production")
    monkeypatch.setattr(database, "_resolve_ipv4_hostaddr", lambda host, port: None)

    assert database._postgres_connect_args(
        "postgresql://user:pass@dpg-123-a.oregon-postgres.render.com/app"
    ) == {"sslmode": "require"}
    assert database._postgres_connect_args(
        "postgresql://user:pass@db.proj.supabase.co:5432/postgres"
    ) == {"sslmode": "require"}
    # Internal single-label Render host or localhost should not force sslmode
    assert database._postgres_connect_args("postgresql://user:pass@dpg-123-a/app") == {}
    assert database._postgres_connect_args("postgresql://user:pass@localhost:5432/app") == {}
    # Explicit query param is respected
    assert database._postgres_connect_args(
        "postgresql://user:pass@dpg-123-a.oregon-postgres.render.com/app?sslmode=disable"
    ) == {}

    # When an IPv4 address is resolved, hostaddr is attached to prefer IPv4
    monkeypatch.setattr(database, "_resolve_ipv4_hostaddr", lambda host, port: "54.1.2.3")
    assert database._postgres_connect_args(
        "postgresql://user:pass@aws-0-ap-south-1.pooler.supabase.com:5432/postgres"
    ) == {"sslmode": "require", "hostaddr": "54.1.2.3"}


def test_expired_resource_permission_falls_back_to_role(client):
    import auth
    import database
    import iam
    import models

    _, tok = _register_and_login(client, "admin_perm@example.com", "StrongPass123!", "Org Perm")
    org_id = tok["organization_id"]

    with database.SessionLocal() as db:
        viewer = models.User(
            email="viewer_perm@example.com",
            password_hash=auth.get_password_hash("StrongPass123!"),
            role=auth.ROLE_VIEWER,
            organization_id=org_id,
            email_verified=True,
        )
        db.add(viewer)
        db.flush()

        wf = models.Workflow(
            name="WF Perm",
            workflow_json='{"nodes":[],"edges":[]}',
            organization_id=org_id,
            created_by=viewer.id,
        )
        db.add(wf)
        db.flush()

        expired_grant = models.ResourcePermission(
            user_id=viewer.id,
            resource_type="workflow",
            resource_id=wf.id,
            permission="read",
            expires_at=datetime.datetime.utcnow() - datetime.timedelta(days=1),
        )
        db.add(expired_grant)
        db.commit()

        # Viewer still has workflow:read from role permissions
        assert iam.check_permission_sync(
            viewer, iam.ResourceType.WORKFLOW, iam.Action.READ, wf.id, db
        ) is True
        # Viewer still cannot delete workflow
        assert iam.check_permission_sync(
            viewer, iam.ResourceType.WORKFLOW, iam.Action.DELETE, wf.id, db
        ) is False


def test_workflow_validation_rejects_duplicate_nodes_and_dangling_edges(client):
    _, tok = _register_and_login(client, "wf_dup@example.com", "StrongPass123!", "Org Dup")
    headers = {"Authorization": f"Bearer {tok['access_token']}"}

    dup_nodes = json.dumps({
        "nodes": [{"id": "n1", "type": "trigger"}, {"id": "n1", "type": "delay"}],
        "edges": [],
    })
    assert client.post(
        "/api/v1/workflows",
        headers=headers,
        json={"name": "Dup", "workflow_json": dup_nodes},
    ).status_code == 422

    dangling_edge = json.dumps({
        "nodes": [{"id": "n1", "type": "trigger"}],
        "edges": [{"source": "n1", "target": "missing"}],
    })
    assert client.post(
        "/api/v1/workflows",
        headers=headers,
        json={"name": "Dangling", "workflow_json": dangling_edge},
    ).status_code == 422


def test_permanent_workflow_failure_skips_queue_retries(client):
    import database
    import models
    import task_queue

    _, tok = _register_and_login(client, "wf_permfail@example.com", "StrongPass123!", "Org Cycle")
    headers = {"Authorization": f"Bearer {tok['access_token']}"}

    cyclic = json.dumps({
        "nodes": [{"id": "a", "type": "delay", "data": {"seconds": 0}}, {"id": "b", "type": "delay", "data": {"seconds": 0}}],
        "edges": [{"source": "a", "target": "b"}, {"source": "b", "target": "a"}],
    })
    wf_id = client.post(
        "/api/v1/workflows",
        headers=headers,
        json={"name": "CyclicDLQ", "workflow_json": cyclic},
    ).json()["id"]

    with database.SessionLocal() as db:
        run = models.WorkflowRun(workflow_id=wf_id, status="pending", logs="")
        db.add(run)
        db.commit()
        db.refresh(run)
        run_id = run.id

        # Create already-claimed ("running") task so background TestClient workers don't race _execute_task
        qt = models.QueueTask(
            task_type="workflow_run",
            payload=json.dumps({"workflow_run_id": run_id}),
            status="running",
            workflow_run_id=run_id,
        )
        db.add(qt)
        db.commit()
        db.refresh(qt)
        task_id = qt.id

    queue = task_queue.PersistentTaskQueue()
    asyncio.run(queue._execute_task(task_id, 30, queue._handle_workflow_run, {"workflow_run_id": run_id}))

    with database.SessionLocal() as db:
        qt = db.query(models.QueueTask).filter(models.QueueTask.id == task_id).first()
        assert qt.status == "dead_letter"
        assert qt.retry_count == 1


def test_http_request_non_json_error_and_ssrf_redirect_propagation(client, monkeypatch):
    import database
    import models
    import url_safety
    from workflow_engine import WorkflowExecutionEngine

    _, tok = _register_and_login(client, "http_node@example.com", "StrongPass123!", "Org HTTP")
    headers = {"Authorization": f"Bearer {tok['access_token']}"}
    wf_id = client.post(
        "/api/v1/workflows",
        headers=headers,
        json={"name": "HTTP", "workflow_json": '{"nodes":[],"edges":[]}'},
    ).json()["id"]

    monkeypatch.setattr(url_safety, "validate_outbound_url", lambda u: u)

    async def fake_safe_request(http_client, method, url, **kwargs):
        return httpx.Response(502, text="Bad Gateway HTML", request=httpx.Request(method, url))

    monkeypatch.setattr(url_safety, "safe_request", fake_safe_request)

    with database.SessionLocal() as db:
        run = models.WorkflowRun(workflow_id=wf_id, status="pending", logs="")
        db.add(run)
        db.commit()
        db.refresh(run)

        engine = WorkflowExecutionEngine(db, run.id)
        out = asyncio.run(engine.run_node({
            "id": "h1",
            "type": "http_request",
            "data": {"url": "https://example.com/down", "method": "GET"},
        }))
        assert out["status_code"] == 502
        assert out["error"]["category"] == "transient"
        assert out["error"]["is_retryable"] is True

        async def ssrf_redirect(*args, **kwargs):
            raise url_safety.UnsafeURLError("Redirected to private IP")

        monkeypatch.setattr(url_safety, "safe_request", ssrf_redirect)
        with pytest.raises(url_safety.UnsafeURLError):
            asyncio.run(engine.run_node({
                "id": "h2",
                "type": "http_request",
                "data": {"url": "https://example.com/redir", "method": "GET"},
            }))


def test_tasks_endpoint_without_trailing_slash(client):
    assert client.get("/api/v1/tasks", follow_redirects=False).status_code == 401
    _, tok = _register_and_login(client, "tasks_noslash@example.com", "StrongPass123!", "Org Tasks")
    headers = {"Authorization": f"Bearer {tok['access_token']}"}
    resp = client.get("/api/v1/tasks", headers=headers, follow_redirects=False)
    assert resp.status_code == 200
    assert "tasks" in resp.json()


def test_multiloop_agents_and_mock_not_cached(monkeypatch):
    import agents
    import gemini_client
    import llm_cache

    llm_cache._cache.clear()
    monkeypatch.setattr(gemini_client, "is_configured", lambda: False)
    orch = agents.ResearchAgentOrchestrator()

    mock_out = asyncio.run(orch._call_llm("hello topic", "Planner"))
    assert "outline" in mock_out
    assert len(llm_cache._cache) == 0

    # Now enable Gemini and verify two separate asyncio.run() loops work cleanly
    monkeypatch.setattr(gemini_client, "is_configured", lambda: True)
    monkeypatch.setattr(gemini_client, "generate_content", lambda prompt, **kwargs: f"live:{prompt}")
    orch_live = agents.ResearchAgentOrchestrator()
    assert asyncio.run(orch_live._call_llm("p1", "Planner")) == "live:p1"
    assert asyncio.run(orch_live._call_llm("p2", "Planner")) == "live:p2"


def test_upload_cleans_up_when_enqueue_fails(client, monkeypatch, tmp_path):
    import database
    import models
    import task_queue

    _, tok = _register_and_login(client, "up_fail@example.com", "StrongPass123!", "Org UpFail")
    headers = {"Authorization": f"Bearer {tok['access_token']}"}

    async def boom(*args, **kwargs):
        raise RuntimeError("Queue unavailable")

    monkeypatch.setattr(task_queue, "enqueue_task", boom)

    with pytest.raises(RuntimeError, match="Queue unavailable"):
        client.post(
            "/api/v1/files/upload",
            headers=headers,
            files={"file": ("rollback.txt", b"hello", "text/plain")},
        )

    with database.SessionLocal() as db:
        assert db.query(models.Document).count() == 0


def test_embedding_model_fallback_on_404(monkeypatch):
    import gemini_client
    import vector_store

    monkeypatch.setattr(gemini_client, "is_configured", lambda: True)
    monkeypatch.setenv("GEMINI_EMBED_MODELS", "gemini-embedding-2,text-embedding-004")

    attempted = []

    def fake_embed(texts, model=None, **kwargs):
        attempted.append(model)
        if model == "gemini-embedding-2":
            raise gemini_client.GeminiError("Gemini API error 404: models/gemini-embedding-2 is not found", status_code=404)
        return [[0.1] * gemini_client.EMBED_DIM for _ in texts]

    monkeypatch.setattr(gemini_client, "embed_texts", fake_embed)
    vecs = vector_store.get_embeddings_batch(["hello world"])
    assert len(vecs) == 1
    assert attempted == ["gemini-embedding-2", "text-embedding-004"]


def test_document_failure_records_error_message_and_retry_reuses_content(client, tmp_path):
    import database
    import models
    from routes.files import process_file_in_background

    _, tok = _register_and_login(client, "retry_doc@example.com", "StrongPass123!", "Org Retry")
    headers = {"Authorization": f"Bearer {tok['access_token']}"}

    bad_pdf = tmp_path / "empty.pdf"
    bad_pdf.write_bytes(b"not-a-valid-pdf")

    with database.SessionLocal() as db:
        doc = models.Document(
            owner_id=1,
            organization_id=tok["organization_id"],
            file_name="empty.pdf",
            file_path=str(bad_pdf),
            file_type="application/pdf",
            embedding_status="pending",
        )
        db.add(doc)
        db.commit()
        db.refresh(doc)
        doc_id = doc.id

    with pytest.raises(Exception):
        process_file_in_background(database.SessionLocal, doc_id, str(bad_pdf))

    fetched = client.get(f"/api/v1/files/{doc_id}", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json()["embedding_status"] == "failed"
    assert fetched.json()["error_message"]

    # Simulate content extracted earlier while disk file disappeared (ephemeral container restart)
    bad_pdf.unlink()
    with database.SessionLocal() as db:
        doc = db.query(models.Document).filter(models.Document.id == doc_id).first()
        doc.content = "Recovered extracted text from DB"
        db.commit()

    retry_resp = client.post(f"/api/v1/files/{doc_id}/retry", headers=headers)
    assert retry_resp.status_code == 200
    assert retry_resp.json()["embedding_status"] == "pending"
    assert retry_resp.json()["error_message"] is None

