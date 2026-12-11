from contextlib import asynccontextmanager
import os
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
import time
import threading

try:
    from slowapi import _rate_limit_exceeded_handler
    from slowapi.middleware import SlowAPIMiddleware
    HAS_SLOWAPI = True
except ImportError:
    HAS_SLOWAPI = False

# Try to import GZipMiddleware (optional)
try:
    from starlette.middleware.gzip import GZipMiddleware
    HAS_GZIP = True
except ImportError:
    try:
        from fastapi.middleware.gzip import GZipMiddleware
        HAS_GZIP = True
    except ImportError:
        HAS_GZIP = False

from database import engine, Base, ensure_schema_columns, validate_postgres_pgvector
from rate_limiter import limiter
from task_queue import start_queue_workers, stop_queue_workers
from routes import auth, workflows, agents, files, search, notifications, ws, observability, tasks, iam
import vector_store
from sqlalchemy import text


def _postgres_schema_ready() -> bool:
    """Single-connection check so warm-DB cold starts skip ~20 redundant DDL round-trips."""
    if os.getenv("FORCE_SCHEMA_SYNC", "").strip().lower() in {"1", "true", "yes"}:
        return False
    expected_tables = list(Base.metadata.tables.keys())
    try:
        with engine.connect() as conn:
            ready = conn.execute(
                text(
                    "SELECT ("
                    "  (SELECT COUNT(*) FROM information_schema.tables "
                    "   WHERE table_schema = 'public' AND table_name = ANY(:names)) = :expected_count"
                    ") AND EXISTS ("
                    "  SELECT 1 FROM information_schema.columns "
                    "  WHERE table_schema = 'public' AND table_name = 'queue_tasks' "
                    "  AND column_name = 'next_retry_at'"
                    ") AND EXISTS ("
                    "  SELECT 1 FROM information_schema.columns "
                    "  WHERE table_schema = 'public' AND table_name = 'documents' "
                    "  AND column_name = 'error_message'"
                    ") AND EXISTS ("
                    "  SELECT 1 FROM pg_indexes "
                    "  WHERE schemaname = 'public' AND tablename = 'document_chunks' "
                    "  AND indexname = 'document_chunks_embedding_hnsw'"
                    ")"
                ),
                {"names": expected_tables, "expected_count": len(expected_tables)},
            ).scalar()
            return bool(ready)
    except Exception:
        return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    skip_ddl = engine.dialect.name == "postgresql" and _postgres_schema_ready()
    if not skip_ddl:
        # Ensure pgvector extension exists on Postgres deployments before creating Vector columns.
        # Prefer Supabase's `extensions` schema when present to avoid `Extension in Public` warnings.
        if engine.dialect.name == "postgresql":
            try:
                with engine.begin() as conn:
                    has_ext_schema = conn.execute(
                        text("SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname = 'extensions')")
                    ).scalar()
                    if has_ext_schema:
                        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA extensions"))
                    else:
                        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            except Exception as exc:
                print(
                    f"[DB] Warning: could not ensure pgvector extension ({exc}). "
                    "If startup fails with 'type \"vector\" does not exist', run "
                    "'CREATE EXTENSION IF NOT EXISTS vector;' in your database SQL editor."
                )

        # Ensure database tables and additive columns exist at startup rather than at import time
        Base.metadata.create_all(bind=engine)
        ensure_schema_columns()

        if engine.dialect.name == "postgresql":
            try:
                vector_store.ensure_pgvector_hnsw_index(engine)
            except Exception as exc:
                print(f"[DB] Warning: could not create HNSW index on document_chunks: {exc}")
            try:
                with engine.begin() as conn:
                    for table_name in Base.metadata.tables.keys():
                        conn.execute(
                            text(f'ALTER TABLE public."{table_name}" ENABLE ROW LEVEL SECURITY')
                        )
            except Exception as exc:
                print(f"[DB] Note: could not enable RLS on public tables: {exc}")

    if engine.dialect.name == "postgresql":
        try:
            validate_postgres_pgvector(engine)
        except Exception as exc:
            print(f"[DB] Error validating Postgres/pgvector setup: {exc}")
            raise

    # Start persistent task queue workers
    await start_queue_workers()

    # Warm up FAISS vector index for SQLite deployments (Postgres uses pgvector directly)
    if engine.dialect.name != "postgresql":
        from database import SessionLocal
        db = SessionLocal()
        try:
            vector_store.warm_faiss_index(db)
        finally:
            db.close()

    try:
        yield
    finally:
        await stop_queue_workers()
        from workflow_engine import close_http_clients
        await close_http_clients()


app = FastAPI(
    title="AI Workflow Automation & Research Platform API",
    description="High-performance backend for workflow orchestration and multi-agent research.",
    version="1.0.0",
    lifespan=lifespan,
)

# Rate limiting middleware
app.state.limiter = limiter
if HAS_SLOWAPI:
    app.add_middleware(SlowAPIMiddleware)
    app.add_exception_handler(429, _rate_limit_exceeded_handler)

