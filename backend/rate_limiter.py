import os

try:
    from slowapi import Limiter
    from slowapi.util import get_remote_address

    def get_client_ip(request) -> str:
        """Use X-Forwarded-For when running behind a trusted reverse proxy."""
        if os.getenv("TRUST_PROXY_HEADERS", "").strip().lower() in {"1", "true", "yes"}:
            xff = request.headers.get("x-forwarded-for", "")
            if xff:
                first_ip = xff.split(",")[0].strip()
                if first_ip:
                    return first_ip
        return get_remote_address(request)

    _storage_uri = os.getenv("RATE_LIMIT_STORAGE_URI", "").strip() or os.getenv("REDIS_URL", "").strip()
    limiter = Limiter(
        key_func=get_client_ip,
        storage_uri=_storage_uri or None,
    )
except ImportError as exc:
    if os.getenv("ENV", "development").strip().lower() != "development":
        raise RuntimeError("slowapi is required outside development for rate limiting.") from exc

    class DummyLimiter:
        def limit(self, *args, **kwargs):
            def decorator(func):
                return func
            return decorator

    limiter = DummyLimiter()
