import asyncio
import json

import pytest


def test_workflow_nested_variables_and_conditional_operators(client):
    import database
    import models
    from workflow_engine import WorkflowExecutionEngine

    reg = client.post(
        "/api/v1/auth/register",
        json={"email": "cond@orga.example.com", "password": "StrongPass123!", "organization_name": "Org Cond"},
    )
    assert reg.status_code == 200
    tok = client.post(
        "/api/v1/auth/login",
        json={"email": "cond@orga.example.com", "password": "StrongPass123!"},
    ).json()
    headers = {"Authorization": f"Bearer {tok['access_token']}"}

    wf_id = client.post(
        "/api/v1/workflows",
        headers=headers,
        json={"name": "Cond Ops", "workflow_json": '{"nodes":[],"edges":[]}'},
    ).json()["id"]

    with database.SessionLocal() as db:
        run = models.WorkflowRun(workflow_id=wf_id, status="pending", logs="")
        db.add(run)
        db.commit()
        db.refresh(run)

        engine = WorkflowExecutionEngine(db, run.id)
        engine.node_outputs["n1"] = {"data": {"user": {"name": "Alice", "score": 42}}}

        assert engine.resolve_variables("Hi {{n1.data.user.name}}") == "Hi Alice"
        assert engine.resolve_variables("Missing {{n1.data.nope}}") == "Missing {{n1.data.nope}}"

        res_gt = asyncio.run(
            engine.run_node({
                "id": "c1",
                "type": "conditional",
                "data": {"reference_value": "{{n1.data.user.score}}", "comparison_value": "40", "operator": "greater_than"},
            })
        )
        assert res_gt == {"branch": "true"}

        res_regex = asyncio.run(
            engine.run_node({
                "id": "c2",
                "type": "conditional",
                "data": {"reference_value": "{{n1.data.user.name}}", "comparison_value": "^Ali", "operator": "regex"},
            })
        )
        assert res_regex == {"branch": "true"}


def test_research_agent_raises_on_llm_failure(monkeypatch):
    import agents
    import gemini_client
    import llm_cache

    llm_cache._cache.clear()
    monkeypatch.setattr(gemini_client, "is_configured", lambda: True)

    def fail_gen(*args, **kwargs):
        raise gemini_client.GeminiError("API failure", status_code=503)

    monkeypatch.setattr(gemini_client, "generate_content", fail_gen)
    orch = agents.ResearchAgentOrchestrator()

    with pytest.raises(gemini_client.GeminiError):
        asyncio.run(orch._call_llm("test prompt", "Planner"))


def test_llm_cache_lru_eviction(monkeypatch):
    import llm_cache

    llm_cache._cache.clear()
    monkeypatch.setattr(llm_cache, "MAX_ENTRIES", 2)

    llm_cache.set("m", "s", "p1", "r1")
    llm_cache.set("m", "s", "p2", "r2")
    assert llm_cache.get("m", "s", "p1") == "r1"  # promotes p1
    llm_cache.set("m", "s", "p3", "r3")  # evicts p2
    assert llm_cache.get("m", "s", "p2") is None
    assert llm_cache.get("m", "s", "p1") == "r1"
    assert llm_cache.get("m", "s", "p3") == "r3"


def test_oauth_returns_501_and_websocket_first_message_auth(client):
    assert client.post("/api/v1/auth/oauth/google").status_code == 501

    client.post(
        "/api/v1/auth/register",
        json={"email": "ws@orga.example.com", "password": "StrongPass123!", "organization_name": "Org WS"},
    )
    tok = client.post(
        "/api/v1/auth/login",
        json={"email": "ws@orga.example.com", "password": "StrongPass123!"},
    ).json()["access_token"]

    with client.websocket_connect("/api/v1/ws/notifications") as ws:
        ws.send_text(json.dumps({"type": "auth", "token": tok}))
        connected = json.loads(ws.receive_text())
        assert connected["type"] == "connected"
        ws.send_text("ping")
        pong = json.loads(ws.receive_text())
        assert pong["type"] == "pong"


def test_pypdf_extraction_and_non_retryable_queue_failure(tmp_path):
    import pypdf
    from routes.files import extract_text_from_file, process_file_in_background
    import database
    import models
    import task_queue

    # Build a valid minimal PDF using pypdf.PdfWriter and verify extraction doesn't fail on import
    pdf_path = tmp_path / "sample.pdf"
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with open(pdf_path, "wb") as f:
        writer.write(f)
    # Blank page has no text -> raises ValueError cleanly instead of dummy text
    with pytest.raises(ValueError, match="No extractable text"):
        extract_text_from_file(str(pdf_path))

    # NonRetryableTaskError routes straight to dead_letter without retrying
    database.Base.metadata.drop_all(bind=database.engine)
    database.Base.metadata.create_all(bind=database.engine)
    queue = task_queue.PersistentTaskQueue()
    task_id = asyncio.run(queue.enqueue_task("document_embed", {"document_id": 999, "file_path": str(tmp_path / "bad.exe")}))

    async def fail_permanent():
        raise task_queue.NonRetryableTaskError("Unsupported file type")

    asyncio.run(queue._execute_task(task_id, 30, fail_permanent))
    with database.SessionLocal() as db:
        row = db.query(models.QueueTask).filter(models.QueueTask.id == task_id).first()
        assert row.status == "dead_letter"
        assert row.retry_count == 1
        assert row.next_retry_at is None


def test_workflow_json_validation_on_save(client):
    client.post(
        "/api/v1/auth/register",
        json={"email": "wfval@orga.example.com", "password": "StrongPass123!", "organization_name": "Org Val"},
    )
    tok = client.post(
        "/api/v1/auth/login",
        json={"email": "wfval@orga.example.com", "password": "StrongPass123!"},
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    bad_payloads = [
        "not json at all",
        "[]",
        json.dumps({"nodes": "not-a-list", "edges": []}),
        json.dumps({"nodes": [{"type": "trigger"}], "edges": []}),
        json.dumps({"nodes": [{"id": "n1"}], "edges": [{"source": "n1"}]}),
    ]
    for bad in bad_payloads:
        resp = client.post(
            "/api/v1/workflows",
            headers=headers,
            json={"name": "Invalid", "workflow_json": bad},
        )
        assert resp.status_code == 422
