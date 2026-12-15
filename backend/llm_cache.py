from collections import OrderedDict
import hashlib
import os
import threading
import time
from typing import Optional

_cache: "OrderedDict[str, tuple[str, float]]" = OrderedDict()
_lock = threading.RLock()
TTL = int(os.getenv("LLM_CACHE_TTL", "3600"))
MAX_ENTRIES = int(os.getenv("LLM_CACHE_MAX_ENTRIES", "1000"))


def _key(
    model: str,
    system_instruction: str,
    prompt: str,
    organization_id: Optional[int] = None,
    extra: str = "",
) -> str:
    org_scope = f"org:{organization_id}" if organization_id is not None else "global"
    raw = f"{org_scope}|{model}|{extra}|{system_instruction}|{prompt}"
    return hashlib.sha256(raw.encode()).hexdigest()


def get(
    model: str,
    system_instruction: str,
    prompt: str,
    organization_id: Optional[int] = None,
    extra: str = "",
) -> Optional[str]:
    k = _key(model, system_instruction, prompt, organization_id=organization_id, extra=extra)
    with _lock:
        if k in _cache:
            value, ts = _cache[k]
            if time.time() - ts < TTL:
                _cache.move_to_end(k)
                return value
            del _cache[k]
    return None


def set(
    model: str,
    system_instruction: str,
    prompt: str,
    response: str,
    organization_id: Optional[int] = None,
    extra: str = "",
) -> None:
    k = _key(model, system_instruction, prompt, organization_id=organization_id, extra=extra)
    with _lock:
        _cache[k] = (response, time.time())
        _cache.move_to_end(k)
        while len(_cache) > MAX_ENTRIES:
            _cache.popitem(last=False)
