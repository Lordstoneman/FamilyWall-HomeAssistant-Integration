"""Config flow: enter the MCP URL once, sign in once; refresh tokens do the rest."""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import config_entry_oauth2_flow as oauth2
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    CONF_AUTHORIZE_URL,
    CONF_CLIENT_ID,
    CONF_DEFAULT_WHO,
    CONF_MCP_URL,
    CONF_RESOURCE,
    CONF_SCAN_INTERVAL,
    CONF_SCOPE,
    CONF_TOKEN_URL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .mcp_client import FamilyWallMcpClient, McpAuthError, McpError, format_tools
from .oauth import FamilyWallOAuth2Implementation, get_redirect_uri
from .oauth_discovery import DiscoveryError, RegistrationError, discover, normalize_mcp_url, register_client

_LOGGER = logging.getLogger(__name__)


def _jwt_subject(token: str) -> str | None:
    """The `sub` claim if the access token is a JWT (not verified; only used as an id)."""
    try:
        part = token.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        sub = payload.get("sub")
        return str(sub) if sub else None
    except (IndexError, ValueError, TypeError):
        return None


class FamilyWallFlowHandler(oauth2.AbstractOAuth2FlowHandler, domain=DOMAIN):
    """Discovery + dynamic client registration + authorization code flow (PKCE)."""

    DOMAIN = DOMAIN
    VERSION = 1

    def __init__(self) -> None:
        super().__init__()
        self._mcp_url: str | None = None
        self._extra: dict[str, str] = {}

    @property
    def logger(self) -> logging.Logger:
        return _LOGGER

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> OptionsFlow:  # noqa: ANN001
        return FamilyWallOptionsFlow()

    # ------------------------------------------------------------------ steps
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                self._mcp_url = normalize_mcp_url(user_input[CONF_MCP_URL])
            except ValueError:
                errors[CONF_MCP_URL] = "invalid_url"
            else:
                error = await self._prepare_oauth()
                if error is None:
                    return await self.async_step_auth()
                errors["base"] = error
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_MCP_URL, default=self._mcp_url or "https://"): str}
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        self._mcp_url = entry_data[CONF_MCP_URL]
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")
        error = await self._prepare_oauth()
        if error is not None:
            return self.async_abort(reason=error)
        return await self.async_step_auth()

    async def _prepare_oauth(self) -> str | None:
        """Discover the server, register a client, set up the implementation."""
        assert self._mcp_url
        http = async_get_clientsession(self.hass)
        try:
            meta = await discover(http, self._mcp_url)
        except DiscoveryError:
            return "no_oauth"
        if not meta.registration_url:
            return "no_registration"
        try:
            client_id = await register_client(
                http, meta.registration_url, get_redirect_uri(self.hass), meta.scope
            )
        except RegistrationError as err:
            _LOGGER.warning("FamilyWall client registration failed: %s", err)
            return "registration_failed"

        impl = FamilyWallOAuth2Implementation(
            self.hass, client_id, meta.authorize_url, meta.token_url, meta.resource, meta.scope
        )
        # Registering also makes sure the OAuth callback view exists.
        oauth2.async_register_implementation(self.hass, DOMAIN, impl)
        self.flow_impl = impl
        self._extra = {
            CONF_MCP_URL: self._mcp_url,
            CONF_CLIENT_ID: client_id,
            CONF_AUTHORIZE_URL: meta.authorize_url,
            CONF_TOKEN_URL: meta.token_url,
            CONF_RESOURCE: meta.resource,
            CONF_SCOPE: meta.scope,
        }
        return None

    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        full = {**data, **self._extra}
        access_token = data["token"]["access_token"]

        async def getter(_force: bool) -> str:
            return access_token

        client = FamilyWallMcpClient(
            async_get_clientsession(self.hass), self._mcp_url or "", getter
        )
        try:
            tools = await client.list_tools()
        except McpAuthError:
            return self.async_abort(reason="oauth_unauthorized")
        except McpError as err:
            _LOGGER.error("FamilyWall MCP server check failed: %s", err)
            return self.async_abort(reason="cannot_connect")
        _LOGGER.warning("FamilyWall MCP server offers these tools:%s", format_tools(tools))

        title = "FamilyWall"
        unique = _jwt_subject(access_token) or (self._mcp_url or "familywall")
        names = {t.get("name") for t in tools}
        if "list_members" in names:
            try:
                info = await client.call_tool("list_members")
                me = info.get("you") or {}
                family = str(info.get("family_id") or "familywall")
                title = f"FamilyWall ({me.get('name')})" if me.get("name") else "FamilyWall"
                unique = f"{family}:{me.get('id') or me.get('name') or 'me'}"
            except McpError as err:
                _LOGGER.debug("list_members failed: %s", err)
        elif "list_family_members" in names:
            try:
                info = await client.list_family_members()
                family = str(info.get("family_name") or "FamilyWall")
                me = next(
                    (m.get("display_name") for m in info.get("members", []) if m.get("is_you")),
                    "me",
                )
                title, unique = f"{family} ({me})", f"{family}:{me}"
            except McpError as err:
                _LOGGER.debug("list_family_members failed: %s", err)
        await self.async_set_unique_id(unique.lower())

        if self.source == "reauth":
            entry = self._get_reauth_entry()
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            return self.async_update_reload_and_abort(entry, data_updates=full)

        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=title, data=full)


class FamilyWallOptionsFlow(OptionsFlow):
    async def _member_names(self) -> list[str]:
        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime is None:
            return []
        try:
            data = await runtime.client.call_tool("list_members")
        except McpError:
            return []
        return [str(m["name"]) for m in data.get("members", []) if m.get("name")]

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                data={
                    CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                    CONF_DEFAULT_WHO: list(user_input.get(CONF_DEFAULT_WHO, [])),
                }
            )
        options = self.config_entry.options
        schema: dict[Any, Any] = {
            vol.Required(
                CONF_SCAN_INTERVAL, default=options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ): NumberSelector(
                NumberSelectorConfig(
                    min=1, max=60, step=1, unit_of_measurement="min", mode=NumberSelectorMode.BOX
                )
            )
        }
        members = await self._member_names()
        if members:
            current = [m for m in options.get(CONF_DEFAULT_WHO, []) if m in members]
            schema[vol.Optional(CONF_DEFAULT_WHO, default=current)] = SelectSelector(
                SelectSelectorConfig(options=members, multiple=True, mode=SelectSelectorMode.DROPDOWN)
            )
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema))
