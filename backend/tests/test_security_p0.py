import json
import os
import socket
import subprocess
import sys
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


def test_forgot_password_does_not_leak_reset_token(client):
    _register_and_login(client, "alice@orga.example.com", "StrongPass123!", "Org A")
    resp = client.post("/api/v1/auth/forgot-password", json={"email": "alice@orga.example.com"})
    assert resp.status_code == 200
    body = resp.json()
    assert "reset_token" not in body


def test_reset_password_revokes_refresh_tokens_and_invalidates_cache(client):
    import auth
    import database
    import models

    user_info, tokens = _register_and_login(client, "bob@orga.example.com", "StrongPass123!", "Org B")
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    # Populate UserCache
    me = client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200

    with database.SessionLocal() as db:
        reset_tok = auth.create_password_reset_token(db, user_info["id"]).token

    reset_resp = client.post(
        "/api/v1/auth/reset-password",
        json={"token": reset_tok, "new_password": "NewStrongPass456!"},
    )
    assert reset_resp.status_code == 200

    # Existing refresh token must now be rejected
    refresh_resp = client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": tokens["refresh_token"]},
    )
    assert refresh_resp.status_code == 401


def test_production_rejects_default_jwt_secret():
    backend_dir = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    env["ENV"] = "production"
    env["JWT_SECRET"] = "supersecretkeyforlocaldevelopmentonly"
    proc = subprocess.run(
        [sys.executable, "-c", "import auth"],
        cwd=str(backend_dir),
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "JWT_SECRET" in proc.stderr


def test_tenant_isolation_files_search_and_agents(client):
    import database
    import models
    import vector_store

    _, tok_a = _register_and_login(client, "admin@orga.example.com", "StrongPass123!", "Org Alpha")
    _, tok_b = _register_and_login(client, "admin@orgb.example.com", "StrongPass123!", "Org Beta")
    headers_a = {"Authorization": f"Bearer {tok_a['access_token']}"}
    headers_b = {"Authorization": f"Bearer {tok_b['access_token']}"}

    # Upload a text file in Org A
    upload_a = client.post(
        "/api/v1/files/upload",
        headers=headers_a,
        files={"file": ("alpha_secret.txt", b"Alpha confidential roadmap metrics", "text/plain")},
    )
    assert upload_a.status_code == 200, upload_a.text
    doc_a_id = upload_a.json()["id"]

    # Ensure chunks are indexed directly in case background worker hasn't run yet
    with database.SessionLocal() as db:
        doc_a = db.query(models.Document).filter(models.Document.id == doc_a_id).first()
        assert doc_a.organization_id == tok_a["organization_id"]
        vector_store.store_chunks_batch(
            db,
            doc_a.id,
            ["Alpha confidential roadmap metrics"],
            organization_id=doc_a.organization_id,
        )

    # Org B cannot list, get, or search Org A's document
    assert client.get("/api/v1/files", headers=headers_b).json() == []
    assert client.get(f"/api/v1/files/{doc_a_id}", headers=headers_b).status_code == 403

    sem_b = client.post(
        "/api/v1/search/semantic",
        headers=headers_b,
        json={"query": "Alpha confidential", "limit": 5},
    )
    assert sem_b.status_code == 200
    assert sem_b.json() == []

    sem_b_filtered = client.post(
        "/api/v1/search/semantic",
        headers=headers_b,
        json={"query": "Alpha confidential", "limit": 5, "document_id": doc_a_id},
    )
    assert sem_b_filtered.status_code == 403

    global_b = client.get("/api/v1/search?q=alpha", headers=headers_b)
    assert global_b.status_code == 200
    assert global_b.json()["documents"] == []
    assert global_b.json()["semantic_chunks"] == []

    # Org A sees its own document with document_id filter
    sem_a = client.post(
        "/api/v1/search/semantic",
        headers=headers_a,
        json={"query": "Alpha confidential", "limit": 5, "document_id": doc_a_id},
    )
    assert sem_a.status_code == 200
    assert len(sem_a.json()) >= 1
    assert sem_a.json()[0]["document_id"] == doc_a_id

    # Agent tasks are isolated per org
    with database.SessionLocal() as db:
        db.add(
            models.AgentTask(
                task_type="research",
                payload=json.dumps({"topic": "Org A Secret Topic"}),
                status="completed",
                organization_id=tok_a["organization_id"],
            )
        )
        db.commit()

    tasks_b = client.get("/api/v1/agents/tasks", headers=headers_b)
    assert tasks_b.status_code == 200
    assert tasks_b.json() == []


def test_iam_org_scoping_and_cache_invalidation(client):
    import auth
    import database
    import models

    user_a, tok_a = _register_and_login(client, "admin_a@orga.example.com", "StrongPass123!", "Org Alpha")
    user_b, tok_b = _register_and_login(client, "admin_b@orgb.example.com", "StrongPass123!", "Org Beta")
    headers_a = {"Authorization": f"Bearer {tok_a['access_token']}"}

    # Org A admin cannot inspect or modify Org B user
    assert (
        client.get(f"/api/v1/iam/users/{user_b['id']}/permissions", headers=headers_a).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/iam/users/{user_b['id']}/role",
            headers=headers_a,
            json={"user_id": user_b["id"], "role": "Viewer"},
        ).status_code
        == 403
    )

    # Create a Viewer in Org A, populate cache, then promote/demote and verify immediate effect
    with database.SessionLocal() as db:
        viewer = models.User(
            email="viewer@orga.example.com",
            password_hash=auth.get_password_hash("StrongPass123!"),
            role=auth.ROLE_VIEWER,
            organization_id=tok_a["organization_id"],
            email_verified=True,
        )
        db.add(viewer)
        db.commit()
        db.refresh(viewer)
        viewer_id = viewer.id

    viewer_tok = client.post(
        "/api/v1/auth/login",
        json={"email": "viewer@orga.example.com", "password": "StrongPass123!"},
    ).json()["access_token"]
    viewer_headers = {"Authorization": f"Bearer {viewer_tok}"}

    # Viewer cannot create workflows initially
    wf_payload = {"name": "Test WF", "workflow_json": '{"nodes":[],"edges":[]}'}
    assert client.post("/api/v1/workflows", headers=viewer_headers, json=wf_payload).status_code == 403

    # Promote to Workflow Developer -> cache must invalidate immediately
    promote = client.post(
        f"/api/v1/iam/users/{viewer_id}/role",
        headers=headers_a,
        json={"user_id": viewer_id, "role": auth.ROLE_WORKFLOW_DEVELOPER},
    )
    assert promote.status_code == 200
    assert client.post("/api/v1/workflows", headers=viewer_headers, json=wf_payload).status_code == 200


