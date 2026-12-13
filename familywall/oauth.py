"""Home Assistant OAuth2 implementation for the FamilyWall MCP server.

Public client + PKCE, with the RFC 8707 `resource` parameter the server requires.
Refresh tokens rotate; Home Assistant's OAuth2Session stores the new one in the
config entry after each refresh.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_entry_oauth2_flow as oauth2
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import get_url

from .const import (
    CONF_AUTHORIZE_URL,
    CONF_CLIENT_ID,
    CONF_RESOURCE,
    CONF_SCOPE,
    CONF_TOKEN_URL,
    DOMAIN,
)


def get_redirect_uri(hass: HomeAssistant) -> str:
    """The redirect URI the server must allow.

    With the `my` integration (part of default_config) this is
    https://my.home-assistant.io/redirect/oauth, which works from the web UI and
    the companion app alike. Without it we fall back to the instance's own URL.
    """
    if "my" in hass.config.components:
        return oauth2.MY_AUTH_CALLBACK_PATH
    try:
        return oauth2.async_get_redirect_uri(hass)
    except RuntimeError:  # no HTTP request in context
        return f"{get_url(hass, prefer_external=True)}{oauth2.AUTH_CALLBACK_PATH}"


class FamilyWallOAuth2Implementation(oauth2.LocalOAuth2ImplementationWithPkce):
    """Authorization-code + PKCE flow against the MCP server's own authorization server."""

    def __init__(
        self,
        hass: HomeAssistant,
        client_id: str,
        authorize_url: str,
        token_url: str,
        resource: str,
        scope: str,
    ) -> None:
        super().__init__(
            hass,
            f"{DOMAIN}_{client_id[:16]}",
            client_id,
            authorize_url,
            token_url,
            "",
        )
        self._resource = resource
        self._scope = scope

    @property
    def name(self) -> str:
        return "FamilyWall"

    @property
    def extra_authorize_data(self) -> dict[str, Any]:
        return {**super().extra_authorize_data, "scope": self._scope, "resource": self._resource}

    async def _token_request(self, data: dict) -> dict:
        """POST to the token endpoint as a public client (no secret) incl. `resource`."""
        session = async_get_clientsession(self.hass)
        body = {**data, "client_id": self.client_id, "resource": self._resource}
        resp = await session.post(self.token_url, data=body)
        resp.raise_for_status()
        return await resp.json()


def implementation_from_data(
    hass: HomeAssistant, data: Mapping[str, Any]
) -> FamilyWallOAuth2Implementation:
    return FamilyWallOAuth2Implementation(
        hass,
        data[CONF_CLIENT_ID],
        data[CONF_AUTHORIZE_URL],
        data[CONF_TOKEN_URL],
        data[CONF_RESOURCE],
        data[CONF_SCOPE],
    )
