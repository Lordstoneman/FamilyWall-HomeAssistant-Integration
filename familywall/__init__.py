"""FamilyWall calendar via the FamilyWall MCP server (OAuth 2.1 with refresh tokens)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from aiohttp import ClientError, ClientResponseError

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
import voluptuous as vol

from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import config_entry_oauth2_flow as oauth2
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .const import CONF_MCP_URL, DOMAIN
from .coordinator import FamilyWallCoordinator
from .mcp_client import FamilyWallMcpClient, McpAuthError, McpConnectionError, McpError
from .oauth import implementation_from_data

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.CALENDAR]


@dataclass
class FamilyWallRuntime:
    client: FamilyWallMcpClient
    coordinator: FamilyWallCoordinator
    options: dict[str, Any]


type FamilyWallConfigEntry = ConfigEntry[FamilyWallRuntime]


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _runtime(hass: HomeAssistant) -> FamilyWallRuntime:
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        return entry.runtime_data
    raise HomeAssistantError("FamilyWall is not set up")


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Diagnostic services: show what the server offers / call one tool by hand."""

    async def list_tools(call: ServiceCall) -> dict[str, Any]:
        tools = await _runtime(hass).client.list_tools()
        return {"tools": tools}

    async def call_tool(call: ServiceCall) -> dict[str, Any]:
        try:
            return await _runtime(hass).client.call_tool(call.data["tool"], call.data["arguments"])
        except McpError as err:
            raise HomeAssistantError(str(err)) from err

    hass.services.async_register(
        DOMAIN, "list_tools", list_tools, supports_response=SupportsResponse.ONLY
    )
    hass.services.async_register(
        DOMAIN,
        "call_tool",
        call_tool,
        schema=vol.Schema(
            {vol.Required("tool"): cv.string, vol.Optional("arguments", default={}): dict}
        ),
        supports_response=SupportsResponse.ONLY,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: FamilyWallConfigEntry) -> bool:
    impl = implementation_from_data(hass, entry.data)
    oauth_session = oauth2.OAuth2Session(hass, entry, impl)
    lock = asyncio.Lock()  # refresh tokens rotate: never refresh concurrently

    async def token_getter(force: bool) -> str:
        async with lock:
            try:
                if force:
                    token = {**entry.data["token"], "expires_at": 0}
                    hass.config_entries.async_update_entry(
                        entry, data={**entry.data, "token": token}
                    )
                await oauth_session.async_ensure_token_valid()
            except ConfigEntryAuthFailed as err:
                raise McpAuthError(str(err)) from err
            except ClientResponseError as err:
                if err.status in (400, 401, 403):
                    raise McpAuthError(f"Token refresh rejected ({err.status})") from err
                raise McpConnectionError(str(err)) from err
            except ClientError as err:
                raise McpConnectionError(str(err)) from err
            return oauth_session.token["access_token"]

    client = FamilyWallMcpClient(
        async_get_clientsession(hass),
        entry.data[CONF_MCP_URL],
        token_getter,
        local_tz=dt_util.get_default_time_zone(),
    )
    coordinator = FamilyWallCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = FamilyWallRuntime(client, coordinator, dict(entry.options))
    entry.async_on_unload(entry.add_update_listener(_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _options_updated(hass: HomeAssistant, entry: FamilyWallConfigEntry) -> None:
    # Token refreshes also update the entry; only reload when the *options* changed.
    if dict(entry.options) != entry.runtime_data.options:
        await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: FamilyWallConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
