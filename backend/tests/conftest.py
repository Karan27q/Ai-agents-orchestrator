import os
import sys
import tempfile
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Configure isolated test environment BEFORE any backend module imports database/auth/gemini_client
_TEST_TMP_DIR = Path(tempfile.mkdtemp(prefix="agentics_pytest_"))
_TEST_DB_FILE = _TEST_TMP_DIR / "test_suite.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_FILE}"
os.environ["ENV"] = "development"
os.environ["JWT_SECRET"] = "test-only-jwt-secret-key-at-least-32-chars"
os.environ["GEMINI_API_KEY"] = ""
os.environ["ALLOW_MOCK_EMBEDDINGS"] = "true"


@pytest.fixture(scope="session")
def test_db_path():
    return _TEST_DB_FILE


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import auth
    import database
    import vector_store
    from main import app
    from routes import files as files_route
    from fastapi.testclient import TestClient

    # Prevent load_dotenv() inside main.py from re-enabling a live API key from .env
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("ALLOW_MOCK_EMBEDDINGS", "true")

    # Isolate uploaded files per test
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(files_route, "UPLOAD_DIR", str(upload_dir))

    database.Base.metadata.drop_all(bind=database.engine)
    database.Base.metadata.create_all(bind=database.engine)
    auth.UserCache.clear()
    vector_store.reset_faiss_index()
    from rate_limiter import limiter
    if hasattr(limiter, "reset"):
        limiter.reset()

    with TestClient(app) as test_client:
        yield test_client
