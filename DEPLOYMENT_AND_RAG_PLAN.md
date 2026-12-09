# Deployment, Hugging Face Embeddings, and RAG Plan

This plan documents the transition from SQLite to Supabase Postgres (with pgvector), and from Gemini embeddings to Hugging Face serverless embeddings (using `BAAI/bge-base-en-v1.5`), while preserving Gemini for chat. It also includes the integration of a multi-tenant retrieval-augmented generation (RAG) system and lists required security P0 fixes.

---

## Architecture Overview

```
Upload / seeded corpus
        │
        ▼
  chunk → embed (HF bge-base-en-v1.5, 768)  ──►  Supabase Postgres
                                                  document_chunks.embedding (vector 768)
                                                  + HNSW index
        │
User question
        ▼
  embed query ──► cosine top-k ──► build prompt with citations
                                          │
                                          ▼
                                   Chat model (Gemini Flash-Lite, paid)
                                          │
                                          ▼
                                   Answer + "Sources: doc, chunk"
```

---

## Phase 1 — Supabase Postgres Transition

### 1.1 Supabase Database Setup
1. Use **Session pooler** connection string (port 5432 or default pooler host) on Supabase.
2. Run SQL in the Supabase Editor:
   ```sql
   CREATE EXTENSION IF NOT EXISTS vector;
   ```

### 1.2 `backend/database.py` Changes
- Parse/append `sslmode=require` if missing.
- Optimize Connection Pool parameters to prevent exhausting the Supabase free-tier limits:
  ```python
  pooling_config = {
      "pool_size": 5,
      "max_overflow": 10,
      "pool_recycle": 1800,
      "pool_pre_ping": True,
      "echo_pool": False,
  }
  ```
- Add a startup check/test connection validation to confirm pgvector exists.

### 1.3 `backend/vector_store.py` Changes
- Skip FAISS warming (`warm_faiss_index`) when Postgres is used (since pgvector handles retrieval directly).
- Implement HNSW indexing for Postgres queries if appropriate:
  ```sql
  CREATE INDEX IF NOT EXISTS document_chunks_embedding_hnsw
  ON document_chunks USING hnsw (embedding vector_cosine_ops)
  WITH (m = 16, ef_construction = 64);
  ```

### 1.4 Data Fresh Start
- Since the embedding space is changing (and existing SQLite data is lost during Render deploys), do not migrate the SQLite file. Wipe local tables or start with a fresh schema on Supabase.

---

## Phase 2 — Hugging Face Embeddings Integration

### 2.1 Provider Abstraction
- Create `backend/embeddings.py` to act as a unified interface and extract `EMBED_DIM` so `models.py` does not import `gemini_client` directly.
- Define `EMBED_PROVIDER=hf` or `gemini`.
- Use `BAAI/bge-base-en-v1.5` as the default HF model (768 dimensions).

### 2.2 Hugging Face client
- Implement `backend/hf_client.py` using `httpx` to point to `/v1/embeddings` of the HF Inference Providers router (OpenAI-compatible) or model-specific endpoint.
- For queries (and queries only), prepend the retrieval instruction:
  ```
  Represent this sentence for searching relevant passages: 
  ```
  Embed documents raw.
- Fail loudly instead of silently fallback to random mock vectors on errors.

---

## Phase 3 — Multi-Tenant RAG (Retrieval-Augmented Generation)

### 3.1 Retrieval logic
- Implement `retrieve_context(db, query, org_id, k=5)` helper.
- Query vector store, filter strictly by user's `org_id` (Crucial for Multi-Tenancy).

### 3.2 Wire into LLM Node execution
- Workflow LLM nodes & Research Agents use retrieval to gather relevant doc context before prompting the LLM.
- Return sources (filenames, similarities) for the frontend to render "sources" chips.

---

## Phase 4 — Security P0 (Required before public deployment)

1. **Password reset leak**: Prevent `routes/auth.py` from returning `reset_token` in the response for `/forgot-password`. Send it via email or hide it.
2. **Tenant Scoping**: Ensure `/files` GET endpoints (list, get) and searches filter strictly by user's `organization_id` (prevent cross-tenant leak).
3. **Unauthenticated endpoints**: Add auth dependencies to `/tasks/*` and `/observability/metrics`.
4. **SSRF limits**: Implement scheme/IP range check for workflow `http_request` nodes.
