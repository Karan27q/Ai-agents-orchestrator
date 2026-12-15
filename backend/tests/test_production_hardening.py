import asyncio
import json
import time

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


def test_access_token_revocation_on_logout_and_password_reset(client):
    import auth
    import database
    import models

    assert auth.ACCESS_TOKEN_EXPIRE_MINUTES == 15

    _, tok = _register_and_login(client, "revoke@example.com", "StrongPass123!", "Revoke Org")
    headers = {"Authorization": f"Bearer {tok['access_token']}"}
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 200

    # Logout must invalidate BOTH refresh token and already-issued access token
    logout_resp = client.post(
        "/api/v1/auth/logout",
        json={"refresh_token": tok["refresh_token"]},
    )
    assert logout_resp.status_code == 200
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401

    # Log in again, then reset password -> previous access token must immediately fail
    login2 = client.post(
        "/api/v1/auth/login",
        json={"email": "revoke@example.com", "password": "StrongPass123!"},
    ).json()
    headers2 = {"Authorization": f"Bearer {login2['access_token']}"}
    assert client.get("/api/v1/auth/me", headers=headers2).status_code == 200

    with database.SessionLocal() as db:
        user = db.query(models.User).filter(models.User.email == "revoke@example.com").first()
        reset_tok = auth.create_password_reset_token(db, user.id)
        reset_token_str = reset_tok.token

    reset_resp = client.post(
        "/api/v1/auth/reset-password",
        json={"token": reset_token_str, "new_password": "NewStrongPass456!"},
    )
    assert reset_resp.status_code == 200
    assert client.get("/api/v1/auth/me", headers=headers2).status_code == 401


def test_llm_cache_multi_tenant_isolation(monkeypatch):
    import gemini_client
    import llm_cache
    import llm_fallback

    llm_cache._cache.clear()
    calls = []

    def fake_gen(prompt, **kwargs):
        calls.append(len(calls) + 1)
        return f"resp-{len(calls)}"

    monkeypatch.setattr(gemini_client, "is_configured", lambda: True)
    monkeypatch.setattr(gemini_client, "generate_content", fake_gen)

    out1, _, _ = llm_fallback.generate_with_fallback("same prompt", system_instruction="sys", organization_id=1)
    out1_cached, _, _ = llm_fallback.generate_with_fallback("same prompt", system_instruction="sys", organization_id=1)
    out2, _, _ = llm_fallback.generate_with_fallback("same prompt", system_instruction="sys", organization_id=2)

    assert out1 == "resp-1"
    assert out1_cached == "resp-1"
    assert out2 == "resp-2"
    assert len(calls) == 2


def test_org_user_onboarding_and_db_backed_rbac(client):
    import database
    import iam

    with database.SessionLocal() as db:
        iam.seed_default_rbac(db)

    _, admin_tok = _register_and_login(client, "admin_team@example.com", "StrongPass123!", "Team Org")
    admin_headers = {"Authorization": f"Bearer {admin_tok['access_token']}"}

    # Org Admin cannot create a Super Admin
    bad_role = client.post(
        "/api/v1/iam/users",
        headers=admin_headers,
        json={"email": "super@example.com", "password": "StrongPass123!", "role": "Super Admin"},
    )
    assert bad_role.status_code == 403

    # Org Admin onboards a Workflow Developer in the same org
    created = client.post(
        "/api/v1/iam/users",
        headers=admin_headers,
        json={"email": "dev_team@example.com", "password": "StrongPass123!", "role": "Workflow Developer"},
    )
    assert created.status_code == 200, created.text
    assert created.json()["organization_id"] == admin_tok["organization_id"]
    assert created.json()["role"] == "Workflow Developer"

    members = client.get("/api/v1/iam/users", headers=admin_headers)
    assert members.status_code == 200
    assert {m["email"] for m in members.json()} == {"admin_team@example.com", "dev_team@example.com"}

    # New user logs in and cannot invite users (lacks user:create)
    dev_login = client.post(
        "/api/v1/auth/login",
        json={"email": "dev_team@example.com", "password": "StrongPass123!"},
    ).json()
    dev_headers = {"Authorization": f"Bearer {dev_login['access_token']}"}
    assert client.post(
        "/api/v1/iam/users",
        headers=dev_headers,
        json={"email": "other@example.com", "password": "StrongPass123!", "role": "Viewer"},
    ).status_code == 403