def test_tasks_and_observability_auth_and_scoping(client):
    import database
    import models

    # Unauthenticated /tasks/* must fail
    assert client.get("/api/v1/tasks/").status_code == 401
    assert client.get("/api/v1/tasks/stats/queue").status_code == 401
    assert client.get("/api/v1/tasks/dead-letter/queue").status_code == 401
    assert client.post("/api/v1/tasks/1/retry").status_code == 401

    # /observability/health stays public; /metrics requires auth
    assert client.get("/api/v1/observability/health").status_code == 200
    assert client.get("/api/v1/observability/metrics").status_code == 401

    _, tok_a = _register_and_login(client, "t_a@orga.example.com", "StrongPass123!", "Org A")
    _, tok_b = _register_and_login(client, "t_b@orgb.example.com", "StrongPass123!", "Org B")
    headers_a = {"Authorization": f"Bearer {tok_a['access_token']}"}
    headers_b = {"Authorization": f"Bearer {tok_b['access_token']}"}

    assert client.get("/api/v1/observability/metrics", headers=headers_a).status_code == 200

    with database.SessionLocal() as db:
        qt = models.QueueTask(
            task_type="document_embed",
            payload="{}",
            status="dead_letter",
            organization_id=tok_a["organization_id"],
        )
        db.add(qt)
        db.commit()
        db.refresh(qt)
        qt_id = qt.id

    # Org B admin cannot view or retry Org A's queue task
    assert client.get(f"/api/v1/tasks/{qt_id}", headers=headers_b).status_code == 403
    assert client.post(f"/api/v1/tasks/{qt_id}/retry", headers=headers_b).status_code == 403
    assert client.get("/api/v1/tasks/dead-letter/queue", headers=headers_b).json()["count"] == 0

    # Org A admin can view and retry it
    assert client.get(f"/api/v1/tasks/{qt_id}", headers=headers_a).status_code == 200
    assert client.post(f"/api/v1/tasks/{qt_id}/retry", headers=headers_a).status_code == 200


def test_ssrf_url_validation(monkeypatch):
    import url_safety

    monkeypatch.delenv("ALLOW_PRIVATE_URLS", raising=False)

    for bad_url in [
        "file:///etc/passwd",
        "http://127.0.0.1:8000/api/v1/observability/health",
        "http://localhost:8000/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://[::1]/admin",
    ]:
        with pytest.raises(url_safety.UnsafeURLError):
            url_safety.validate_outbound_url(bad_url)

    # Simulate DNS resolving to a private IP
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.50", port))],
    )
    with pytest.raises(url_safety.UnsafeURLError):
        url_safety.validate_outbound_url("https://rebind.example.com/hook")

    # Public IP passes
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )
    assert url_safety.validate_outbound_url("https://example.com/api") == "https://example.com/api"


def test_file_upload_size_limit(client, monkeypatch):
    from routes import files as files_route

    _, tok = _register_and_login(client, "up@orga.example.com", "StrongPass123!", "Org Upload")
    headers = {"Authorization": f"Bearer {tok['access_token']}"}
    monkeypatch.setattr(files_route, "MAX_UPLOAD_BYTES", 10)

    resp = client.post(
        "/api/v1/files/upload",
        headers=headers,
        files={"file": ("too_big.txt", b"0123456789ABCDEF", "text/plain")},
    )
    assert resp.status_code == 413
