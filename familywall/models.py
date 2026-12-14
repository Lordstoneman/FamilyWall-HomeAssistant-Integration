"""Plain data models and parsing for FamilyWall MCP calendar responses (no HA imports)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any


@dataclass(frozen=True)
class FamilyWallEvent:
    """One calendar occurrence. For all-day events `end` is EXCLUSIVE (HA convention)."""

    uid: str
    title: str
    all_day: bool
    start: date | datetime
    end: date | datetime
    location: str | None
    description: str | None
    recurring: bool
    assigned_to: tuple[str, ...]
    everyone: bool
    color: str | None

    @property
    def start_date(self) -> date:
        """Local calendar date on which the event starts (as reported by the server)."""
        return self.start.date() if isinstance(self.start, datetime) else self.start

    @property
    def sort_key(self) -> float:
        if isinstance(self.start, datetime):
            return self.start.timestamp()
        return datetime.combine(self.start, time.min).timestamp()


def _parse_event(raw: dict[str, Any]) -> FamilyWallEvent | None:
    uid = raw.get("occurrence_id")
    if not uid:
        return None
    all_day = bool(raw.get("all_day"))
    try:
        if all_day:
            start: date | datetime = date.fromisoformat(str(raw["start"])[:10])
            last_day = date.fromisoformat(str(raw["end"])[:10])
            # The server reports the inclusive last day for all-day events.
            end: date | datetime = max(last_day, start) + timedelta(days=1)
        else:
            start = datetime.fromisoformat(str(raw["start"]))
            end = datetime.fromisoformat(str(raw["end"]))
    except (KeyError, ValueError):
        return None
    return FamilyWallEvent(
        uid=str(uid),
        title=str(raw.get("title") or "(ohne Titel)"),
        all_day=all_day,
        start=start,
        end=end,
        location=raw.get("location") or None,
        description=raw.get("description") or None,
        recurring=bool(raw.get("recurring")),
        assigned_to=tuple(raw.get("assigned_to") or ()),
        everyone=bool(raw.get("assigned_to_everyone")),
        color=raw.get("color") or None,
    )


def parse_days(days: list[dict[str, Any]]) -> list[FamilyWallEvent]:
    """Flatten the `days` list of a get_calendar_events / get_week_overview response."""
    seen: dict[str, FamilyWallEvent] = {}
    for day in days or []:
        for raw in day.get("events", []):
            event = _parse_event(raw)
            if event is not None and event.uid not in seen:
                seen[event.uid] = event
    return sorted(seen.values(), key=lambda e: e.sort_key)


# ---------------------------------------------------------------------------
# Official FamilyWall server (mcp.familywall.com): list_events / get_week_overview.
# Only the *input* schema is documented; the output is parsed tolerantly.
# ---------------------------------------------------------------------------
from datetime import tzinfo  # noqa: E402


def _first(raw: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = raw.get(key)
        if value not in (None, "", []):
            return value
    return None


def _names(value: Any) -> tuple[str, ...]:
    out: list[str] = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            name = _first(item, "name", "display_name", "first_name")
            if name:
                out.append(str(name))
    return tuple(out)


def _when(value: Any, tz: tzinfo) -> date | datetime | None:
    """'2026-10-02' -> date; '2026-10-02T18:30[:00][offset|Z]' -> aware datetime (naive = tz)."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        if len(text) == 10:
            return date.fromisoformat(text)
        parsed = datetime.fromisoformat(text.replace(" ", "T", 1))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)


def _event_list(data: Any) -> tuple[list[dict[str, Any]], bool]:
    """Find the event dicts in a response of unknown shape. Second value: shape recognised."""
    if isinstance(data, list):
        return [e for e in data if isinstance(e, dict)], True
    if not isinstance(data, dict):
        return [], False
    for key in ("events", "items", "results"):
        if isinstance(data.get(key), list):
            return [e for e in data[key] if isinstance(e, dict)], True
    if isinstance(data.get("days"), list):
        found: list[dict[str, Any]] = []
        for day in data["days"]:
            if isinstance(day, dict):
                found.extend(e for e in day.get("events", []) if isinstance(e, dict))
        return found, True
    values = list(data.values())
    if values and all(isinstance(v, list) for v in values):  # {"2026-12-20": [..]}
        return [e for v in values for e in v if isinstance(e, dict)], True
    return [], False


def parse_official(
    data: Any, tz: tzinfo
) -> tuple[list[FamilyWallEvent], bool, int]:
    """(events, shape_recognised, number_of_raw_event_dicts)."""
    raw_events, recognised = _event_list(data)
    seen: dict[tuple[str, str], FamilyWallEvent] = {}
    for raw in raw_events:
        uid = _first(raw, "event_id", "id", "occurrence_id", "uid")
        start = _when(_first(raw, "start", "starts_at", "start_time", "start_date", "date"), tz)
        if uid is None or start is None:
            continue
        end = _when(_first(raw, "end", "ends_at", "end_time", "end_date"), tz)
        who = raw.get("who")
        repeats = str(_first(raw, "repeats") or "").strip().lower()
        all_day = bool(_first(raw, "all_day", "allDay")) or (
            isinstance(start, date) and not isinstance(start, datetime)
        )
        if all_day:
            start_d = start.date() if isinstance(start, datetime) else start
            end_d = end.date() if isinstance(end, datetime) else (end or start_d)
            start_v: date | datetime = start_d
            end_v: date | datetime = max(end_d, start_d) + timedelta(days=1)  # inclusive -> exclusive
        else:
            if not isinstance(start, datetime):
                continue
            start_v = start
            end_v = end if isinstance(end, datetime) else start + timedelta(hours=1)
        title = _first(raw, "title", "summary", "name")
        event = FamilyWallEvent(
            uid=str(uid),
            title=str(title or "(ohne Titel)"),
            all_day=all_day,
            start=start_v,
            end=end_v,
            location=_first(raw, "venue", "location", "where"),
            description=_first(raw, "notes", "description"),
            recurring=bool(
                _first(raw, "recurring", "is_recurring", "repeat", "recurrence", "series_id")
                or repeats not in ("", "never", "none", "no")
            ),
            assigned_to=_names(_first(raw, "who", "members", "attendees", "assigned_to")),
            everyone=who == "everyone" or bool(raw.get("assigned_to_everyone") or raw.get("everyone")),
            color=_first(raw, "color", "colour"),
        )
        seen.setdefault((event.uid, str(start_v)), event)
    return sorted(seen.values(), key=lambda e: e.sort_key), recognised, len(raw_events)
