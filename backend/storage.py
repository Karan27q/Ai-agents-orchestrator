"""
Pluggable file storage backend (Local filesystem or Supabase Object Storage).

Set ``STORAGE_BACKEND=supabase`` with ``SUPABASE_URL``,
``SUPABASE_SERVICE_ROLE_KEY``, and optional ``SUPABASE_STORAGE_BUCKET``
(default ``documents``) so uploaded files survive container redeploys.
"""

from contextlib import contextmanager
import os
import tempfile
from typing import Iterator, Optional
from urllib.parse import quote

import httpx

_SUPABASE_PREFIX = "supabase://"


def get_storage_backend_name() -> str:
    return (os.getenv("STORAGE_BACKEND") or "local").strip().lower()


def _supabase_config() -> tuple[str, str, str]:
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    bucket = (os.getenv("SUPABASE_STORAGE_BUCKET") or "documents").strip()
    if not url or not key or "your-project-ref" in url or "your_supabase" in key:
        raise RuntimeError(
            "STORAGE_BACKEND=supabase requires valid SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY."
        )
    return url, key, bucket


def _parse_supabase_uri(uri: str) -> tuple[str, str]:
    rest = uri[len(_SUPABASE_PREFIX):]
    bucket, _, obj_key = rest.partition("/")
    return bucket, obj_key


def save_file(
    object_key: str,
    data: bytes,
    content_type: str = "application/octet-stream",
    local_dir: Optional[str] = None,
) -> str:
    """Persist bytes to configured storage and return a locator string."""
    if get_storage_backend_name() == "supabase":
        base_url, service_key, bucket = _supabase_config()
        encoded_key = quote(object_key, safe="/")
        resp = httpx.post(
            f"{base_url}/storage/v1/object/{bucket}/{encoded_key}",
            headers={
                "Authorization": f"Bearer {service_key}",
                "apikey": service_key,
                "Content-Type": content_type or "application/octet-stream",
                "x-upsert": "true",
            },
            content=data,
            timeout=60.0,
        )
        if not resp.is_success:
            raise RuntimeError(f"Supabase Storage upload failed ({resp.status_code}): {resp.text[:200]}")
        return f"{_SUPABASE_PREFIX}{bucket}/{object_key}"

    target_dir = local_dir or os.getenv("UPLOAD_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "uploaded_files"
    )
    os.makedirs(target_dir, exist_ok=True)
    file_path = os.path.join(target_dir, object_key)
    with open(file_path, "wb") as f:
        f.write(data)
    return file_path


def exists(locator: str) -> bool:
    if not locator:
        return False
    if locator.startswith(_SUPABASE_PREFIX):
        return True
    return os.path.exists(locator)


def delete_file(locator: str) -> None:
    if not locator:
        return
    if locator.startswith(_SUPABASE_PREFIX):
        base_url, service_key, _ = _supabase_config()
        bucket, obj_key = _parse_supabase_uri(locator)
        encoded_key = quote(obj_key, safe="/")
        resp = httpx.delete(
            f"{base_url}/storage/v1/object/{bucket}/{encoded_key}",
            headers={"Authorization": f"Bearer {service_key}", "apikey": service_key},
            timeout=15.0,
        )
        if not resp.is_success and resp.status_code != 404:
            print(f"[STORAGE] Warning: Supabase delete failed ({resp.status_code}): {resp.text[:150]}")
        return

    if os.path.exists(locator):
        os.remove(locator)


@contextmanager
def open_local_copy(locator: str) -> Iterator[str]:
    """Yield a readable local filesystem path for extraction, cleaning up temp files."""
    if not locator.startswith(_SUPABASE_PREFIX):
        yield locator
        return

    base_url, service_key, _ = _supabase_config()
    bucket, obj_key = _parse_supabase_uri(locator)
    encoded_key = quote(obj_key, safe="/")
    resp = httpx.get(
        f"{base_url}/storage/v1/object/{bucket}/{encoded_key}",
        headers={"Authorization": f"Bearer {service_key}", "apikey": service_key},
        timeout=60.0,
    )
    if not resp.is_success:
        raise RuntimeError(f"Supabase Storage download failed ({resp.status_code}): {resp.text[:200]}")

    _, ext = os.path.splitext(obj_key)
    fd, tmp_path = tempfile.mkstemp(suffix=ext or ".bin")
    try:
        with os.fdopen(fd, "wb") as tmp_file:
            tmp_file.write(resp.content)
        yield tmp_path
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
