import asyncio
import datetime
import json
from pathlib import Path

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


def test_extract_text_rejects_unsupported_binary(tmp_path):
    from routes.files import extract_text_from_file

    bad = tmp_path / "archive.bin"
    bad.write_bytes(b"\x00\x01\x02\x03")
    with pytest.raises(ValueError, match="Unsupported file type"):
        extract_text_from_file(str(bad))

    good = tmp_path / "notes.txt"
    good.write_text("Hello RAG world", encoding="utf-8")
    assert extract_text_from_file(str(good)) == "Hello RAG world"


def test_embeddings_fail_loudly_when_configured(monkeypatch):
    import gemini_client
    import vector_store

    monkeypatch.setattr(gemini_client, "is_configured", lambda: True)

    def boom(*args, **kwargs):
        raise RuntimeError("Gemini outage")

    monkeypatch.setattr(gemini_client, "embed_texts", boom)
    with pytest.raises(RuntimeError, match="Gemini outage"):
        vector_store.get_embeddings_batch(["important document chunk"])


def test_delete_document_enforces_org_and_removes_record(client):
    _, tok_a = _register_and_login(client, "del_a@orga.example.com", "StrongPass123!", "Org A")
    _, tok_b = _register_and_login(client, "del_b@orgb.example.com", "StrongPass123!", "Org B")
    headers_a = {"Authorization": f"Bearer {tok_a['access_token']}"}
    headers_b = {"Authorization": f"Bearer {tok_b['access_token']}"}

    up = client.post(
        "/api/v1/files/upload",
        headers=headers_a,
        files={"file": ("doc.txt", b"delete me", "text/plain")},
    )
    assert up.status_code == 200
    doc_id = up.json()["id"]

    # Org B cannot delete Org A's doc
    assert client.delete(f"/api/v1/files/{doc_id}", headers=headers_b).status_code == 403
    # Org A can delete its own doc
    assert client.delete(f"/api/v1/files/{doc_id}", headers=headers_a).status_code == 200
    assert client.get(f"/api/v1/files/{doc_id}", headers=headers_a).status_code == 404


def test_workflow_conditional_diamond_merge_and_cycle_rejection(client):
    import database
    import models
    from workflow_engine import WorkflowExecutionEngine

    _, tok = _register_and_login(client, "wf@orga.example.com", "StrongPass123!", "Org WF")
    headers = {"Authorization": f"Bearer {tok['access_token']}"}

    diamond_graph = {
        "nodes": [
            {"id": "t", "type": "trigger", "data": {}},
            {
                "id": "c",
                "type": "conditional",
                "data": {"reference_value": "yes", "comparison_value": "yes", "operator": "equals"},
            },
            {"id": "a", "type": "delay", "data": {"seconds": 0}},
            {"id": "b", "type": "delay", "data": {"seconds": 0}},
            {"id": "merge", "type": "delay", "data": {"seconds": 0}},
        ],
        "edges": [
            {"source": "t", "target": "c"},
            {"source": "c", "target": "a", "sourceHandle": "true"},
            {"source": "c", "target": "b", "sourceHandle": "false"},
            {"source": "a", "target": "merge"},
            {"source": "b", "target": "merge"},
        ],
    }

    wf_resp = client.post(
        "/api/v1/workflows",
        headers=headers,
        json={"name": "Diamond", "workflow_json": json.dumps(diamond_graph)},
    )
    assert wf_resp.status_code == 200
    wf_id = wf_resp.json()["id"]

    with database.SessionLocal() as db:
        run = models.WorkflowRun(workflow_id=wf_id, status="pending", logs="")
        db.add(run)
        db.commit()
        db.refresh(run)

        asyncio.run(WorkflowExecutionEngine(db, run.id).execute())
        db.refresh(run)
        assert run.status == "completed"
        outputs = json.loads(run.results)
        assert "a" in outputs
        assert "b" not in outputs
        assert "merge" in outputs  # Merge node must execute via active 'a' branch

    # Cycle detection test
    cyclic_graph = {
        "nodes": [
            {"id": "n1", "type": "delay", "data": {"seconds": 0}},
            {"id": "n2", "type": "delay", "data": {"seconds": 0}},
        ],
        "edges": [
            {"source": "n1", "target": "n2"},
            {"source": "n2", "target": "n1"},
        ],
    }
    cyc_resp = client.post(
        "/api/v1/workflows",
        headers=headers,
        json={"name": "Cyclic", "workflow_json": json.dumps(cyclic_graph)},
    )
    assert cyc_resp.status_code == 200
    cyc_id = cyc_resp.json()["id"]

    with database.SessionLocal() as db:
        run2 = models.WorkflowRun(workflow_id=cyc_id, status="pending", logs="")
        db.add(run2)
        db.commit()
        db.refresh(run2)
        asyncio.run(WorkflowExecutionEngine(db, run2.id).execute())
        db.refresh(run2)
        assert run2.status == "failed"
        assert "cycle" in run2.logs.lower()


