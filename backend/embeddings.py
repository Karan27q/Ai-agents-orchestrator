"""
Unified embeddings provider abstraction.

Decouples vector dimensionality (``EMBED_DIM``) and embedding calls from any
single LLM vendor so ``models.py`` and ``vector_store.py`` do not depend
directly on ``gemini_client``.

Supported ``EMBED_PROVIDER`` values:
    - ``hf`` (Hugging Face Inference Providers, default ``BAAI/bge-base-en-v1.5``)
    - ``gemini`` (Google Gemini embeddings)
"""

import hashlib
import os
from typing import List, Optional

import numpy as np

import gemini_client
import hf_client

EMBED_DIM = int(os.getenv("EMBED_DIM") or os.getenv("GEMINI_EMBED_DIM") or "768")
EMBED_PROVIDER = (os.getenv("EMBED_PROVIDER") or "hf").strip().lower()


def get_embed_provider() -> str:
    """Resolve the active embedding provider ('hf' or 'gemini')."""
    explicit = os.getenv("EMBED_PROVIDER", "").strip().lower()
    if explicit and explicit != "auto":
        if explicit not in {"hf", "gemini"}:
            raise ValueError(
                f"Unsupported EMBED_PROVIDER '{explicit}'. Expected 'hf' or 'gemini'."
            )
        return explicit

    if hf_client.is_configured():
        return "hf"
    if gemini_client.is_configured():
        return "gemini"
    return "hf"


def is_configured() -> bool:
    """Return True if the selected embedding provider has credentials configured."""
    provider = get_embed_provider()
    if provider == "hf":
        return hf_client.is_configured()
    return gemini_client.is_configured()


def _allow_mock_embeddings() -> bool:
    allow_mock = os.getenv("ALLOW_MOCK_EMBEDDINGS")
    if allow_mock is None:
        allow_mock = "true" if os.getenv("ENV", "development").lower() == "development" else "false"
    return allow_mock.strip().lower() in {"1", "true", "yes"}


def mock_embedding(text: str) -> np.ndarray:
    """Deterministic local fallback vector for unconfigured development/testing."""
    digest = hashlib.sha256(text.encode("utf-8", errors="ignore")).digest()
    seed = int.from_bytes(digest[:4], "big")
    state = np.random.RandomState(seed)
    vec = state.randn(EMBED_DIM)
    norm = np.linalg.norm(vec)
    return (vec / norm if norm > 0 else vec).astype(np.float32)


def get_embeddings_batch(
    texts: List[str],
    task_type: str = "RETRIEVAL_DOCUMENT",
) -> List[np.ndarray]:
    """Embed a batch of texts using the configured provider; fail loudly on API errors."""
    if not texts:
        return []

    provider = get_embed_provider()

    if provider == "hf":
        if not hf_client.is_configured():
            if _allow_mock_embeddings():
                return [mock_embedding(t) for t in texts]
            raise RuntimeError("HF_TOKEN is not configured and mock embeddings are disabled.")

        is_query = task_type.upper() == "RETRIEVAL_QUERY"
        vectors = hf_client.embed_texts(texts, is_query=is_query)
        return [np.array(v, dtype=np.float32) for v in vectors]

    # Gemini provider
    if not gemini_client.is_configured():
        if _allow_mock_embeddings():
            return [mock_embedding(t) for t in texts]
        raise RuntimeError("GEMINI_API_KEY is not configured and mock embeddings are disabled.")

    last_error: Optional[Exception] = None
    for model_name in gemini_client.get_available_embed_models():
        try:
            vectors = gemini_client.embed_texts(
                texts, model=model_name, task_type=task_type, dimensions=EMBED_DIM
            )
            return [np.array(v, dtype=np.float32) for v in vectors]
        except Exception as exc:
            last_error = exc
            status_code = getattr(exc, "status_code", None)
            err_lower = str(exc).lower()
            if status_code == 404 or "not found" in err_lower or "not supported" in err_lower:
                continue
            raise

    assert last_error is not None
    raise last_error


def get_embedding(text: str) -> np.ndarray:
    """Embed a single retrieval query."""
    embeddings = get_embeddings_batch([text], task_type="RETRIEVAL_QUERY")
    return embeddings[0] if embeddings else mock_embedding(text)