# Observability counters
_metrics_lock = threading.Lock()
app.state.request_count = 0
app.state.error_count = 0
app.state.total_response_time = 0.0
app.state.avg_response_time_ms = 0.0

# === PERFORMANCE MIDDLEWARE ===

# 1. GZIP compression for responses (reduces bandwidth) - optional
if HAS_GZIP:
    app.add_middleware(GZipMiddleware, minimum_size=1000)

# 2. CORS. A wildcard origin cannot be combined with credentials, so wildcards
#    are only used when credentials are explicitly not required.
_cors_env = os.getenv("CORS_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000,http://localhost:3000,http://127.0.0.1:3000")
_cors_origins = [origin.strip() for origin in _cors_env.split(",") if origin.strip()]
_allow_credentials = True
if "*" in _cors_origins:
    _allow_credentials = False
    if os.getenv("ENV", "development") != "development":
        print("[CORS] WARNING: wildcard origin configured; credentials disabled.")

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Total-Count", "X-Page-Size"],
    max_age=3600,  # Cache preflight for 1 hour
)

# 3. Request/Response buffering and timing middleware
@app.middleware("http")
async def add_response_headers_and_buffer(request: Request, call_next):
    """Add performance headers and track metrics."""
    start_time = time.time()
    with _metrics_lock:
        app.state.request_count += 1
    
    try:
        response = await call_next(request)
    except Exception as exc:
        with _metrics_lock:
            app.state.error_count += 1
        raise exc
    finally:
        process_time = time.time() - start_time
        with _metrics_lock:
            app.state.total_response_time += process_time
            app.state.avg_response_time_ms = (
                app.state.total_response_time / max(app.state.request_count, 1) * 1000
            )

    # Add performance headers
    response.headers["X-Process-Time"] = str(process_time)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"

    path = request.url.path
    if path.startswith("/api/"):
        # Authenticated API payloads must never be cached by shared proxies.
        response.headers["Cache-Control"] = "no-store"
    elif path.startswith("/assets/"):
        # Vite emits content-hashed filenames, so these are safe to pin.
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    else:
        # index.html must be revalidated so new builds are picked up.
        response.headers["Cache-Control"] = "no-cache"

    # Content-Security-Policy for the bundled SPA. Docs endpoints are skipped
    # because Swagger/ReDoc rely on inline scripts and a CDN bundle.
    docs_paths = {"/docs", "/redoc", "/docs/oauth2-redirect"}
    content_type = response.headers.get("content-type", "")
    if path not in docs_paths and content_type.startswith("text/html"):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "font-src 'self' data:; "
            "connect-src 'self' ws: wss:; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "form-action 'self'; "
            "frame-ancestors 'none'"
        )

    return response

from fastapi.staticfiles import StaticFiles

# Mount Routers under v1 API prefix
app.include_router(auth.router, prefix="/api/v1")
app.include_router(workflows.router, prefix="/api/v1")
app.include_router(agents.router, prefix="/api/v1")
app.include_router(files.router, prefix="/api/v1")
app.include_router(search.router, prefix="/api/v1")
app.include_router(notifications.router, prefix="/api/v1")
app.include_router(ws.router, prefix="/api/v1")
app.include_router(observability.router, prefix="/api/v1")
app.include_router(tasks.router, prefix="/api/v1")
app.include_router(iam.router, prefix="/api/v1")

# Mount static files for frontend (Must be mounted after API routes).
# Prefer the Vite build output; fall back to the source tree only in local dev.
frontend_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "../frontend"))
dist_dir = os.path.join(frontend_root, "dist")
is_dev = os.getenv("ENV", "development").lower() == "development"
frontend_dir = None
if os.getenv("FRONTEND_DIR"):
    frontend_dir = os.getenv("FRONTEND_DIR")
elif os.path.isdir(dist_dir):
    frontend_dir = dist_dir
elif is_dev:
    frontend_dir = frontend_root
    print("[FRONTEND] frontend/dist not found; run `npm run build` in frontend/ for the production bundle.")
else:
    print("[FRONTEND] ERROR: frontend/dist not found in non-development mode; static SPA not mounted.")
if frontend_dir and os.path.exists(frontend_dir):
    app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="static")

if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", 8000))
    # Keep one worker by default: the FAISS index, LLM/user/session caches and
    # the WebSocket registry are in-process, so extra workers each get their
    # own copy and search/notification results become inconsistent.
    workers = int(os.getenv("WORKERS", 1))
    reload_enabled = os.getenv("ENV", "development").lower() == "development"

    run_kwargs = {
        "host": "0.0.0.0",
        "port": port,
        "reload": reload_enabled,
        "limit_concurrency": 1000,
        "limit_max_requests": 10000,
        "timeout_keep_alive": 65,
        "access_log": reload_enabled,
    }
    if not reload_enabled:
        run_kwargs["workers"] = workers

    # Optimized uvicorn settings for maximum throughput
    uvicorn.run("main:app", **run_kwargs)
