"""Website URL to canonical domain normalization and SSRF host validation."""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

_ALLOWED_SCHEMES = {"http", "https"}
_DOMAIN_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal")


def _parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def _is_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped.is_global
    return ip_obj.is_global and not ip_obj.is_multicast


def _check_literal_host_allowed(hostname: str) -> None:
    if hostname == "localhost" or hostname.endswith(_BLOCKED_HOST_SUFFIXES):
        raise ValueError(f"Blocked non-public hostname: {hostname!r}")
    ip_obj = _parse_ip(hostname)
    if ip_obj is not None and not _is_public_ip(ip_obj):
        raise ValueError(f"Blocked non-public IP address: {hostname!r}")


def normalize_domain(website: str | None) -> str:
    """Normalize a website URL or bare domain into a canonical lowercase domain.

    Rejects localhost, .local/.internal hosts, and literal private/loopback IPs.
    """
    if website is None:
        raise ValueError("Website cannot be None")

    raw = website.strip()
    if not raw:
        raise ValueError("Website cannot be empty")

    if any(ch.isspace() for ch in raw):
        raise ValueError(f"Invalid website (contains whitespace): {website!r}")

    if raw.startswith("//"):
        candidate = f"https:{raw}"
    elif "://" in raw:
        candidate = raw
    else:
        candidate = f"https://{raw}"

    parsed = urlsplit(candidate)
    if parsed.scheme.lower() not in _ALLOWED_SCHEMES:
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")

    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        raise ValueError(f"Could not extract hostname from {website!r}")

    _check_literal_host_allowed(hostname)

    # Strip leading "www." only when at least a second-level domain + TLD remains.
    if hostname.startswith("www.") and hostname.count(".") >= 2:
        hostname = hostname[4:]

    ip_obj = _parse_ip(hostname)
    if ip_obj is not None:
        if not _is_public_ip(ip_obj):
            raise ValueError(f"Blocked non-public IP address: {hostname!r}")
        return str(ip_obj)

    labels = hostname.split(".")
    if len(labels) < 2 or not all(_DOMAIN_LABEL_RE.match(label) for label in labels):
        raise ValueError(f"Invalid domain extracted from {website!r}")

    return hostname


def assert_public_host(
    domain_or_url: str,
    *,
    resolver: Callable[..., list[Any]] | None = None,
) -> str:
    """Validate that a domain resolves only to public IP addresses (SSRF guard)."""
    domain = normalize_domain(domain_or_url)
    ip_obj = _parse_ip(domain)
    if ip_obj is not None:
        if not _is_public_ip(ip_obj):
            raise ValueError(f"Blocked non-public IP address: {domain!r}")
        return domain

    lookup = resolver or socket.getaddrinfo
    try:
        infos = lookup(domain, None)
    except OSError as exc:
        raise ValueError(f"Could not resolve domain {domain!r}: {exc}") from exc

    if not infos:
        raise ValueError(f"Domain resolved to no IP addresses: {domain!r}")

    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0])
        resolved_ip = _parse_ip(raw_ip)
        if resolved_ip is None or not _is_public_ip(resolved_ip):
            raise ValueError(f"Blocked non-public resolved IP {raw_ip!r} for {domain!r}")

    return domain
