# FamilyWall (MCP) for Home Assistant

Integrates the FamilyWall family calendar into Home Assistant via a **FamilyWall MCP server**:

- Calendar entity for dashboards (Calendar card, agenda, automations/triggers)
- Create, edit, and delete events from Home Assistant—they appear in the FamilyWall app
- Events created or edited in the app are synced via polling (every 5 minutes by default; configurable from 1–60 minutes)
- **OAuth 2.1 with PKCE and refresh tokens:** Sign in once during setup; Home Assistant then refreshes access automatically (access token: ~1 hour; refresh token: ~30 days, with rotation)

The redirect uses `https://my.home-assistant.io/redirect/oauth`.

## Official server `mcp.familywall.com` (recommended)

Simply enter `https://mcp.familywall.com/mcp` and sign in with your FamilyWall email and password (select a circle, then choose *Allow*). No server setup is needed. The connection g>

Tools used: `list_events`, `create_event`, `create_recurring_event`, `edit_event`, `delete_event`. Times without a time zone are interpreted and written as Home Assistant local time. How>

## Installation

**HACS:** Add the repository as a *Custom repository* (category *Integration*), install it, and restart Home Assistant.
**Manual:** Copy the `familywall` folder to `<config>/custom_components/` and restart Home Assistant.
