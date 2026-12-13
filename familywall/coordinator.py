"""Data coordinator: keeps a rolling window of events in memory."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    FUTURE_DAYS,
    MAX_DIRECT_RANGE,
    PAST_DAYS,
)
from .mcp_client import FamilyWallMcpClient, McpAuthError, McpError
from .models import FamilyWallEvent

_LOGGER = logging.getLogger(__name__)


def event_bounds(event: FamilyWallEvent) -> tuple[datetime, datetime]:
    """Timezone-aware (start, end) for overlap checks; all-day events use local midnight."""

    def to_dt(value: date | datetime) -> datetime:
        if isinstance(value, datetime):
            return value if value.tzinfo else dt_util.as_local(value)
        return dt_util.start_of_local_day(value)

    return to_dt(event.start), to_dt(event.end)


class FamilyWallCoordinator(DataUpdateCoordinator[list[FamilyWallEvent]]):
    """Polls the MCP server; the app's own changes arrive via this poll."""

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: FamilyWallMcpClient
    ) -> None:
        minutes = int(entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(minutes=minutes),
        )
        self.client = client
        today = dt_util.now().date()
        self.window = (today - timedelta(days=PAST_DAYS), today + timedelta(days=FUTURE_DAYS))

    async def _async_update_data(self) -> list[FamilyWallEvent]:
        today = dt_util.now().date()
        self.window = (today - timedelta(days=PAST_DAYS), today + timedelta(days=FUTURE_DAYS))
        try:
            return await self.client.get_events(*self.window)
        except McpAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except McpError as err:
            raise UpdateFailed(str(err)) from err

    async def async_get_range(self, start: datetime, end: datetime) -> list[FamilyWallEvent]:
        """Events overlapping [start, end): from cache when possible, else straight from the server."""
        first = dt_util.as_local(start).date()
        last = (dt_util.as_local(end) - timedelta(microseconds=1)).date()
        if last < first:
            last = first
        if self.data is not None and first >= self.window[0] and last <= self.window[1]:
            events = self.data
        else:
            if dt_util.as_local(end) - dt_util.as_local(start) > MAX_DIRECT_RANGE:
                last = first + MAX_DIRECT_RANGE
            try:
                events = await self.client.get_events(first, last)
            except McpAuthError as err:
                self.config_entry.async_start_reauth(self.hass)
                raise HomeAssistantError("FamilyWall login expired, please re-authenticate") from err
            except McpError as err:
                raise HomeAssistantError(f"FamilyWall request failed: {err}") from err
        result = []
        for event in events:
            ev_start, ev_end = event_bounds(event)
            if ev_start < end and ev_end > start:
                result.append(event)
        return result

    def find(self, uid: str) -> FamilyWallEvent | None:
        for event in self.data or []:
            if event.uid == uid:
                return event
        return None
