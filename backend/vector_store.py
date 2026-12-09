import hashlib
import os
import threading
from typing import Dict, List, Optional, Tuple

import numpy as np
from sqlalchemy.orm import Session, joinedload

try:
    import faiss
    HAS_FAISS = True
except ImportError:
    faiss = None
    HAS_FAISS = False

import gemini_client
import models

EMBED_DIM = gemini_client.EMBED_DIM

_index_lock = threading.RLock()
# Per-organization FAISS indexes so one tenant's corpus cannot crowd out another's.
_org_indexes: Dict[Optional[int], Tuple[object, List[int]]] = {}
_index_warmed = False


def _mock_embedding(text: str) -> np.ndarray:
    # Use deterministic SHA-256 instead of Python's per-process randomized hash().
    digest = hashlib.sha256(text.encode("utf-8", errors="ignore")).digest()
    seed = int.from_bytes(digest[:4], "big")
    state = np.random.RandomState(seed)
    vec = state.randn(EMBED_DIM)
    norm = np.linalg.norm(vec)
    return (vec / norm if norm > 0 else vec).astype(np.float32)


def _chunk_to_vec(embedding) -> np.ndarray:
    if isinstance(embedding, (bytes, bytearray)):
        return np.frombuffer(embedding, dtype=np.float32)
    return np.array(embedding, dtype=np.float32)


def get_embedding(text: str) -> np.ndarray:
  embeddings = get_embeddings_batch([text], task_type="RETRIEVAL_QUERY")
  return embeddings[0] if embeddings else _mock_embedding(text)


def get_embeddings_batch(
    texts: List[str], task_type: str = "RETRIEVAL_DOCUMENT"
) -> List[np.ndarray]:
    if not texts:
        return []

    if not gemini_client.is_configured():
        allow_mock = os.getenv("ALLOW_MOCK_EMBEDDINGS")
        if allow_mock is None:
            allow_mock = "true" if os.getenv("ENV", "development").lower() == "development" else "false"
        if allow_mock.strip().lower() in {"1", "true", "yes"}:
            return [_mock_embedding(t) for t in texts]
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


def reset_faiss_index():
    """Clear in-memory FAISS indexes (useful in tests or index rebuilds)."""
    global _index_warmed
    with _index_lock:
        _org_indexes.clear()
        _index_warmed = False


def rebuild_org_faiss_index(db: Session, organization_id: Optional[int]):
    """Rebuild the in-memory FAISS index for a single organization (e.g. after document deletion)."""
    if not HAS_FAISS or organization_id is None:
        return
    rows = (
        db.query(models.DocumentChunk)
        .join(models.Document, models.DocumentChunk.document_id == models.Document.id)
        .filter(models.Document.organization_id == organization_id)
        .all()
    )
    with _index_lock:
        if not rows:
            _org_indexes.pop(organization_id, None)
            return
        ids = [chunk.id for chunk in rows]
        vecs = [_chunk_to_vec(chunk.embedding) for chunk in rows]
        index = faiss.IndexFlatIP(EMBED_DIM)
        mat = np.array(vecs, dtype=np.float32)
        faiss.normalize_L2(mat)
        index.add(mat)
        _org_indexes[organization_id] = (index, ids)


def _ensure_org_index(org_id: Optional[int]):
    if org_id not in _org_indexes and HAS_FAISS:
        _org_indexes[org_id] = (faiss.IndexFlatIP(EMBED_DIM), [])
    return _org_indexes.get(org_id)


def _add_to_faiss_index(
    chunk_ids: List[int],
    vectors: List[np.ndarray],
    organization_id: Optional[int] = None,
):
    if not HAS_FAISS or not chunk_ids:
        return
    mat = np.array(vectors, dtype=np.float32)
    faiss.normalize_L2(mat)
    with _index_lock:
        entry = _ensure_org_index(organization_id)
        if entry is None:
            return
        index, id_map = entry
        index.add(mat)
        id_map.extend(chunk_ids)


def warm_faiss_index(db: Session):
    """Build per-organization FAISS indexes from existing chunks on startup."""
    if not HAS_FAISS:
        return
    global _index_warmed
    with _index_lock:
        if _index_warmed:
            return
        rows = (
            db.query(models.DocumentChunk, models.Document.organization_id)
            .join(models.Document, models.DocumentChunk.document_id == models.Document.id)
            .all()
        )
        _org_indexes.clear()
        grouped: Dict[Optional[int], Tuple[List[int], List[np.ndarray]]] = {}
        for chunk, org_id in rows:
            ids, vecs = grouped.setdefault(org_id, ([], []))
            ids.append(chunk.id)
            vecs.append(_chunk_to_vec(chunk.embedding))

        for org_id, (ids, vecs) in grouped.items():
            index = faiss.IndexFlatIP(EMBED_DIM)
            mat = np.array(vecs, dtype=np.float32)
            faiss.normalize_L2(mat)
            index.add(mat)
            _org_indexes[org_id] = (index, ids)
        _index_warmed = True


def store_chunk(db: Session, document_id: int, chunk_text: str):
    store_chunks_batch(db, document_id, [chunk_text])