def test_workflow_gemini_fallback_on_rate_limit(client, monkeypatch):
    import database
    import gemini_client
    import models
    import error_handler
    from workflow_engine import WorkflowExecutionEngine

    _, tok = _register_and_login(client, "llm@orga.example.com", "StrongPass123!", "Org LLM")
    headers = {"Authorization": f"Bearer {tok['access_token']}"}
    monkeypatch.setenv("GEMINI_API_KEY", "fake-test-key")
    monkeypatch.setattr(error_handler, "GEMINI_MODEL_FALLBACKS", ["model-primary", "model-fallback"])

    calls = []

    def fake_generate(prompt, model=None, api_key=None, **kwargs):
        calls.append(model)
        if model == "model-primary":
            raise gemini_client.GeminiError("Gemini API error 429: rate limited", status_code=429)
        return "Recovered via fallback"

    monkeypatch.setattr(gemini_client, "generate_content", fake_generate)

    wf_graph = {
        "nodes": [{"id": "llm1", "type": "llm_prompt", "data": {"prompt": "Hello unique test"}}],
        "edges": [],
    }
    wf_id = client.post(
        "/api/v1/workflows",
        headers=headers,
        json={"name": "Fallback", "workflow_json": json.dumps(wf_graph)},
    ).json()["id"]

    with database.SessionLocal() as db:
        run = models.WorkflowRun(workflow_id=wf_id, status="pending", logs="")
        db.add(run)
        db.commit()
        db.refresh(run)
        asyncio.run(WorkflowExecutionEngine(db, run.id).execute())
        db.refresh(run)
        assert run.status == "completed"
        assert calls == ["model-primary", "model-fallback"]
        assert json.loads(run.results)["llm1"]["text"] == "Recovered via fallback"


def test_task_queue_non_blocking_retry_schedule(test_db_path):
    import database
    import models
    import task_queue

    database.Base.metadata.drop_all(bind=database.engine)
    database.Base.metadata.create_all(bind=database.engine)

    queue = task_queue.PersistentTaskQueue()
    task_id = asyncio.run(queue.enqueue_task("document_embed", {"document_id": 1, "file_path": "x.txt"}))

    claimed = asyncio.run(queue._claim_next_task())
    assert claimed is not None and claimed["id"] == task_id

    # Failure schedules future next_retry_at without sleeping
    asyncio.run(queue._handle_task_failure(task_id, "transient err", "tb"))
    with database.SessionLocal() as db:
        row = db.query(models.QueueTask).filter(models.QueueTask.id == task_id).first()
        assert row.status == "retrying"
        assert row.next_retry_at is not None

    # Cannot be claimed before next_retry_at
    assert asyncio.run(queue._claim_next_task()) is None

    # Move next_retry_at into the past -> claimable immediately
    with database.SessionLocal() as db:
        row = db.query(models.QueueTask).filter(models.QueueTask.id == task_id).first()
        row.next_retry_at = datetime.datetime.utcnow() - datetime.timedelta(seconds=1)
        db.commit()

    reclaimed = asyncio.run(queue._claim_next_task())
    assert reclaimed is not None and reclaimed["id"] == task_id


def test_recent_runs_endpoint_is_org_scoped(client):
    import database
    import models

    _, tok_a = _register_and_login(client, "r_a@orga.example.com", "StrongPass123!", "Org A")
    _, tok_b = _register_and_login(client, "r_b@orgb.example.com", "StrongPass123!", "Org B")
    headers_a = {"Authorization": f"Bearer {tok_a['access_token']}"}
    headers_b = {"Authorization": f"Bearer {tok_b['access_token']}"}

    wf_a = client.post(
        "/api/v1/workflows",
        headers=headers_a,
        json={"name": "WF A", "workflow_json": '{"nodes":[],"edges":[]}'},
    ).json()["id"]

    with database.SessionLocal() as db:
        db.add(models.WorkflowRun(workflow_id=wf_a, status="completed", logs="ok"))
        db.commit()

    recent_a = client.get("/api/v1/workflows/runs/recent?limit=5", headers=headers_a)
    assert recent_a.status_code == 200
    assert recent_a.json()["total"] == 1
    assert len(recent_a.json()["runs"]) == 1

    recent_b = client.get("/api/v1/workflows/runs/recent?limit=5", headers=headers_b)
    assert recent_b.status_code == 200
    assert recent_b.json()["total"] == 0
    assert recent_b.json()["runs"] == []
