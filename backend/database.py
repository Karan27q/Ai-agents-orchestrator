import os
import socket
from urllib.parse import parse_qs, urlparse
from sqlalchemy import create_engine, event, pool, text
from sqlalchemy.orm import declarative_base, sessionmaker
from contextlib import contextmanager

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))

DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("SUPABASE_DB_URL")
if DATABASE_URL and DATABASE_URL.startswith("postgres://"):
    # SQLAlchemy prefers the modern postgresql URL scheme
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

# Fall back to a local SQLite file in backend/ when no hosted DB is configured.
if not DATABASE_URL:
    _default_sqlite_path = os.path.join(_BACKEND_DIR, "orchestrator.db").replace("\\", "/")
    DATABASE_URL = f"sqlite:///{_default_sqlite_path}"


def _resolve_ipv4_hostaddr(host: str, port: int) -> str | None:
    """Return an IPv4 address for host when available; warn clearly if host is IPv6-only."""
    try:
        ipv4_info = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        if ipv4_info:
            return ipv4_info[0][4][0]
    except socket.gaierror:
        try:
            ipv6_info = socket.getaddrinfo(host, port, socket.AF_INET6, socket.SOCK_STREAM)
            if ipv6_info:
                print(
                    f"[DB] ERROR: PostgreSQL host '{host}' has only IPv6 addresses (no IPv4 A record). "
                    "Render containers lack outbound IPv6 routing. For Supabase, switch DATABASE_URL "
                    "from the Direct connection (db.<ref>.supabase.co) to the Session Pooler URL "
                    "(aws-0-<region>.pooler.supabase.com:5432)."
                )
        except socket.gaierror:
            pass
    return None


def _postgres_connect_args(db_url: str) -> dict:
    """Configure SSL and prefer IPv4 for hosted Postgres (Render / Supabase)."""
    args: dict = {}
    parsed = urlparse(db_url)
    query_params = parse_qs(parsed.query)
    host = (parsed.hostname or "").lower()
    port = parsed.port or 5432

    explicit_ssl = os.getenv("DB_SSLMODE", "").strip()
    if explicit_ssl:
        args["sslmode"] = explicit_ssl
    elif "sslmode" not in query_params:
        if host and host not in {"localhost", "127.0.0.1", "::1"} and not host.endswith(".internal"):
            if (
                host.endswith(".render.com")
                or host.endswith(".supabase.co")
                or host.endswith(".supabase.com")
                or (os.getenv("ENV", "development").lower() != "development" and "." in host)
            ):
                args["sslmode"] = "require"

    # Prefer IPv4 hostaddr on dual-stack hosts so platforms without IPv6 routing (e.g. Render)
    # do not attempt IPv6 first.
    if (
        host
        and "hostaddr" not in query_params
        and os.getenv("DB_PREFER_IPV4", "true").strip().lower() in {"1", "true", "yes"}
    ):
        ipv4 = _resolve_ipv4_hostaddr(host, port)
        if ipv4:
            args["hostaddr"] = ipv4

    return args


# Connection pooling configuration - CRITICAL for throughput
connect_args = {}
pooling_config = {}

if DATABASE_URL.startswith("sqlite"):
    connect_args = {"check_same_thread": False, "timeout": 30}
    if ":memory:" in DATABASE_URL:
        # In-memory SQLite requires StaticPool so all sessions see the same DB.
        pooling_config = {
            "poolclass": pool.StaticPool,
            "pool_pre_ping": True,
            "echo_pool": False,
        }
    else:
        # File-backed WAL SQLite must NOT share a single StaticPool connection across
        # concurrent threads/tasks, otherwise one session's close/rollback aborts another's.
        pooling_config = {
            "poolclass": pool.NullPool,
            "echo_pool": False,
        }
else:
    # PostgreSQL/MySQL: Use QueuePool sized safely for Render / Supabase connection limits.
    if DATABASE_URL.startswith("postgresql"):
        connect_args = _postgres_connect_args(DATABASE_URL)
    pooling_config = {
        "pool_size": int(os.getenv("DB_POOL_SIZE", "5")),
        "max_overflow": int(os.getenv("DB_MAX_OVERFLOW", "10")),
        "pool_recycle": int(os.getenv("DB_POOL_RECYCLE", "1800")),
        "pool_pre_ping": True,     # Test connections before use
        "echo_pool": False,
    }

