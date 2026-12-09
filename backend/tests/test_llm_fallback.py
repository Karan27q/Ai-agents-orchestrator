import asyncio
import json
import httpx
import pytest


def test_agents_uses_gemini_model_fallback_chain(monkeypatch):
    import agents
    import error_handler
    import gemini_client
    import llm_cache

    llm_cache._cache.clear()
    monkeypatch.delenv("BACKUP_LLM_API_KEY", raising=False)
    monkeypatch.setattr(gemini_client, "is_configured", lambda: True)
    monkeypatch.setattr(error_handler, "GEMINI_MODEL_FALLBACKS", ["gem-primary", "gem-secondary"])

    attempted = []

    def fake_gen(prompt, model=None, **kwargs):
        attempted.append(model)
        if model == "gem-primary":
            raise gemini_client.GeminiError("Gemini API error 429: quota exceeded", status_code=429)
        return "answer from secondary gemini"

    monkeypatch.setattr(gemini_client, "generate_content", fake_gen)
    orch = agents.ResearchAgentOrchestrator()

    result = asyncio.run(orch._call_llm("research query", "Planner"))
    assert result == "answer from secondary gemini"
    assert attempted == ["gem-primary", "gem-secondary"]


def test_cross_provider_backup_on_gemini_failure_and_auth_error(monkeypatch):
    import agents
    import error_handler
    import gemini_client
    import llm_cache
    import llm_fallback

    llm_cache._cache.clear()
    monkeypatch.setattr(gemini_client, "is_configured", lambda: True)
    monkeypatch.setattr(error_handler, "GEMINI_MODEL_FALLBACKS", ["gem-1", "gem-2"])
    monkeypatch.setenv("BACKUP_LLM_API_KEY", "backup-key-123")
    monkeypatch.setenv("BACKUP_LLM_BASE_URL", "https://backup.example.com/v1")
    monkeypatch.setenv("BACKUP_LLM_MODEL", "gpt-4o-mini")

    gemini_calls = []

    def fake_gemini(prompt, model=None, **kwargs):
        gemini_calls.append(model)
        raise gemini_client.GeminiError("Gemini API error 401: invalid key", status_code=401)

    monkeypatch.setattr(gemini_client, "generate_content", fake_gemini)

    captured_requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append({
            "url": str(request.url),
            "auth": request.headers.get("Authorization"),
            "body": json.loads(request.content.decode("utf-8")),
        })
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "backup provider response"}}]},
        )

    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llm_fallback, "_get_backup_client", lambda: mock_client)

    orch = agents.ResearchAgentOrchestrator()
    res = asyncio.run(orch._call_llm("hello", "Writer"))

    assert res == "backup provider response"
    # Auth error stops trying additional Gemini models and jumps straight to backup
    assert gemini_calls == ["gem-1"]
    assert len(captured_requests) == 1
    assert captured_requests[0]["url"] == "https://backup.example.com/v1/chat/completions"
    assert captured_requests[0]["auth"] == "Bearer backup-key-123"
    assert captured_requests[0]["body"]["model"] == "gpt-4o-mini"
    assert captured_requests[0]["body"]["messages"][0]["role"] == "system"


def test_streaming_cross_provider_backup_and_no_midstream_splice(monkeypatch):
    import agents
    import error_handler
    import gemini_client
    import llm_cache
    import llm_fallback

    llm_cache._cache.clear()
    monkeypatch.setattr(gemini_client, "is_configured", lambda: True)
    monkeypatch.setattr(error_handler, "GEMINI_MODEL_FALLBACKS", ["gem-stream"])
    monkeypatch.setenv("BACKUP_LLM_API_KEY", "backup-key-123")
    monkeypatch.setenv("BACKUP_LLM_BASE_URL", "https://backup.example.com/v1")
    monkeypatch.setenv("BACKUP_LLM_MODEL", "gpt-4o-mini")

    def fail_before_emit(*args, **kwargs):
        raise gemini_client.GeminiError("Gemini API error 503: unavailable", status_code=503)
        yield  # pragma: no cover

    monkeypatch.setattr(gemini_client, "generate_content_stream", fail_before_emit)

    sse_body = (
        'data: {"choices":[{"delta":{"content":"Hello "}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"world"}}]}\n\n'
        'data: [DONE]\n\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse_body.encode("utf-8"))

    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llm_fallback, "_get_backup_client", lambda: mock_client)

    orch = agents.ResearchAgentOrchestrator()

    async def collect():
        chunks = []
        async for tok in orch._stream_llm("stream prompt", "Writer"):
            chunks.append(tok)
        return "".join(chunks)

    assert asyncio.run(collect()) == "Hello world"

    # Mid-stream failure after partial token emission must NOT splice backup output
    llm_cache._cache.clear()

    def fail_after_emit(*args, **kwargs):
        yield "partial "
        raise gemini_client.GeminiError("Gemini API error 503: mid-stream drop", status_code=503)

    monkeypatch.setattr(gemini_client, "generate_content_stream", fail_after_emit)

    with pytest.raises(gemini_client.GeminiError):
        asyncio.run(collect())


def test_workflow_node_uses_backup_when_gemini_fails(client, monkeypatch):
    import database
    import error_handler
    import gemini_client
    import llm_cache
    import llm_fallback
    import models
    from workflow_engine import WorkflowExecutionEngine

    llm_cache._cache.clear()
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": "backup_wf@example.com", "password": "StrongPass123!", "organization_name": "Org Backup"},
    )
    assert reg.status_code == 200
    tok = client.post(
        "/api/v1/auth/login",
        json={"email": "backup_wf@example.com", "password": "StrongPass123!"},
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    wf_graph = {
        "nodes": [{"id": "llm1", "type": "llm_prompt", "data": {"prompt": "Summarize status"}}],
        "edges": [],
    }
    wf_id = client.post(
        "/api/v1/workflows",
        headers=headers,
        json={"name": "BackupWF", "workflow_json": json.dumps(wf_graph)},
    ).json()["id"]

    monkeypatch.setenv("GEMINI_API_KEY", "fake-gem-key")
    monkeypatch.setenv("BACKUP_LLM_API_KEY", "fake-backup-key")
    monkeypatch.setenv("BACKUP_LLM_MODEL", "llama-3.3-70b-versatile")
    monkeypatch.setattr(error_handler, "GEMINI_MODEL_FALLBACKS", ["gem-main"])

    def fail_gem(*args, **kwargs):
        raise gemini_client.GeminiError("Gemini API error 429: rate limit", status_code=429)

    monkeypatch.setattr(gemini_client, "generate_content", fail_gem)
    monkeypatch.setattr(llm_fallback, "backup_generate_content", lambda *args, **kwargs: "Backup workflow answer")

    with database.SessionLocal() as db:
        run = models.WorkflowRun(workflow_id=wf_id, status="pending", logs="")
        db.add(run)
        db.commit()
        db.refresh(run)
        asyncio.run(WorkflowExecutionEngine(db, run.id).execute())
        db.refresh(run)
        assert run.status == "completed"
        parsed = json.loads(run.results)
        assert parsed["llm1"]["text"] == "Backup workflow answer"
        assert parsed["llm1"]["provider"] == "backup:llama-3.3-70b-versatile"
