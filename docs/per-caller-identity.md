# Per-caller identity

Each person who uses the HTTP server acts in Home Assistant as themselves. Issue: #23.

## How a call is decided

1. Cloudflare Access signs the caller in, and the middleware re-validates the JWT (`access.py`).
2. The verified email picks one entry of `HA_IDENTITIES`. No entry: 403, before the MCP app.
3. The entry's role decides which tools are listed and callable (`server.py`).
4. The tool gets that person's own clients, built with their own token (`callers.py`).
5. For a `household` caller, every service call passes `check_service` (`household.py`).

The identity is read from each HTTP request, never from the MCP session, so someone else's
session id does not lend their token. In this mode the lifespan context has no shared client:
a tool that skips `get_ha()`/`get_ws()` fails instead of acting as someone else.

Stdio, and HTTP with `HA_REQUIRE_ACCESS_JWT=false`, have no caller to verify. They use
`HA_TOKEN` and every tool, as before.

## Configuration

```json
[
  {"name": "alex", "emails": ["alex@example.com"], "role": "owner", "token_env": "HA_TOKEN"},
  {"name": "sam", "emails": ["sam@example.com"], "role": "household",
   "token_env": "HA_TOKEN_SAM", "deny_entities": ["button.router_*"]}
]
```

`token_env` names a variable; the token itself is never in this list. The server does not start
when the list is empty, a token variable is unset, two entries share a name, an email or a
token, an owner has `deny_entities`, or several owners are listed while `HA_WS_TOKEN` is set.

## Roles

| | `owner` | `household` |
|---|---|---|
| Tools | all, behind the existing `HA_*_ENABLED` gates | `HOUSEHOLD_TOOLS` |
| Services | any | `HOUSEHOLD_SERVICES`, with the listed data keys only, on exact entity ids of the same domain |
| `deny_entities` | not allowed | may be read, not controlled |
| Automations | all | run only, with their conditions respected |
| Home Assistant user | admin | must **not** be an admin |

A new tool is owner-only until it is added to `HOUSEHOLD_TOOLS`.

**Why limit tools and the token.** Hiding tools alone is shallow: one mistake in the list would
be a full-rights mistake. With a non-admin token, Home Assistant itself refuses registry, person
and integration writes. The token alone is not enough either: Home Assistant does not check
permissions on most service calls, so a raw `rest_command` can skip a guard that lives inside a
script. `check_service` covers that gap.

**Scripts and automations run without caller variables.** Home Assistant lets `variables` in the
call override the script's or automation's own, which can defeat a condition or change which
service a script calls. So a household caller cannot fill in script fields.

**These limits apply to this connector only.** The same person can still do whatever their
account allows in the Home Assistant app.

**Group targets are refused** (`area_id`, `label_id`, `floor_id`, `device_id`, `all`) for a
household caller, because a group could hold a denied entity. A script, scene or group entity
can still act on one: deny that entity too if it matters.

**The admin check.** Before a household caller's first tool call, and hourly after that, the
server asks Home Assistant who the token belongs to, and refuses an admin's. That catches a
token created while signed in as the wrong person.

## Areas and labels without the template API

`POST /api/template` needs an admin token. `HouseholdClient` computes areas and labels from the
registry lists, which any user may read, with the same rule as `area_entities`: an entity's own
area, else its device's area. The owner still uses templates.

## Audit

The `homeassistant_mcp.audit` logger prefixes each line with `caller=<name>`, never the email.
Every call to a tool that can change something gets a `tool=<name>` line ending in `returned`,
`failed`, or `cancelled, outcome unknown`, and every refusal a `REFUSED` line. `returned` is not
proof of a change: a tool can return an error as text.
Reads are not logged by person. Home Assistant's own logbook shows the person as well, because
the token is theirs.

## Rollout order

`HA_IDENTITIES` replaces `HA_ACCESS_ALLOWED_EMAILS`. Put the list and every token in the
deployment **before** this image: older images ignore them, and this one will not start
without them.
