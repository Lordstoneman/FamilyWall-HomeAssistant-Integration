"""Constants for the FamilyWall (MCP) integration."""

from datetime import timedelta

DOMAIN = "familywall"

CONF_MCP_URL = "mcp_url"
CONF_CLIENT_ID = "client_id"
CONF_AUTHORIZE_URL = "authorize_url"
CONF_TOKEN_URL = "token_url"
CONF_RESOURCE = "resource"
CONF_SCOPE = "scope"
CONF_SCAN_INTERVAL = "scan_interval"  # minutes, stored in entry.options
CONF_DEFAULT_WHO = "default_who"  # member names, stored in entry.options

DEFAULT_SCAN_INTERVAL = 5
DEFAULT_SCOPE = "familywall"

# The FamilyWall MCP server limits one calendar query to 62 days.
PAST_DAYS = 7
FUTURE_DAYS = 54
MAX_DIRECT_RANGE = timedelta(days=186)

ATTR_EVENT_ID = "event_id"
ATTR_ASSIGNED_TO = "assigned_to"
