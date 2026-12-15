"""
Multi-model and cross-provider LLM fallback orchestration.

Primary chain: Gemini models from ``error_handler.get_available_gemini_models()``.
Backup chain:  OpenAI-compatible REST endpoint configured via environment variables:
    BACKUP_LLM_API_KEY   - API key for backup provider (OpenAI, OpenRouter, Groq, etc.)
    BACKUP_LLM_BASE_URL  - Base URL (default: https://api.openai.com/v1)
    BACKUP_LLM_MODEL     - Default backup model (default: gpt-4o-mini)
    BACKUP_LLM_MODELS    - Optional comma-separated list of backup models
    BACKUP_LLM_TIMEOUT   - Request timeout in seconds (default: GEMINI_TIMEOUT or 120)
"""

import json
import os
import threading
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import httpx

import error_handler
import gemini_client
import llm_cache

DEFAULT_BACKUP_BASE_URL = "https://api.openai.com/v1"
DEFAULT_BACKUP_MODEL = "gpt-4o-mini"

_backup_client: Optional[httpx.Client] = None
_backup_client_lock = threading.Lock()


class BackupLLMError(RuntimeError):
    """Raised when an OpenAI-compatible backup LLM call fails."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


def get_backup_api_key() -> Optional[str]:
    val = os.getenv("BACKUP_LLM_API_KEY", "").strip()
    return val or None


def get_backup_base_url() -> str:
    val = os.getenv("BACKUP_LLM_BASE_URL", DEFAULT_BACKUP_BASE_URL).strip()
    return (val or DEFAULT_BACKUP_BASE_URL).rstrip("/")


def get_backup_models() -> List[str]:
    raw = os.getenv("BACKUP_LLM_MODELS", "").strip()
    if raw:
        return list(dict.fromkeys(m.strip() for m in raw.split(",") if m.strip()))
    single = os.getenv("BACKUP_LLM_MODEL", DEFAULT_BACKUP_MODEL).strip()
    return [single or DEFAULT_BACKUP_MODEL]


def is_backup_configured() -> bool:
    return bool(get_backup_api_key() and get_backup_models())


def any_provider_configured() -> bool:
    return gemini_client.is_configured() or is_backup_configured()


def _get_backup_client() -> httpx.Client:
    global _backup_client
    timeout = float(os.getenv("BACKUP_LLM_TIMEOUT", str(gemini_client.DEFAULT_TIMEOUT)))
    with _backup_client_lock:
        if _backup_client is None or _backup_client.is_closed:
            _backup_client = httpx.Client(
                timeout=timeout,
                headers={"Content-Type": "application/json"},
            )
        return _backup_client


def _build_openai_payload(
    prompt: str,
    model: str,
    system_instruction: str = "",
    stream: bool = False,
) -> Dict[str, Any]:
    messages: List[Dict[str, str]] = []
    if system_instruction:
        messages.append({"role": "system", "content": system_instruction})
    messages.append({"role": "user", "content": prompt})
    return {
        "model": model,
        "messages": messages,
        "stream": stream,
    }


def _raise_for_backup_response(response: httpx.Response) -> None:
    if response.is_success:
        return
    try:
        payload = response.json()
        err = payload.get("error")
        if isinstance(err, dict):
            message = err.get("message") or response.text
        else:
            message = str(err or response.text)
    except Exception:
        message = response.text
    raise BackupLLMError(
        f"Backup LLM API error {response.status_code}: {message}",
        status_code=response.status_code,
    )


def backup_generate_content(
    prompt: str,
    model: Optional[str] = None,
    system_instruction: str = "",
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
) -> str:
    """Single-shot text generation against an OpenAI-compatible ``/chat/completions`` endpoint."""
    key = api_key or get_backup_api_key()
    if not key:
        raise BackupLLMError("BACKUP_LLM_API_KEY is not set")

    target_model = model or get_backup_models()[0]
    url = f"{(base_url or get_backup_base_url()).rstrip('/')}/chat/completions"
    response = _get_backup_client().post(
        url,
        headers={"Authorization": f"Bearer {key}"},
        json=_build_openai_payload(prompt, target_model, system_instruction, stream=False),
    )
    _raise_for_backup_response(response)
    data = response.json()
    choices = data.get("choices") or []
    if not choices:
        raise BackupLLMError("Backup LLM returned no choices")
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    if not content:
        raise BackupLLMError("Backup LLM returned empty content")
    return str(content)


def backup_generate_content_stream(
    prompt: str,
    model: Optional[str] = None,
    system_instruction: str = "",
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
) -> Iterator[str]:
    """Stream text deltas from an OpenAI-compatible ``/chat/completions`` SSE endpoint."""
    key = api_key or get_backup_api_key()
    if not key:
        raise BackupLLMError("BACKUP_LLM_API_KEY is not set")

    target_model = model or get_backup_models()[0]
    url = f"{(base_url or get_backup_base_url()).rstrip('/')}/chat/completions"
    with _get_backup_client().stream(
        "POST",
        url,
        headers={"Authorization": f"Bearer {key}"},
        json=_build_openai_payload(prompt, target_model, system_instruction, stream=True),
    ) as response:
        if not response.is_success:
            response.read()
            _raise_for_backup_response(response)

        for line in response.iter_lines():
            if not line:
                continue
            if line.startswith("data:"):
                line = line[len("data:"):].strip()
            if not line or line == "[DONE]":
                continue
            try:
                chunk = json.loads(line)
            except json.JSONDecodeError:
                continue

            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            text = delta.get("content")
            if text:
                yield text


def _resolve_gemini_chain(preferred_model: Optional[str] = None) -> List[str]:
    chain = list(error_handler.get_available_gemini_models())
    if preferred_model:
        return list(dict.fromkeys([preferred_model, *chain]))
    return chain


def _iter_candidates(
    preferred_model: Optional[str] = None,
    gemini_api_key: Optional[str] = None,
) -> List[Tuple[str, str, str]]:
    """
    Build ordered (provider, model_name, cache_key) candidates.
    Gemini models come first when configured, followed by OpenAI-compatible backup models.
    """
    candidates: List[Tuple[str, str, str]] = []
    if gemini_api_key or gemini_client.is_configured():
        for m in _resolve_gemini_chain(preferred_model):
            candidates.append(("gemini", m, m))
    if is_backup_configured():
        for m in get_backup_models():
            candidates.append(("backup", m, f"backup:{m}"))
    return candidates


def _is_permanent_category(category: error_handler.ErrorCategory) -> bool:
    return category in (
        error_handler.ErrorCategory.AUTH_ERROR,
        error_handler.ErrorCategory.PERMANENT,
    )


def generate_with_fallback(
    prompt: str,
    system_instruction: str = "",
    preferred_model: Optional[str] = None,
    gemini_api_key: Optional[str] = None,
    log_fn: Optional[Callable[[str], None]] = None,
    organization_id: Optional[int] = None,
) -> Tuple[str, str, error_handler.ErrorCategory | None]:
    """
    Execute blocking text generation across Gemini fallbacks and optional backup provider.

    Returns: (text, provider_model_used, None) or raises the last exception with
    ``last_error_category`` / ``attempted_models`` attached.
    """
    def _log(msg: str) -> None:
        if log_fn:
            log_fn(msg)

    candidates = _iter_candidates(preferred_model, gemini_api_key=gemini_api_key)
    if not candidates:
        raise RuntimeError("No LLM providers configured.")

    last_error: Optional[Exception] = None
    last_category: Optional[error_handler.ErrorCategory] = None
    attempted: List[str] = []
    skip_gemini = False

    for provider, model_name, cache_key in candidates:
        if provider == "gemini" and skip_gemini:
            continue

        cached = llm_cache.get(cache_key, system_instruction, prompt, organization_id=organization_id)
        if cached is not None:
            _log(f"[CACHE HIT] Using cached response for {provider}:{model_name}")
            return cached, f"{provider}:{model_name}", None

        attempted.append(f"{provider}:{model_name}")
        _log(f"[LLM] Trying {provider} model: {model_name}")

        try:
            if provider == "gemini":
                kwargs: Dict[str, Any] = {"model": model_name}
                if system_instruction:
                    kwargs["system_instruction"] = system_instruction
                if gemini_api_key is not None:
                    kwargs["api_key"] = gemini_api_key
                text = gemini_client.generate_content(prompt, **kwargs)
            else:
                text = backup_generate_content(
                    prompt,
                    model=model_name,
                    system_instruction=system_instruction,
                )

            llm_cache.set(cache_key, system_instruction, prompt, text, organization_id=organization_id)
            _log(f"[SUCCESS] LLM response from {provider}:{model_name} ({len(text)} chars)")
            return text, f"{provider}:{model_name}", None

        except Exception as exc:
            last_error = exc
            category, description = error_handler.categorize_gemini_error(exc)
            last_category = category
            _log(f"[{category.value.upper()}] {provider}:{model_name}: {description}")

            if _is_permanent_category(category):
                if provider == "gemini":
                    # Auth/permanent error on Gemini: skip remaining Gemini models,
                    # but still allow cross-provider backup if configured.
                    skip_gemini = True
                    continue
                break

    assert last_error is not None
    setattr(last_error, "last_error_category", last_category)
    setattr(last_error, "attempted_models", attempted)
    raise last_error


def stream_with_fallback(
    prompt: str,
    system_instruction: str = "",
    preferred_model: Optional[str] = None,
    gemini_api_key: Optional[str] = None,
    log_fn: Optional[Callable[[str], None]] = None,
    organization_id: Optional[int] = None,
) -> Iterator[str]:
    """
    Stream text deltas across Gemini fallbacks and optional backup provider.

    Falls back to the next model/provider if a failure occurs before any token has
    been emitted to the caller. Once tokens are emitted, errors propagate directly
    so partial outputs are never spliced across providers.
    """
    def _log(msg: str) -> None:
        if log_fn:
            log_fn(msg)

    candidates = _iter_candidates(preferred_model, gemini_api_key=gemini_api_key)
    if not candidates:
        raise RuntimeError("No LLM providers configured.")

    last_error: Optional[Exception] = None
    skip_gemini = False

    for provider, model_name, cache_key in candidates:
        if provider == "gemini" and skip_gemini:
            continue

        cached = llm_cache.get(cache_key, system_instruction, prompt, organization_id=organization_id)
        if cached is not None:
            _log(f"[CACHE HIT] Using cached stream for {provider}:{model_name}")
            for i in range(0, len(cached), 64):
                yield cached[i : i + 64]
            return

        _log(f"[LLM STREAM] Trying {provider} model: {model_name}")
        emitted_parts: List[str] = []
        try:
            if provider == "gemini":
                kwargs: Dict[str, Any] = {"model": model_name}
                if system_instruction:
                    kwargs["system_instruction"] = system_instruction
                if gemini_api_key is not None:
                    kwargs["api_key"] = gemini_api_key
                stream_iter = gemini_client.generate_content_stream(prompt, **kwargs)
            else:
                stream_iter = backup_generate_content_stream(
                    prompt,
                    model=model_name,
                    system_instruction=system_instruction,
                )

            for chunk in stream_iter:
                if chunk:
                    emitted_parts.append(chunk)
                    yield chunk

            full_text = "".join(emitted_parts)
            if full_text:
                llm_cache.set(cache_key, system_instruction, prompt, full_text, organization_id=organization_id)
            return

        except Exception as exc:
            if emitted_parts:
                raise
            last_error = exc
            category, description = error_handler.categorize_gemini_error(exc)
            _log(f"[{category.value.upper()}] {provider}:{model_name}: {description}")
            if _is_permanent_category(category):
                if provider == "gemini":
                    skip_gemini = True
                    continue
                break

    if last_error is not None:
        raise last_error
