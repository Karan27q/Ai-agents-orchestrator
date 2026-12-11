"""
Minimal Hugging Face embeddings client built directly on ``httpx``.

Targets the Hugging Face Inference Providers OpenAI-compatible ``/v1/embeddings``
router by default (with support for model-specific feature-extraction endpoints),
using ``BAAI/bge-base-en-v1.5`` (768 dimensions).

Public surface:
    is_configured()  -> bool
    embed_texts(...) -> List[List[float]]
"""

import os
import threading
from typing import Any, Dict, List, Optional

import httpx

DEFAULT_URL = os.getenv("HF_EMBED_URL", "https://router.huggingface.co/v1/embeddings")
DEFAULT_MODEL = os.getenv("HF_EMBED_MODEL", "BAAI/bge-base-en-v1.5")
EMBED_DIM = int(os.getenv("EMBED_DIM") or os.getenv("GEMINI_EMBED_DIM") or "768")
EMBED_BATCH_SIZE = int(os.getenv("HF_EMBED_BATCH_SIZE", "32"))
DEFAULT_TIMEOUT = float(os.getenv("HF_TIMEOUT", "60"))

# Retrieval instruction required by BGE models for queries ONLY; documents are embedded raw.
QUERY_INSTRUCTION = "Represent this sentence for searching relevant passages: "

_client: Optional[httpx.Client] = None
_client_lock = threading.Lock()


class HFEmbeddingError(RuntimeError):
    """Raised for transport failures, auth errors, or invalid HF embedding responses."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


def get_api_token() -> Optional[str]:
    return (
        os.getenv("HF_TOKEN")
        or os.getenv("HUGGINGFACE_API_KEY")
        or os.getenv("HF_API_KEY")
        or None
    )


def is_configured() -> bool:
    return bool(get_api_token())


def get_embed_model() -> str:
    return (os.getenv("HF_EMBED_MODEL") or DEFAULT_MODEL).strip() or DEFAULT_MODEL


def get_embed_url() -> str:
    return (os.getenv("HF_EMBED_URL") or DEFAULT_URL).strip() or DEFAULT_URL


def _get_client() -> httpx.Client:
    global _client
    with _client_lock:
        if _client is None or _client.is_closed:
            _client = httpx.Client(
                timeout=DEFAULT_TIMEOUT,
                headers={"Content-Type": "application/json"},
            )
        return _client


def _raise_for_response(response: httpx.Response) -> None:
    if response.is_success:
        return
    try:
        payload = response.json()
        err = payload.get("error")
        if isinstance(err, dict):
            message = err.get("message") or response.text
        elif err:
            message = str(err)
        else:
            message = payload.get("message") or response.text
    except Exception:
        message = response.text
    raise HFEmbeddingError(
        f"Hugging Face API error {response.status_code}: {message}",
        status_code=response.status_code,
    )


def _is_openai_compatible_endpoint(url: str) -> bool:
    cleaned = url.rstrip("/").lower()
    return cleaned.endswith("/v1/embeddings") or "/v1/embeddings" in cleaned


def _extract_vectors(payload: Any, expected_count: int) -> List[List[float]]:
    vectors: List[List[float]]
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        items = sorted(
            payload["data"],
            key=lambda item: item.get("index", 0) if isinstance(item, dict) else 0,
        )
        vectors = [item["embedding"] for item in items if isinstance(item, dict) and "embedding" in item]
    elif isinstance(payload, list):
        if expected_count == 1 and payload and isinstance(payload[0], (int, float)):
            vectors = [payload]
        else:
            vectors = payload
    else:
        raise HFEmbeddingError("Unexpected Hugging Face embeddings response format.")

    if len(vectors) != expected_count:
        raise HFEmbeddingError(
            f"Hugging Face returned {len(vectors)} embeddings for {expected_count} inputs."
        )

    parsed: List[List[float]] = []
    for vec in vectors:
        if not isinstance(vec, list) or not vec:
            raise HFEmbeddingError("Hugging Face returned an empty or malformed embedding vector.")
        if EMBED_DIM > 0 and len(vec) != EMBED_DIM:
            raise HFEmbeddingError(
                f"Embedding dimension mismatch: expected {EMBED_DIM}, got {len(vec)}."
            )
        parsed.append([float(x) for x in vec])
    return parsed


def embed_texts(
    texts: List[str],
    model: Optional[str] = None,
    is_query: bool = False,
    batch_size: Optional[int] = None,
    api_token: Optional[str] = None,
    endpoint_url: Optional[str] = None,
) -> List[List[float]]:
    """
    Embed a list of strings using Hugging Face Inference Providers.

    When ``is_query=True``, prepends the BGE retrieval instruction to each input.
    Documents (``is_query=False``) are embedded raw. Fails loudly on any error.
    """
    if not texts:
        return []

    token = api_token or get_api_token()
    if not token:
        raise HFEmbeddingError("HF_TOKEN is not set.")

    model_name = (model or get_embed_model()).strip()
    url = (endpoint_url or get_embed_url()).strip()
    effective_batch_size = max(1, int(batch_size or EMBED_BATCH_SIZE))
    headers = {"Authorization": f"Bearer {token}"}

    prepared_texts = [
        f"{QUERY_INSTRUCTION}{text}" if is_query else text
        for text in texts
    ]

    all_vectors: List[List[float]] = []
    client = _get_client()

    for start in range(0, len(prepared_texts), effective_batch_size):
        batch = prepared_texts[start : start + effective_batch_size]
        if _is_openai_compatible_endpoint(url):
            body: Dict[str, Any] = {"model": model_name, "input": batch}
        else:
            body = {"inputs": batch}

        try:
            response = client.post(url, headers=headers, json=body)
        except httpx.HTTPError as exc:
            raise HFEmbeddingError(f"Hugging Face request failed: {exc}") from exc

        _raise_for_response(response)
        try:
            payload = response.json()
        except ValueError as exc:
            raise HFEmbeddingError("Hugging Face returned invalid JSON.") from exc

        all_vectors.extend(_extract_vectors(payload, len(batch)))

    return all_vectors