def test_mailer_resend_and_require_delivery(monkeypatch):
    import mailer

    sent = []

    def fake_post(url, headers=None, json=None, timeout=None):
        sent.append((url, headers, json))
        return httpx.Response(200, json={"id": "msg_123"})

    monkeypatch.setenv("RESEND_API_KEY", "re_test_key")
    monkeypatch.setattr(httpx, "post", fake_post)
    assert mailer.send_password_reset_email("u@example.com", "tok123", user_id=7) is True
    assert sent[0][0] == "https://api.resend.com/emails"
    assert "tok123" in sent[0][2]["text"]

    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.setenv("REQUIRE_EMAIL_DELIVERY", "true")
    with pytest.raises(RuntimeError, match="No email provider"):
        mailer.send_password_reset_email("u@example.com", "tok123", user_id=7)


def test_migrations_idempotent():
    import database
    import migrations

    first = migrations.run_migrations(database.engine)
    second = migrations.run_migrations(database.engine)
    applied = migrations.get_applied_migrations(database.engine)
    assert second == []
    assert "0002_user_token_version" in applied
    assert set(first).issubset(set(applied))


def test_storage_supabase_backend(monkeypatch):
    import storage

    monkeypatch.setenv("STORAGE_BACKEND", "supabase")
    monkeypatch.setenv("SUPABASE_URL", "https://abc.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "srv_secret")
    monkeypatch.setenv("SUPABASE_STORAGE_BUCKET", "docs")

    calls = []

    def fake_post(url, headers=None, content=None, timeout=None):
        calls.append(("POST", url, content))
        return httpx.Response(200, json={"Key": "docs/a.txt"})

    def fake_get(url, headers=None, timeout=None):
        calls.append(("GET", url))
        return httpx.Response(200, content=b"hello supabase")

    def fake_delete(url, headers=None, timeout=None):
        calls.append(("DELETE", url))
        return httpx.Response(200, json={})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "delete", fake_delete)

    loc = storage.save_file("123_a.txt", b"hello supabase", content_type="text/plain")
    assert loc == "supabase://docs/123_a.txt"

    with storage.open_local_copy(loc) as tmp_path:
        with open(tmp_path, "rb") as fh:
            assert fh.read() == b"hello supabase"

    storage.delete_file(loc)
    assert [c[0] for c in calls] == ["POST", "GET", "DELETE"]


def test_url_safety_ip_pinning_and_ws_query_token_prod(client, monkeypatch):
    import url_safety
    from starlette.websockets import WebSocketDisconnect

    headers = {}
    pinned_url, ext = url_safety._pin_url_to_ip(
        "https://api.example.com:8443/v1/test",
        "93.184.216.34",
        "api.example.com",
        headers,
    )
    assert pinned_url == "https://93.184.216.34:8443/v1/test"
    assert headers["Host"] == "api.example.com:8443"
    assert ext == {"sni_hostname": "api.example.com"}

    # Query token rejected outside development
    monkeypatch.setenv("ENV", "production")
    monkeypatch.delenv("ALLOW_WS_QUERY_TOKEN", raising=False)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/api/v1/ws/notifications?token=leaked"):
            pass
    assert exc_info.value.code == 1008


def test_workflow_parallel_dag_wave_execution(client):
    import database
    import models
    from workflow_engine import WorkflowExecutionEngine

    _, tok = _register_and_login(client, "dag_par@example.com", "StrongPass123!", "DAG Org")
    headers = {"Authorization": f"Bearer {tok['access_token']}"}

    wf_json = json.dumps({
        "nodes": [
            {"id": "t", "type": "trigger", "data": {}},
            {"id": "b1", "type": "delay", "data": {"seconds": 0}},
            {"id": "b2", "type": "delay", "data": {"seconds": 0}},
            {"id": "merge", "type": "llm_prompt", "data": {"prompt": "{{b1.status}} & {{b2.status}}", "use_rag": False}},
        ],
        "edges": [
            {"source": "t", "target": "b1"},
            {"source": "t", "target": "b2"},
            {"source": "b1", "target": "merge"},
            {"source": "b2", "target": "merge"},
        ],
    })
    wf_id = client.post(
        "/api/v1/workflows",
        headers=headers,
        json={"name": "Diamond", "workflow_json": wf_json},
    ).json()["id"]

    with database.SessionLocal() as db:
        run = models.WorkflowRun(workflow_id=wf_id, status="pending", logs="")
        db.add(run)
        db.commit()
        db.refresh(run)

        asyncio.run(WorkflowExecutionEngine(db, run.id).execute())
        db.refresh(run)
        assert run.status == "completed"
        results = json.loads(run.results)
        assert "slept 0s & slept 0s" in results["merge"]["text"]