def store_chunks_batch(
    db: Session,
    document_id: int,
    chunk_texts: List[str],
    organization_id: Optional[int] = None,
):
    texts = [t for t in chunk_texts if t.strip()]
    if not texts:
        return

    if organization_id is None:
        organization_id = (
            db.query(models.Document.organization_id)
            .filter(models.Document.id == document_id)
            .scalar()
        )

    embeddings = get_embeddings_batch(texts)
    is_sqlite = db.bind.dialect.name == "sqlite"
    new_chunks = []

    for text, emb_vec in zip(texts, embeddings):
        emb_value = emb_vec.tobytes() if is_sqlite else emb_vec.tolist()
        db_chunk = models.DocumentChunk(
            document_id=document_id,
            chunk_text=text,
            embedding=emb_value,
        )
        db.add(db_chunk)
        new_chunks.append((db_chunk, emb_vec))

    db.flush()
    chunk_ids = [c.id for c, _ in new_chunks]
    vectors = [v for _, v in new_chunks]
    db.commit()
    _add_to_faiss_index(chunk_ids, vectors, organization_id=organization_id)


def _search_faiss(
    db: Session,
    query_vec: np.ndarray,
    limit: int,
    document_id: Optional[int],
    organization_id: Optional[int],
) -> List[Tuple[models.DocumentChunk, float]]:
    if organization_id is None:
        return _search_bruteforce(db, query_vec, limit, document_id, organization_id=None)

    with _index_lock:
        if not _index_warmed:
            warm_faiss_index(db)
        entry = _org_indexes.get(organization_id)
        if not entry:
            return []
        index, id_map = entry
        if index.ntotal == 0:
            return []

        k = min(limit * 5 if document_id is not None else limit, index.ntotal)
        if document_id is not None:
            k = index.ntotal  # Ensure filtered document search never misses matches
        q = query_vec.reshape(1, -1).astype(np.float32)
        faiss.normalize_L2(q)
        scores, indices = index.search(q, k)

        candidates: List[Tuple[int, float]] = []
        for score, idx in zip(scores[0], indices[0]):
            if idx < 0 or idx >= len(id_map):
                continue
            candidates.append((id_map[idx], float(score)))

    if not candidates:
        return []

    candidate_ids = [cid for cid, _ in candidates]
    chunk_rows = (
        db.query(models.DocumentChunk)
        .options(joinedload(models.DocumentChunk.document))
        .join(models.Document, models.DocumentChunk.document_id == models.Document.id)
        .filter(
            models.DocumentChunk.id.in_(candidate_ids),
            models.Document.organization_id == organization_id,
        )
        .all()
    )
    chunk_by_id = {c.id: c for c in chunk_rows}

    results = []
    for cid, score in candidates:
        chunk = chunk_by_id.get(cid)
        if not chunk:
            continue
        if document_id is not None and chunk.document_id != document_id:
            continue
        results.append((chunk, score))
        if len(results) >= limit:
            break
    return results


def _search_bruteforce(
    db: Session,
    query_vec: np.ndarray,
    limit: int,
    document_id: Optional[int],
    organization_id: Optional[int] = None,
) -> List[Tuple[models.DocumentChunk, float]]:
    q = (
        db.query(models.DocumentChunk)
        .options(joinedload(models.DocumentChunk.document))
        .join(models.Document, models.DocumentChunk.document_id == models.Document.id)
    )
    if organization_id is not None:
        q = q.filter(models.Document.organization_id == organization_id)
    if document_id is not None:
        q = q.filter(models.DocumentChunk.document_id == document_id)
    chunks = q.all()
    if not chunks:
        return []

    results = []
    norm_q = np.linalg.norm(query_vec)
    for chunk in chunks:
        chunk_vec = _chunk_to_vec(chunk.embedding)
        norm_c = np.linalg.norm(chunk_vec)
        similarity = 0.0
        if norm_q > 0 and norm_c > 0:
            similarity = float(np.dot(query_vec, chunk_vec) / (norm_q * norm_c))
        results.append((chunk, similarity))

    results.sort(key=lambda x: x[1], reverse=True)
    return results[:limit]


def search_semantic(
    db: Session,
    query: str,
    limit: int = 5,
    document_id: Optional[int] = None,
    organization_id: Optional[int] = None,
) -> List[Tuple[models.DocumentChunk, float]]:
    query_vec = get_embedding(query)

    if db.bind.dialect.name == "postgresql":
        q = (
            db.query(models.DocumentChunk)
            .options(joinedload(models.DocumentChunk.document))
            .join(models.Document, models.DocumentChunk.document_id == models.Document.id)
        )
        if organization_id is not None:
            q = q.filter(models.Document.organization_id == organization_id)
        if document_id is not None:
            q = q.filter(models.DocumentChunk.document_id == document_id)
        chunks = (
            q.order_by(models.DocumentChunk.embedding.cosine_distance(query_vec.tolist()))
            .limit(limit)
            .all()
        )
        results = []
        norm_q = np.linalg.norm(query_vec)
        for chunk in chunks:
            chunk_vec = np.array(chunk.embedding, dtype=np.float32)
            norm_c = np.linalg.norm(chunk_vec)
            sim = float(np.dot(query_vec, chunk_vec) / (norm_q * norm_c)) if norm_q and norm_c else 0.0
            results.append((chunk, sim))
        return results

    if HAS_FAISS:
        return _search_faiss(db, query_vec, limit, document_id, organization_id)

    return _search_bruteforce(db, query_vec, limit, document_id, organization_id)
