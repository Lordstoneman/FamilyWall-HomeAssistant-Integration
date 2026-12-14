"""Calendar platform: read, create, edit and delete FamilyWall events."""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta
from typing import Any

import voluptuous as vol

from homeassistant.components.calendar import (
    CalendarEntity,
    CalendarEntityFeature,
    CalendarEvent,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import (
    AddConfigEntryEntitiesCallback,
    async_get_current_platform,
)
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import FamilyWallConfigEntry
from .const import ATTR_ASSIGNED_TO, ATTR_EVENT_ID, CONF_DEFAULT_WHO, DOMAIN
from .coordinator import FamilyWallCoordinator, event_bounds
from .mcp_client import McpAuthError, McpError
from .models import FamilyWallEvent

_LOGGER = logging.getLogger(__name__)



def _date_or_datetime(value: Any) -> date | datetime:
    """'2026-12-24' -> date (all-day); '2026-12-24 18:00[:00]' -> datetime."""
    if isinstance(value, (date, datetime)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if "T" not in text and " " not in text:
            return cv.date(text)
        return cv.datetime(text)
    raise vol.Invalid("Expected a date or a date with time")


DATE_OR_DATETIME = _date_or_datetime

CREATE_SCHEMA = {
    vol.Required("summary"): cv.string,
    vol.Required("start"): DATE_OR_DATETIME,
    vol.Optional("end"): DATE_OR_DATETIME,
    vol.Optional("all_day", default=False): cv.boolean,
    vol.Optional("location"): cv.string,
    vol.Optional("description"): cv.string,
    vol.Optional("who"): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional("assigned_to"): vol.All(cv.ensure_list, [cv.string]),  # old name of "who"
    vol.Optional("reminders"): vol.All(cv.ensure_list, [cv.string]),
}
UPDATE_SCHEMA = {
    vol.Required(ATTR_EVENT_ID): cv.string,
    vol.Optional("who"): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional("summary"): cv.string,
    vol.Optional("start"): DATE_OR_DATETIME,
    vol.Optional("end"): DATE_OR_DATETIME,
    vol.Optional("location"): cv.string,
    vol.Optional("description"): cv.string,
    vol.Optional("reminders"): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional("only_this_occurrence"): cv.boolean,
}
DELETE_SCHEMA = {
    vol.Required(ATTR_EVENT_ID): cv.string,
    vol.Optional("date"): cv.date,
    vol.Optional("only_this_occurrence"): cv.boolean,
}


async def async_setup_entry(
    hass: HomeAssistant, entry: FamilyWallConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities([FamilyWallCalendar(entry.runtime_data.coordinator, entry)])
    platform = async_get_current_platform()
    platform.async_register_entity_service("create_event", CREATE_SCHEMA, "async_service_create")
    platform.async_register_entity_service("update_event", UPDATE_SCHEMA, "async_service_update")
    platform.async_register_entity_service("delete_event", DELETE_SCHEMA, "async_service_delete")


def _timed(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt_util.get_default_time_zone())
    return value.replace(microsecond=0).isoformat()


def _time_args(
    start: date | datetime, end: date | datetime | None, *, end_exclusive: bool
) -> dict[str, Any]:
    """FamilyWall wants a timed event as ISO datetimes, an all-day one as inclusive dates."""
    if isinstance(start, datetime):
        if end is not None and not isinstance(end, datetime):
            raise ServiceValidationError("start and end must both have a time, or both be dates")
        args: dict[str, Any] = {"start": _timed(start), "all_day": False}
        if end is not None:
            args["end"] = _timed(end)
        return args
    if end is not None and isinstance(end, datetime):
        raise ServiceValidationError("start and end must both have a time, or both be dates")
    last = end
    if end is not None and end_exclusive:
        last = end - timedelta(days=1)
    if last is not None and last < start:
        last = start
    args = {"start": start.isoformat(), "all_day": True}
    if last is not None:
        args["end"] = last.isoformat()
    return args


_REPEAT_BY_FREQ = {"DAILY": "daily", "WEEKLY": "weekly", "MONTHLY": "monthly", "YEARLY": "yearly"}


def _rrule_to_repeat(rrule: str) -> dict[str, Any]:
    """Map the simple RRULEs of the HA calendar UI to FamilyWall's repeat choices."""
    parts = dict(p.split("=", 1) for p in rrule.split(";") if "=" in p)
    freq, interval = parts.get("FREQ"), int(parts.get("INTERVAL", "1"))
    repeat: str | None = None
    if freq == "WEEKLY" and interval == 2 and "BYDAY" not in parts:
        repeat = "every_2_weeks"
    elif freq == "WEEKLY" and parts.get("BYDAY") == "MO,TU,WE,TH,FR":
        repeat = "weekdays"
    elif freq in _REPEAT_BY_FREQ and interval == 1 and (freq != "WEEKLY" or "BYDAY" not in parts):
        repeat = _REPEAT_BY_FREQ[freq]
    if repeat is None or "COUNT" in parts:
        raise ServiceValidationError(f"Unsupported repeat rule: {rrule}")
    out: dict[str, Any] = {"repeat": repeat}
    if "UNTIL" in parts:
        out["until"] = f"{parts['UNTIL'][:4]}-{parts['UNTIL'][4:6]}-{parts['UNTIL'][6:8]}"
    return out


class FamilyWallCalendar(CoordinatorEntity[FamilyWallCoordinator], CalendarEntity):
    """The family calendar."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = (
        CalendarEntityFeature.CREATE_EVENT
        | CalendarEntityFeature.DELETE_EVENT
        | CalendarEntityFeature.UPDATE_EVENT
    )

    def __init__(self, coordinator: FamilyWallCoordinator, entry: FamilyWallConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = entry.entry_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="FamilyWall",
            model="Family calendar (MCP)",
        )

    # -------------------------------------------------------------- reading
    @staticmethod
    def _to_calendar_event(event: FamilyWallEvent) -> CalendarEvent:
        description = event.description or ""
        if event.assigned_to and not event.everyone:
            who = f"Für: {', '.join(event.assigned_to)}"
            description = f"{who}\n{description}".strip()
        return CalendarEvent(
            start=event.start,
            end=event.end,
            summary=event.title,
            description=description or None,
            location=event.location,
            uid=event.uid,
        )

    def _current_or_next(self) -> FamilyWallEvent | None:
        now = dt_util.now()
        for event in self.coordinator.data or []:
            if event_bounds(event)[1] > now:
                return event
        return None

    @property
    def event(self) -> CalendarEvent | None:
        found = self._current_or_next()
        return self._to_calendar_event(found) if found else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        found = self._current_or_next()
        if not found:
            return None
        return {ATTR_EVENT_ID: found.uid, ATTR_ASSIGNED_TO: list(found.assigned_to)}

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        events = await self.coordinator.async_get_range(start_date, end_date)
        return [self._to_calendar_event(e) for e in events]

    # -------------------------------------------------------------- writing
    async def _write(self, kind: str, args: dict[str, Any]) -> dict[str, Any]:
        args.setdefault("idempotency_key", str(uuid.uuid4()))
        try:
            data = await self.coordinator.client.write_event(kind, args)
        except McpAuthError as err:
            self.coordinator.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError("FamilyWall login expired, please re-authenticate") from err
        except McpError as err:
            raise HomeAssistantError(f"FamilyWall: {err}") from err
        outcome = data.get("outcome")
        if outcome == "mismatched":
            _LOGGER.warning("FamilyWall saved the change but reports differences: %s", data)
        elif outcome not in (None, "confirmed", "acknowledged"):
            raise HomeAssistantError(
                f"FamilyWall reported outcome '{outcome}' - check the FamilyWall app"
            )
        await self.coordinator.async_refresh()
        return data

    async def async_create_event(self, **kwargs: Any) -> None:
        """Native calendar.create_event and the dashboard card (end is exclusive here)."""
        args = _time_args(kwargs["dtstart"], kwargs.get("dtend"), end_exclusive=True)
        if kwargs.get("rrule"):
            args.update(_rrule_to_repeat(kwargs["rrule"]))
        args["title"] = kwargs["summary"]
        default_who = self.coordinator.config_entry.options.get(CONF_DEFAULT_WHO)
        if default_who:
            args["who"] = list(default_who)
        if kwargs.get("description"):
            args["description"] = kwargs["description"]
        if kwargs.get("location"):
            args["location"] = kwargs["location"]
        await self._write("create", args)

    async def async_update_event(
        self,
        uid: str,
        event: dict[str, Any],
        recurrence_id: str | None = None,
        recurrence_range: str | None = None,
    ) -> None:
        current = self.coordinator.find(uid)
        args: dict[str, Any] = {
            "event_id": uid,
            "only_this_occurrence": bool(recurrence_id) or bool(current and current.recurring),
        }
        if "summary" in event:
            args["title"] = event["summary"]
        if "description" in event:
            text = event["description"] or ""
            if text.startswith("Für: "):  # line added by this integration for display only
                text = text.partition("\n")[2]
            args["description"] = text.strip()
        if "location" in event:
            args["location"] = event["location"] or ""
        if "dtstart" in event:
            time_args = _time_args(event["dtstart"], event.get("dtend"), end_exclusive=True)
            time_args.pop("all_day")
            args.update(time_args)
        await self._write("update", args)

    async def async_delete_event(
        self, uid: str, recurrence_id: str | None = None, recurrence_range: str | None = None
    ) -> None:
        await self._delete(uid, None, bool(recurrence_id))

    async def _delete(self, uid: str, on_date: date | None, only_this: bool | None) -> None:
        current = self.coordinator.find(uid)
        if on_date is None and current is not None:
            on_date = current.start_date
        if only_this is None:
            only_this = bool(current and current.recurring)
        args: dict[str, Any] = {
            "event_id": uid,
            "only_this_occurrence": only_this,
            "recurring": bool(current and current.recurring),
        }
        if on_date is not None:
            args["date"] = on_date.isoformat()
        await self._write("delete", args)

    # -------------------------------------------------------------- custom services
    async def async_service_create(self, **data: Any) -> None:
        """familywall.create_event: with assignees and reminders. Date-only end = inclusive last day."""
        start, end = data["start"], data.get("end")
        if data.get("all_day"):  # keep only the calendar days
            start = start.date() if isinstance(start, datetime) else start
            end = end.date() if isinstance(end, datetime) else end
        args = _time_args(start, end, end_exclusive=False)
        args["title"] = data["summary"]
        who = data.get("who", data.get("assigned_to"))
        if who is None:
            who = self.coordinator.config_entry.options.get(CONF_DEFAULT_WHO) or None
        if who is not None:
            args["who"] = list(who)
        for key in ("location", "description", "reminders"):
            if key in data:
                args[key] = data[key]
        await self._write("create", args)

    async def async_service_update(self, **data: Any) -> None:
        args: dict[str, Any] = {
            "event_id": data[ATTR_EVENT_ID],
            "only_this_occurrence": data.get("only_this_occurrence", False),
        }
        if "summary" in data:
            args["title"] = data["summary"]
        for key in ("location", "description", "reminders", "who"):  # who=[] -> whole family
            if key in data:
                args[key] = data[key]
        if "start" in data or "end" in data:
            if "start" not in data:
                raise ServiceValidationError("'start' is required when changing the time")
            time_args = _time_args(data["start"], data.get("end"), end_exclusive=False)
            time_args.pop("all_day")
            args.update(time_args)
        await self._write("update", args)

    async def async_service_delete(self, **data: Any) -> None:
        await self._delete(data[ATTR_EVENT_ID], data.get("date"), data.get("only_this_occurrence"))
