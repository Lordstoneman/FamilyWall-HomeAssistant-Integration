"""Minimal MCP (streamable HTTP) client for the FamilyWall MCP server.

Deliberately free of Home Assistant imports so it can be tested on its own.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any

import aiohttp

from .models import FamilyWallEvent, parse_days, parse_official

_LOGGER = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-06-18"
MAX_RANGE_DAYS = 62
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=45)

# token_getter(force_refresh) -> access token
TokenGetter = Callable[[bool], Awaitable[str]]


class McpError(Exception):
    """Any problem talking to the MCP server."""


class McpConnectionError(McpError):
    """Network-level failure."""


class McpAuthError(McpError):
    """Token rejected and could not be refreshed: the user must re-authenticate."""


class McpUnknownToolError(McpError):
    """The server does not offer the requested tool."""


class McpToolError(McpError):
    """The tool ran but reported an error."""

    def __init__(self, message: str, code: str | None = None, recovery: str | None = None):
        super().__init__(message)
        self.code = code
        self.recovery = recovery

    def __str__(self) -> str:
        base = super().__str__()
        return f"{base} ({self.recovery})" if self.recovery else base


def format_tools(tools: list[dict[str, Any]], limit: int = 900) -> str:
    """One compact line per tool incl. its input schema, for logs."""
    lines = []
    for tool in tools:
        schema = json.dumps(tool.get("inputSchema", {}), separators=(",", ":"))
        lines.append(f"\n  {tool.get('name')}: {schema[:limit]}")
    return "".join(lines)


class _SessionExpired(Exception):
    pass


def _parse_body(text: str, content_type: str, request_id: int | None) -> dict[str, Any] | None:
    """Parse a JSON or SSE response body into the JSON-RPC message answering request_id."""
    if "text/event-stream" in content_type:
        for block in text.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(
                line[5:].lstrip() for line in block.split("\n") if line.startswith("data:")
            )
            if not data:
                continue
            try:
                msg = json.loads(data)
            except ValueError:
                continue
            if (
                isinstance(msg, dict)
                and msg.get("id") == request_id
                and ("result" in msg or "error" in msg)
            ):
                return msg
        return None
    if not text.strip():
        return None
    msg = json.loads(text)
    return msg if isinstance(msg, dict) else None


class FamilyWallMcpClient:
    """Talks JSON-RPC to the FamilyWall MCP endpoint with a bearer token."""

    def __init__(
        self,
        http: aiohttp.ClientSession,
        url: str,
        token_getter: TokenGetter,
        version: str = "0.1.0",
        local_tz: tzinfo = UTC,
    ) -> None:
        self._http = http
        self._url = url
        self._token_getter = token_getter
        self._version = version
        self._session_id: str | None = None
        self._protocol = PROTOCOL_VERSION
        self._initialized = False
        self._init_lock = asyncio.Lock()
        self._next_id = 0
        self._legacy_calendar = False  # server lacks get_calendar_events
        self._tz = local_tz
        self._schemas: dict[str, dict[str, Any]] | None = None
        self._warned: set[str] = set()

    # ------------------------------------------------------------------ transport
    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def _post(self, payload: dict[str, Any]) -> tuple[Any, dict[str, Any] | None]:
        request_id = payload.get("id")
        for attempt in (0, 1):
            token = await self._token_getter(attempt == 1)
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            if self._session_id:
                headers["Mcp-Session-Id"] = self._session_id
            if self._initialized:
                headers["MCP-Protocol-Version"] = self._protocol
            try:
                async with self._http.post(
                    self._url, json=payload, headers=headers, timeout=REQUEST_TIMEOUT
                ) as resp:
                    if resp.status == 401:
                        if attempt == 0:
                            continue  # refresh the token once and retry
                        raise McpAuthError("The MCP server rejected the access token")
                    if resp.status == 404 and self._session_id:
                        raise _SessionExpired
                    if resp.status >= 400:
                        body = (await resp.text())[:300]
                        raise McpError(f"MCP server returned HTTP {resp.status}: {body}")
                    text = await resp.text()
                    try:
                        msg = _parse_body(text, resp.headers.get("Content-Type", ""), request_id)
                    except ValueError as err:
                        raise McpError("MCP server returned invalid JSON") from err
                    return resp.headers, msg
            except (aiohttp.ClientError, TimeoutError) as err:
                raise McpConnectionError(f"Cannot reach MCP server: {err}") from err
        raise McpAuthError("The MCP server rejected the access token")  # pragma: no cover

    @staticmethod
    def _result(msg: dict[str, Any] | None) -> dict[str, Any]:
        if msg is None:
            raise McpError("MCP server sent no response")
        if "error" in msg:
            err = msg["error"] or {}
            text = str(err.get("message", "unknown error"))
            if "unknown tool" in text.lower() or "not found" in text.lower():
                raise McpUnknownToolError(text)
            raise McpError(text)
        return msg.get("result") or {}

    async def _ensure_initialized(self) -> None:
        async with self._init_lock:
            if self._initialized:
                return
            payload = {
                "jsonrpc": "2.0",
                "id": self._new_id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "home-assistant-familywall", "version": self._version},
                },
            }
            headers, msg = await self._post(payload)
            result = self._result(msg)
            self._protocol = result.get("protocolVersion", PROTOCOL_VERSION)
            self._session_id = headers.get("Mcp-Session-Id")
            self._initialized = True
            try:
                await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            except McpError:
                self._reset()
                raise

    def _reset(self) -> None:
        self._initialized = False
        self._session_id = None

    async def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        for attempt in (0, 1):
            await self._ensure_initialized()
            payload = {"jsonrpc": "2.0", "id": self._new_id(), "method": method, "params": params}
            try:
                _, msg = await self._post(payload)
            except _SessionExpired:
                self._reset()
                if attempt == 1:
                    raise McpError("MCP session could not be re-established") from None
                continue
            return self._result(msg)
        raise McpError("unreachable")  # pragma: no cover

    # ------------------------------------------------------------------ tools
    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        result = await self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
        texts = [
            c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"
        ]
        if result.get("isError"):
            text = " ".join(texts) or "tool error"
            if "unknown tool" in text.lower():
                raise McpUnknownToolError(text)
            raise McpToolError(text)
        data: Any = result.get("structuredContent")
        if data is None and texts:
            try:
                data = json.loads(texts[0])
            except ValueError:
                data = {"_text": "\n".join(texts)}
        if isinstance(data, dict) and set(data) == {"result"} and isinstance(data["result"], dict):
            data = data["result"]
        if not isinstance(data, dict):
            raise McpError(f"Tool {name} returned unexpected output")
        if "error_code" in data:
            raise McpToolError(
                str(data.get("error_message", "tool error")),
                code=str(data["error_code"]),
                recovery=data.get("error_recovery"),
            )
        return data

    async def list_tools(self) -> list[dict[str, Any]]:
        """All tools the server offers (name, description, inputSchema)."""
        tools: list[dict[str, Any]] = []
        params: dict[str, Any] = {}
        for _ in range(10):  # follow pagination
            result = await self._rpc("tools/list", params)
            tools.extend(result.get("tools", []))
            cursor = result.get("nextCursor")
            if not cursor:
                break
            params = {"cursor": cursor}
        return tools

    async def tool_schemas(self) -> dict[str, dict[str, Any]]:
        """name -> inputSchema properties (cached)."""
        if self._schemas is None:
            self._schemas = {
                t["name"]: (t.get("inputSchema") or {}).get("properties", {})
                for t in await self.list_tools()
            }
        return self._schemas

    async def is_official(self) -> bool:
        """The official server (mcp.familywall.com) offers list_events / create_event."""
        return "list_events" in await self.tool_schemas()

    def _warn_once(self, key: str, message: str, *args: Any) -> None:
        if key not in self._warned:
            self._warned.add(key)
            _LOGGER.warning(message, *args)

    async def _official_chunk(self, first: date, last: date) -> list[FamilyWallEvent]:
        data = await self.call_tool(
            "list_events", {"start_date": first.isoformat(), "days": (last - first).days + 1}
        )
        sample = data.get("_text") or json.dumps(data, default=str)
        if "_text" in data:
            raise McpError(f"list_events returned text I cannot parse: {sample[:600]}")
        events, recognised, raw_count = parse_official(data, self._tz)
        if raw_count and not events:
            raise McpError(f"list_events: could not read any event from: {sample[:600]}")
        if not recognised and data:
            self._warn_once(
                "list_events_shape",
                "list_events returned an unrecognised structure (sample): %s",
                sample[:1200],
            )
        return events

    def _official_args(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        """Translate neutral argument names to what the tool's schema actually has."""
        props = (self._schemas or {}).get(tool, {})
        aliases = {
            "location": ("venue", "location"),
            "description": ("notes", "description"),
            "who": ("who", "members", "attendees", "assigned_to"),
            "assigned_to": ("who", "members", "attendees", "assigned_to"),
            "idempotency_key": ("request_id",),
        }
        out: dict[str, Any] = {}
        for key, value in args.items():
            if key in ("start", "end") and isinstance(value, str) and "T" in value:
                value = self._local_naive(value)
            for name in aliases.get(key, (key,)):
                if name in props:
                    out[name] = value
                    break
            else:
                self._warn_once(
                    f"drop:{tool}:{key}", "Tool %s has no parameter for '%s'; ignoring it", tool, key
                )
        return out

    def _local_naive(self, value: str) -> str:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo:
            parsed = parsed.astimezone(self._tz).replace(tzinfo=None)
        return parsed.isoformat(timespec="minutes")

    async def write_event(self, kind: str, args: dict[str, Any]) -> dict[str, Any]:
        """kind: create | update | delete. Neutral args; routed to the server's own tools."""
        args = dict(args)
        schemas = await self.tool_schemas()
        if "create_event" not in schemas:  # community server
            if "repeat" in args:
                raise McpError("This server cannot create recurring events")
            if kind == "delete" and not args.get("date"):
                raise McpError("The event's date is required to delete it on this server")
            if "who" in args:
                args["assigned_to"] = args.pop("who")
            args.pop("repeat", None)
            args.pop("until", None)
            args.pop("recurring", None)
            tool = {"create": "create_calendar_event", "update": "update_calendar_event",
                    "delete": "delete_calendar_event"}[kind]
            return await self.call_tool(tool, args)

        only_this = args.pop("only_this_occurrence", False)
        recurring = args.pop("recurring", False)
        args.pop("date", None)
        if kind == "create":
            tool = "create_recurring_event" if args.get("repeat") else "create_event"
            if tool == "create_recurring_event" and "create_recurring_event" not in schemas:
                raise McpError("This server cannot create recurring events")
        elif kind == "update":
            tool = "edit_event"
            if only_this:
                args["scope"] = "this_event"
        else:
            tool = "delete_event"
            if only_this:
                args["scope"] = "this_event"
            elif recurring:
                args["scope"] = "whole_series"
        return await self.call_tool(tool, self._official_args(tool, args))

    async def list_family_members(self) -> dict[str, Any]:
        return await self.call_tool("list_family_members")

    async def get_events(self, start: date, end: date) -> list[FamilyWallEvent]:
        """Events for the inclusive local-day range, split into <=62-day server queries."""
        events: dict[str, FamilyWallEvent] = {}
        cursor = start
        while cursor <= end:
            chunk_end = min(end, cursor + timedelta(days=MAX_RANGE_DAYS - 1))
            for event in await self._get_chunk(cursor, chunk_end):
                events[event.uid] = event
            cursor = chunk_end + timedelta(days=1)
        return sorted(events.values(), key=lambda e: e.sort_key)

    async def _get_chunk(self, first: date, last: date) -> list[FamilyWallEvent]:
        if await self.is_official():
            return await self._official_chunk(first, last)
        if not self._legacy_calendar:
            try:
                data = await self.call_tool(
                    "get_calendar_events",
                    {"start_date": first.isoformat(), "end_date": last.isoformat()},
                )
                return parse_days(data.get("days", []))
            except McpUnknownToolError:
                _LOGGER.info("Server has no get_calendar_events; falling back to get_week_overview")
                self._legacy_calendar = True
        found: list[FamilyWallEvent] = []
        monday = first - timedelta(days=first.weekday())
        while monday <= last:
            try:
                data = await self.call_tool(
                    "get_week_overview",
                    {"reference_date": monday.isoformat(), "week_starts_on": "monday"},
                )
            except McpUnknownToolError as err:
                tools = await self.list_tools()
                raise McpError(
                    "This server offers neither get_calendar_events nor get_week_overview. "
                    f"Available tools: {format_tools(tools)}"
                ) from err
            found.extend(parse_days(data.get("days", [])))
            monday += timedelta(days=7)
        return found