engine = create_engine(
    DATABASE_URL,
    connect_args=connect_args,
    **pooling_config,
    echo=False,
    query_cache_size=500,
)

# Supabase installs pgvector into the `extensions` schema by default; ensure
# every pooled Postgres connection includes `extensions` in search_path so
# `VECTOR(768)` and pgvector operators resolve cleanly.
if DATABASE_URL.startswith("postgresql"):
    @event.listens_for(engine, "connect")
    def set_postgres_search_path(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("SET search_path TO public, extensions")
            if not getattr(dbapi_connection, "autocommit", False):
                dbapi_connection.commit()
        except Exception:
            try:
                if not getattr(dbapi_connection, "autocommit", False):
                    dbapi_connection.rollback()
            except Exception:
                pass
        finally:
            cursor.close()

# Configure SQLite specific settings: WAL mode and aggressive caching
if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        # WAL mode for concurrent read/write
        cursor.execute("PRAGMA journal_mode=WAL")
        # NORMAL sync mode for better write throughput
        cursor.execute("PRAGMA synchronous=NORMAL")
        # Enforce foreign key constraints
        cursor.execute("PRAGMA foreign_keys=ON")
        # Increase cache to 64MB (negative value = KiB)
        cursor.execute("PRAGMA cache_size=-65536")
        # Increase temp store for complex queries
        cursor.execute("PRAGMA temp_store=MEMORY")
        # Enable memory-mapped I/O
        cursor.execute("PRAGMA mmap_size=268435456")
        # Optimize write-ahead logging
        cursor.execute("PRAGMA wal_autocheckpoint=1000")
        cursor.close()

    def _sqlite_db_path() -> str:
        if DATABASE_URL.startswith("sqlite:///"):
            return os.path.abspath(DATABASE_URL.replace("sqlite:///", ""))
        return os.path.abspath(DATABASE_URL.replace("sqlite://", ""))

    def _sqlite_column_exists(connection, table_name: str, column_name: str) -> bool:
        result = connection.execute(text(f"PRAGMA table_info({table_name})")).mappings().all()
        return any(row["name"] == column_name for row in result)

    def _ensure_sqlite_schema():
        db_path = _sqlite_db_path()
        if not os.path.exists(db_path):
            return

        with engine.begin() as conn:
            if conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='users' LIMIT 1")).fetchone():
                if not _sqlite_column_exists(conn, "users", "email_verified"):
                    conn.execute(text("ALTER TABLE users ADD COLUMN email_verified BOOLEAN DEFAULT 0"))
                if not _sqlite_column_exists(conn, "users", "mfa_enabled"):
                    conn.execute(text("ALTER TABLE users ADD COLUMN mfa_enabled BOOLEAN DEFAULT 0"))
            if conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='agent_tasks' LIMIT 1")).fetchone():
                if not _sqlite_column_exists(conn, "agent_tasks", "updated_at"):
                    conn.execute(text("ALTER TABLE agent_tasks ADD COLUMN updated_at DATETIME"))
                if not _sqlite_column_exists(conn, "agent_tasks", "organization_id"):
                    conn.execute(text("ALTER TABLE agent_tasks ADD COLUMN organization_id INTEGER REFERENCES organizations(id) ON DELETE CASCADE"))
                if not _sqlite_column_exists(conn, "agent_tasks", "created_by"):
                    conn.execute(text("ALTER TABLE agent_tasks ADD COLUMN created_by INTEGER REFERENCES users(id) ON DELETE SET NULL"))
            if conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='documents' LIMIT 1")).fetchone():
                if not _sqlite_column_exists(conn, "documents", "error_message"):
                    conn.execute(text("ALTER TABLE documents ADD COLUMN error_message TEXT"))
                if not _sqlite_column_exists(conn, "documents", "organization_id"):
                    conn.execute(text("ALTER TABLE documents ADD COLUMN organization_id INTEGER REFERENCES organizations(id) ON DELETE CASCADE"))
                    conn.execute(text(
                        "UPDATE documents SET organization_id = ("
                        "SELECT users.organization_id FROM users WHERE users.id = documents.owner_id"
                        ") WHERE organization_id IS NULL"
                    ))
            if conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='queue_tasks' LIMIT 1")).fetchone():
                if not _sqlite_column_exists(conn, "queue_tasks", "organization_id"):
                    conn.execute(text("ALTER TABLE queue_tasks ADD COLUMN organization_id INTEGER REFERENCES organizations(id) ON DELETE CASCADE"))
                    conn.execute(text(
                        "UPDATE queue_tasks SET organization_id = ("
                        "SELECT documents.organization_id FROM documents WHERE documents.id = queue_tasks.document_id"
                        ") WHERE organization_id IS NULL AND document_id IS NOT NULL"
                    ))
                    conn.execute(text(
                        "UPDATE queue_tasks SET organization_id = ("
                        "SELECT workflows.organization_id FROM workflow_runs "
                        "JOIN workflows ON workflows.id = workflow_runs.workflow_id "
                        "WHERE workflow_runs.id = queue_tasks.workflow_run_id"
                        ") WHERE organization_id IS NULL AND workflow_run_id IS NOT NULL"
                    ))
                if not _sqlite_column_exists(conn, "queue_tasks", "created_by"):
                    conn.execute(text("ALTER TABLE queue_tasks ADD COLUMN created_by INTEGER REFERENCES users(id) ON DELETE SET NULL"))
                if not _sqlite_column_exists(conn, "queue_tasks", "next_retry_at"):
                    conn.execute(text("ALTER TABLE queue_tasks ADD COLUMN next_retry_at DATETIME"))

    _ensure_sqlite_schema()

def ensure_schema_columns():
    """Idempotently add new columns to existing SQLite or PostgreSQL tables."""
    if DATABASE_URL.startswith("sqlite"):
        _ensure_sqlite_schema()
        return

    with engine.begin() as conn:
        if conn.execute(text("SELECT to_regclass('public.users')")).scalar():
            conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified BOOLEAN DEFAULT FALSE"))
            conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_enabled BOOLEAN DEFAULT FALSE"))
        if conn.execute(text("SELECT to_regclass('public.documents')")).scalar():
            conn.execute(text("ALTER TABLE documents ADD COLUMN IF NOT EXISTS error_message TEXT"))
            conn.execute(text("ALTER TABLE documents ADD COLUMN IF NOT EXISTS organization_id INTEGER REFERENCES organizations(id) ON DELETE CASCADE"))
            conn.execute(text(
                "UPDATE documents SET organization_id = users.organization_id "
                "FROM users WHERE users.id = documents.owner_id AND documents.organization_id IS NULL"
            ))
        if conn.execute(text("SELECT to_regclass('public.agent_tasks')")).scalar():
            conn.execute(text("ALTER TABLE agent_tasks ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP"))
            conn.execute(text("ALTER TABLE agent_tasks ADD COLUMN IF NOT EXISTS organization_id INTEGER REFERENCES organizations(id) ON DELETE CASCADE"))
            conn.execute(text("ALTER TABLE agent_tasks ADD COLUMN IF NOT EXISTS created_by INTEGER REFERENCES users(id) ON DELETE SET NULL"))
        if conn.execute(text("SELECT to_regclass('public.queue_tasks')")).scalar():
            conn.execute(text("ALTER TABLE queue_tasks ADD COLUMN IF NOT EXISTS organization_id INTEGER REFERENCES organizations(id) ON DELETE CASCADE"))
            conn.execute(text("ALTER TABLE queue_tasks ADD COLUMN IF NOT EXISTS created_by INTEGER REFERENCES users(id) ON DELETE SET NULL"))
            conn.execute(text("ALTER TABLE queue_tasks ADD COLUMN IF NOT EXISTS next_retry_at TIMESTAMP"))


def validate_postgres_pgvector(db_engine=None) -> bool:
    """Verify Postgres connectivity and confirm the pgvector extension is installed."""
    target_engine = db_engine or engine
    if target_engine.dialect.name != "postgresql":
        return True
    with target_engine.connect() as conn:
        conn.execute(text("SELECT 1"))
        has_vector = conn.execute(
            text("SELECT EXISTS(SELECT 1 FROM pg_extension WHERE extname = 'vector')")
        ).scalar()
        if not has_vector:
            raise RuntimeError(
                "PostgreSQL 'vector' extension (pgvector) is not installed. "
                "Run 'CREATE EXTENSION IF NOT EXISTS vector;' in the Supabase SQL Editor."
            )
    return True


SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
    expire_on_commit=False,
)

Base = declarative_base()

def get_db():
    """Dependency for FastAPI to inject database sessions."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

@contextmanager
def get_db_context():
    """Context manager for manual session management."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
