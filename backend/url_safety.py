"""
Outbound URL validation and SSRF protection for workflow nodes and webhooks.
"""

import ipaddress
import os
import socket
from typing import Optional
from urllib.parse import urljoin, urlparse

import httpx


class UnsafeURLError(ValueError):
    """Raised when an outbound URL fails SSRF safety checks."""


def _allow_private_urls() -> bool:
    return os.getenv("ALLOW_PRIVATE_URLS", "").strip().lower() in {"1", "true", "yes"}


def _is_forbidden_ip(ip_obj: ipaddress._BaseAddress) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_forbidden_ip(ip_obj.ipv4_mapped)
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


def validate_outbound_url(url: str) -> str:
    """
    Validate that an outbound URL uses http(s) and does not resolve to
    loopback, private, link-local, metadata, or reserved IP ranges.
    """
    if not url or not isinstance(url, str):
        raise UnsafeURLError("URL must be a non-empty string.")

    cleaned = url.strip()
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise UnsafeURLError(f"Unsupported URL scheme '{scheme}'. Only http and https are allowed.")

    hostname = parsed.hostname
    if not hostname:
        raise UnsafeURLError("URL must include a valid hostname.")

    if _allow_private_urls():
        return cleaned

    lower_host = hostname.lower().rstrip(".")
    if lower_host in {"localhost", "metadata.google.internal"} or lower_host.endswith(".localhost"):
        raise UnsafeURLError(f"Blocked forbidden hostname '{hostname}'.")

    # Direct IP literal check
    try:
        literal_ip = ipaddress.ip_address(hostname)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_forbidden_ip(literal_ip):
            raise UnsafeURLError(f"Blocked non-public IP address '{hostname}'.")
        return cleaned

    # DNS resolution check
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        addr_info = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise UnsafeURLError(f"Could not resolve hostname '{hostname}': {exc}") from exc

    if not addr_info:
        raise UnsafeURLError(f"Hostname '{hostname}' did not resolve to any addresses.")

    for entry in addr_info:
        ip_str = entry[4][0]
        # Strip IPv6 scope ID if present
        ip_str = ip_str.split("%", 1)[0]
        ip_obj = ipaddress.ip_address(ip_str)
        if _is_forbidden_ip(ip_obj):
            raise UnsafeURLError(
                f"Blocked outbound request: '{hostname}' resolved to restricted address '{ip_str}'."
            )

    return cleaned


async def safe_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_redirects: int = 3,
    **kwargs,
) -> httpx.Response:
    """
    Execute an outbound HTTP request with SSRF validation on the initial URL
    and every redirect hop.
    """
    current_url = validate_outbound_url(url)
    current_method = method.upper()
    request_kwargs = dict(kwargs)
    request_kwargs["follow_redirects"] = False

    for _ in range(max_redirects + 1):
        response = await client.request(current_method, current_url, **request_kwargs)
        if response.is_redirect and "location" in response.headers:
            location = response.headers["location"]
            next_url = urljoin(current_url, location)
            current_url = validate_outbound_url(next_url)
            if response.status_code in {301, 302, 303} and current_method not in {"GET", "HEAD"}:
                current_method = "GET"
                request_kwargs.pop("content", None)
                request_kwargs.pop("json", None)
                request_kwargs.pop("data", None)
            continue
        return response

    raise UnsafeURLError(f"Exceeded maximum redirects ({max_redirects}) for URL.")
