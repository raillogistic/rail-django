"""
Network utilities for Rail Django.

This module provides canonical client-IP extraction behind trusted proxies,
rate-limit identifiers, and outbound URL/HTTP SSRF guards.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urljoin, urlsplit

from django.conf import settings as django_settings


class SSRFError(ValueError):
    """Raised when an outbound URL violates SSRF safety rules."""


def is_trusted_proxy(remote_addr: str, trusted_proxies: Iterable[str]) -> bool:
    """Check if the remote address is in the trusted proxy list."""
    if not remote_addr:
        return False
    cleaned_remote = str(remote_addr).strip()
    if not cleaned_remote:
        return False
    try:
        remote_ip = ipaddress.ip_address(cleaned_remote)
    except ValueError:
        remote_ip = None

    for proxy in trusted_proxies:
        proxy = str(proxy).strip()
        if not proxy:
            continue
        if "/" in proxy:
            if remote_ip is None:
                continue
            try:
                if remote_ip in ipaddress.ip_network(proxy, strict=False):
                    return True
            except ValueError:
                continue
        if cleaned_remote == proxy:
            return True
    return False


def get_trusted_proxies(
    trusted_proxies: Optional[Iterable[str]] = None,
) -> list[str]:
    """Return normalized trusted proxy addresses/CIDRs."""
    raw = (
        getattr(django_settings, "RAIL_DJANGO_TRUSTED_PROXIES", [])
        if trusted_proxies is None
        else trusted_proxies
    )
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        return [str(proxy).strip() for proxy in raw if str(proxy).strip()]
    if isinstance(raw, str):
        value = raw.strip()
        return [value] if value else []
    return [str(proxy).strip() for proxy in raw if str(proxy).strip()]


def _extract_valid_ip(candidate: str) -> Optional[str]:
    cleaned = candidate.strip()
    if not cleaned:
        return None
    try:
        ipaddress.ip_address(cleaned)
        return cleaned
    except ValueError:
        return None


def get_client_ip(
    request: Any,
    trusted_proxies: Optional[Iterable[str]] = None,
    *,
    default: Optional[str] = "unknown",
) -> Optional[str]:
    """Resolve client IP from a request, trusting forwarded headers only from trusted proxies.

    Walks ``X-Forwarded-For`` right-to-left and returns the rightmost hop that is
    not itself a trusted proxy so client-forged leftmost entries cannot spoof IP.
    """
    if request is None:
        return default
    meta = getattr(request, "META", None)
    if not isinstance(meta, dict):
        return default

    remote_addr = str(meta.get("REMOTE_ADDR", "") or "").strip()
    proxies = get_trusted_proxies(trusted_proxies)

    if remote_addr and proxies and is_trusted_proxy(remote_addr, proxies):
        forwarded_for = str(meta.get("HTTP_X_FORWARDED_FOR", "") or "").strip()
        if forwarded_for:
            hops = [hop.strip() for hop in forwarded_for.split(",") if hop.strip()]
            for hop in reversed(hops):
                valid_ip = _extract_valid_ip(hop)
                if valid_ip is None:
                    continue
                if not is_trusted_proxy(valid_ip, proxies):
                    return valid_ip
            for hop in hops:
                valid_ip = _extract_valid_ip(hop)
                if valid_ip is not None:
                    return valid_ip
        real_ip = _extract_valid_ip(str(meta.get("HTTP_X_REAL_IP", "") or ""))
        if real_ip:
            return real_ip

    return remote_addr or default


def is_unidentified_proxy(request: Any) -> bool:
    """
    Tell whether the request came through a proxy missing from the trusted list.

    Everybody behind it then shares its address, so one person's failures must not
    block that address.
    """
    meta = getattr(request, "META", None) or {}
    if not meta.get("HTTP_X_FORWARDED_FOR"):
        return False
    remote_addr = str(meta.get("REMOTE_ADDR", "") or "").strip()
    return not _is_global_ip(remote_addr) and not is_trusted_proxy(
        remote_addr, get_trusted_proxies()
    )


def get_rate_limit_identifier(
    request: Any,
    trusted_proxies: Optional[Iterable[str]] = None,
) -> str:
    """Resolve a rate limit identifier for the request."""
    user = getattr(request, "user", None)
    if user and getattr(user, "is_authenticated", False):
        return f"user:{user.id}"

    ip_address = get_client_ip(
        request,
        trusted_proxies=trusted_proxies,
        default="unknown",
    )
    return f"ip:{ip_address or 'unknown'}"


def _normalize_hostname(host: str) -> str:
    return host.strip().rstrip(".").lower()


def _host_matches_allowlist(hostname: str, allowed_hosts: Iterable[str]) -> bool:
    normalized = _normalize_hostname(hostname)
    for entry in allowed_hosts:
        candidate = _normalize_hostname(str(entry))
        if not candidate:
            continue
        if normalized == candidate:
            return True
    return False


def _is_global_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        ip_obj = mapped
    return bool(
        ip_obj.is_global
        and not ip_obj.is_private
        and not ip_obj.is_loopback
        and not ip_obj.is_link_local
        and not ip_obj.is_multicast
        and not ip_obj.is_reserved
        and not ip_obj.is_unspecified
    )


def validate_outbound_url(
    url: str,
    *,
    allow_http: bool = False,
    allowed_hosts: Optional[Iterable[str]] = None,
    block_private_ips: bool = True,
    resolver: Optional[Callable[[str, int], list[str]]] = None,
) -> tuple[str, list[str]]:
    """Validate an outbound URL against scheme, host allowlist, and IP SSRF rules."""
    if not isinstance(url, str) or not url.strip():
        raise SSRFError("Outbound URL must be a non-empty string.")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise SSRFError("Outbound URL contains invalid whitespace or control characters.")

    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    allowed_schemes = ("http", "https") if allow_http else ("https",)
    if scheme not in allowed_schemes:
        raise SSRFError(f"Unsupported outbound URL scheme: {scheme or '<empty>'}")
    if parsed.username is not None or parsed.password is not None:
        raise SSRFError("Outbound URL must not embed credentials.")
    hostname = parsed.hostname
    if not hostname:
        raise SSRFError("Outbound URL must include a valid hostname.")

    if allowed_hosts is not None and not _host_matches_allowlist(hostname, allowed_hosts):
        raise SSRFError(f"Outbound host '{hostname}' is not in the allowlist.")

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        if resolver is not None:
            raw_ips = resolver(hostname, port)
        else:
            infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
            raw_ips = [info[4][0] for info in infos if info and len(info) >= 5 and info[4]]
    except OSError as exc:
        raise SSRFError(f"Failed to resolve outbound host '{hostname}': {exc}") from exc

    resolved_ips: list[str] = []
    seen: set[str] = set()
    for raw_ip in raw_ips:
        cleaned = str(raw_ip).split("%", 1)[0].strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            resolved_ips.append(cleaned)

    if not resolved_ips:
        raise SSRFError(f"Outbound host '{hostname}' resolved to no addresses.")

    if block_private_ips:
        for ip_str in resolved_ips:
            if not _is_global_ip(ip_str):
                raise SSRFError(
                    f"Outbound host '{hostname}' resolved to disallowed IP '{ip_str}'."
                )

    return url, resolved_ips


def webhook_url_rules(url: str) -> dict[str, bool]:
    """
    Return the http/private-address rules for a webhook URL set by the site admin.

    Hosts listed in ``RAIL_DJANGO_INTERNAL_WEBHOOK_HOSTS`` (an internal SIEM, a
    service on the same network) may use http and private addresses.
    """
    hosts = getattr(django_settings, "RAIL_DJANGO_INTERNAL_WEBHOOK_HOSTS", None) or []
    internal = _host_matches_allowlist(urlsplit(str(url)).hostname or "", hosts)
    return {
        "allow_http": internal or bool(getattr(django_settings, "DEBUG", False)),
        "block_private_ips": not internal,
    }


def _build_pinned_session(pinned_ip: str, original_hostname: str):
    import requests
    from requests.adapters import HTTPAdapter

    class _PinnedIPAdapter(HTTPAdapter):
        def build_connection_pool_key_attributes(self, request, verify, cert=None):
            host_params, pool_kwargs = super().build_connection_pool_key_attributes(
                request, verify, cert
            )
            host_params["host"] = pinned_ip
            if host_params.get("scheme") == "https":
                pool_kwargs["assert_hostname"] = original_hostname
                pool_kwargs["server_hostname"] = original_hostname
            return host_params, pool_kwargs

    sess = requests.Session()
    sess.trust_env = False
    adapter = _PinnedIPAdapter()
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    return sess


def safe_http_request(
    method: str,
    url: str,
    *,
    allow_http: bool = False,
    allowed_hosts: Optional[Iterable[str]] = None,
    block_private_ips: bool = True,
    max_redirects: int = 0,
    timeout: float = 10.0,
    session: Optional[Any] = None,
    resolver: Optional[Callable[[str, int], list[str]]] = None,
    **kwargs: Any,
):
    """Execute an HTTP request after validating target IP and pinning DNS resolution."""
    kwargs.pop("allow_redirects", None)
    current_url = url
    current_method = method.upper()
    redirects_left = max(0, int(max_redirects))
    current_headers = dict(kwargs.pop("headers", {}) or {})
    request_kwargs = dict(kwargs)

    while True:
        validated_url, resolved_ips = validate_outbound_url(
            current_url,
            allow_http=allow_http,
            allowed_hosts=allowed_hosts,
            block_private_ips=block_private_ips,
            resolver=resolver,
        )
        parsed = urlsplit(validated_url)
        pinned_ip = resolved_ips[0]

        if session is not None:
            response = session.request(
                current_method,
                validated_url,
                headers=current_headers,
                allow_redirects=False,
                timeout=timeout,
                **request_kwargs,
            )
        else:
            local_session = _build_pinned_session(pinned_ip, parsed.hostname or "")
            try:
                response = local_session.request(
                    current_method,
                    validated_url,
                    headers=current_headers,
                    allow_redirects=False,
                    timeout=timeout,
                    **request_kwargs,
                )
            finally:
                local_session.close()

        status_code = getattr(response, "status_code", None)
        location = (getattr(response, "headers", None) or {}).get("Location")
        if status_code in (301, 302, 303, 307, 308) and location:
            if redirects_left <= 0:
                raise SSRFError(
                    f"Outbound HTTP redirect blocked for '{validated_url}'."
                )
            redirects_left -= 1
            next_url = urljoin(validated_url, str(location))
            next_parsed = urlsplit(next_url)
            if (
                next_parsed.scheme.lower(),
                (next_parsed.hostname or "").lower(),
                next_parsed.port,
            ) != (
                parsed.scheme.lower(),
                (parsed.hostname or "").lower(),
                parsed.port,
            ):
                for sensitive in list(current_headers.keys()):
                    if sensitive.lower() in {"authorization", "cookie", "proxy-authorization"}:
                        current_headers.pop(sensitive, None)
            if status_code == 303 and current_method not in ("GET", "HEAD"):
                current_method = "GET"
                request_kwargs.pop("data", None)
                request_kwargs.pop("json", None)
            current_url = next_url
            continue

        return response


__all__ = [
    "SSRFError",
    "get_client_ip",
    "get_rate_limit_identifier",
    "get_trusted_proxies",
    "is_trusted_proxy",
    "safe_http_request",
    "validate_outbound_url",
]
