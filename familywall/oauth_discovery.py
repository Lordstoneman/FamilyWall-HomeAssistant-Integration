"""OAuth 2.1 discovery and dynamic client registration for an MCP server (no HA imports)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from .const import DEFAULT_SCOPE

TIMEOUT = aiohttp.ClientTimeout(total=20)


class DiscoveryError(Exception):
    """The server does not expose usable OAuth metadata."""


class RegistrationError(Exception):
    """Dynamic client registration was refused."""


@dataclass(frozen=True)
class OAuthMetadata:
    authorize_url: str
    token_url: str
    registration_url: str | None
    resource: str
    scope: str


def normalize_mcp_url(raw: str) -> str:
    """Accept 'https://host' or 'https://host/mcp'; always return the /mcp endpoint."""
    raw = raw.strip()
    if "://" not in raw:
        raw = f"https://{raw}"
    parts = urlsplit(raw)
    if not parts.netloc:
        raise ValueError("invalid url")
    path = parts.path.rstrip("/") or "/mcp"
    return f"{parts.scheme}://{parts.netloc}{path}"


async def _get_json(http: aiohttp.ClientSession, url: str) -> dict[str, Any] | None:
    try:
        async with http.get(url, timeout=TIMEOUT) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
            return data if isinstance(data, dict) else None
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return None


async def discover(http: aiohttp.ClientSession, mcp_url: str) -> OAuthMetadata:
    """RFC 9728 protected-resource metadata -> RFC 8414 authorization-server metadata."""
    parts = urlsplit(mcp_url)
    origin = f"{parts.scheme}://{parts.netloc}"

    prm = await _get_json(http, f"{origin}/.well-known/oauth-protected-resource{parts.path}")
    resource = mcp_url
    issuer = origin
    if prm:
        resource = str(prm.get("resource") or mcp_url)
        servers = prm.get("authorization_servers") or []
        if servers:
            issuer = str(servers[0]).rstrip("/")

    asm = None
    for suffix in ("oauth-authorization-server", "openid-configuration"):
        asm = await _get_json(http, f"{issuer}/.well-known/{suffix}")
        if asm:
            break
    if not asm or "authorization_endpoint" not in asm or "token_endpoint" not in asm:
        raise DiscoveryError("no OAuth authorization server metadata found")

    supported = asm.get("scopes_supported") or []
    return OAuthMetadata(
        authorize_url=str(asm["authorization_endpoint"]),
        token_url=str(asm["token_endpoint"]),
        registration_url=asm.get("registration_endpoint"),
        resource=resource,
        scope=" ".join(supported) if supported else DEFAULT_SCOPE,
    )


async def register_client(
    http: aiohttp.ClientSession, registration_url: str, redirect_uri: str, scope: str
) -> str:
    """RFC 7591 dynamic client registration as a public (PKCE) client."""
    payload = {
        "client_name": "Home Assistant (FamilyWall)",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": scope,
    }
    try:
        async with http.post(registration_url, json=payload, timeout=TIMEOUT) as resp:
            body = await resp.json(content_type=None)
            if resp.status >= 400 or not isinstance(body, dict) or "client_id" not in body:
                detail = body.get("error_description") if isinstance(body, dict) else None
                raise RegistrationError(detail or f"HTTP {resp.status}")
            return str(body["client_id"])
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise RegistrationError(str(err)) from err
