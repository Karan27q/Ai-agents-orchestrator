"""
Outbound URL validation and SSRF protection for workflow nodes and webhooks.
"""

import asyncio
import ipaddress
import os
import socket
from typing import Optional, Tuple
from urllib.parse import urljoin, urlparse, urlunparse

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


def resolve_and_validate_outbound_url(url: str) -> Tuple[str, Optional[str], Optional[str]]:
    """
    Validate that an outbound URL uses http(s) and does not resolve to
    loopback, private, link-local, metadata, or reserved IP ranges.

    Returns ``(cleaned_url, pinned_ip, original_netloc_host)`` so callers can
    pin the resolved IP and eliminate DNS-rebinding TOCTOU windows.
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
        return cleaned, None, hostname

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
        return cleaned, str(literal_ip), hostname

    # DNS resolution check
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        addr_info = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise UnsafeURLError(f"Could not resolve hostname '{hostname}': {exc}") from exc

    if not addr_info:
        raise UnsafeURLError(f"Hostname '{hostname}' did not resolve to any addresses.")

    pinned_ip: Optional[str] = None
    for entry in addr_info:
        ip_str = entry[4][0].split("%", 1)[0]
        ip_obj = ipaddress.ip_address(ip_str)
        if _is_forbidden_ip(ip_obj):
            raise UnsafeURLError(
                f"Blocked outbound request: '{hostname}' resolved to restricted address '{ip_str}'."
            )
        if pinned_ip is None:
            pinned_ip = ip_str

    return cleaned, pinned_ip, hostname


def validate_outbound_url(url: str) -> str:
    """Synchronous validation helper returning the cleaned URL."""
    cleaned, _, _ = resolve_and_validate_outbound_url(url)
    return cleaned


async def async_validate_outbound_url(url: str) -> str:
    """Offload DNS validation to a worker thread so the async event loop never stalls."""
    return await asyncio.to_thread(validate_outbound_url, url)


def _pin_url_to_ip(url: str, pinned_ip: Optional[str], original_host: Optional[str], headers: dict) -> Tuple[str, Optional[dict]]:
    """Rewrite URL host to the validated IP while preserving Host header and TLS SNI."""
    if not pinned_ip or not original_host:
        return url, None

    parsed = urlparse(url)
    if parsed.hostname == pinned_ip:
        return url, None

    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    auth_prefix = ""
    if parsed.username is not None:
        auth_prefix = parsed.username
        if parsed.password is not None:
            auth_prefix += f":{parsed.password}"
        auth_prefix += "@"
    port_suffix = f":{parsed.port}" if parsed.port is not None else ""
    new_netloc = f"{auth_prefix}{ip_host}{port_suffix}"
    pinned_url = urlunparse(parsed._replace(netloc=new_netloc))

    has_host_header = any(k.lower() == "host" for k in headers)
    if not has_host_header:
        headers["Host"] = f"{original_host}{port_suffix}"

    extensions = {"sni_hostname": original_host} if parsed.scheme.lower() == "https" else None
    return pinned_url, extensions


async def safe_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_redirects: int = 3,
    **kwargs,
) -> httpx.Response:
    """
    Execute an outbound HTTP request with async SSRF validation, IP pinning,
    and per-hop redirect validation.
    """
    current_url = url
    current_method = method.upper()
    request_kwargs = dict(kwargs)
    request_kwargs["follow_redirects"] = False

    for _ in range(max_redirects + 1):
        # Validate via validate_outbound_url first (supports test monkeypatches),
        # then resolve+pin IP if not private-bypassed.
        cleaned_url = await async_validate_outbound_url(current_url)
        pinned_ip: Optional[str] = None
        original_host: Optional[str] = None
        if validate_outbound_url is _ORIG_VALIDATE_OUTBOUND_URL:
            cleaned_url, pinned_ip, original_host = await asyncio.to_thread(
                resolve_and_validate_outbound_url, cleaned_url
            )

        hop_kwargs = dict(request_kwargs)
        hop_headers = dict(hop_kwargs.get("headers") or {})
        target_url, extensions = _pin_url_to_ip(cleaned_url, pinned_ip, original_host, hop_headers)
        if hop_headers:
            hop_kwargs["headers"] = hop_headers
        if extensions:
            merged_ext = dict(hop_kwargs.get("extensions") or {})
            merged_ext.update(extensions)
            hop_kwargs["extensions"] = merged_ext

        response = await client.request(current_method, target_url, **hop_kwargs)
        if response.is_redirect and "location" in response.headers:
            location = response.headers["location"]
            current_url = urljoin(cleaned_url, location)
            if response.status_code in {301, 302, 303} and current_method not in {"GET", "HEAD"}:
                current_method = "GET"
                request_kwargs.pop("content", None)
                request_kwargs.pop("json", None)
                request_kwargs.pop("data", None)
            continue
        return response

    raise UnsafeURLError(f"Exceeded maximum redirects ({max_redirects}) for URL.")


_ORIG_VALIDATE_OUTBOUND_URL = validate_outbound_url
