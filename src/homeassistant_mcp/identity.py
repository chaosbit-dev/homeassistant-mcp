"""Who may call the server, in which role, and with which Home Assistant token.

`HA_IDENTITIES` is a JSON list of people. The Access middleware turns the verified email
of each request into one of these identities, and every tool call then uses that
identity's own Home Assistant token. Design: docs/per-caller-identity.md.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant_mcp.config import Settings

Role = Literal["owner", "household"]

# Where the Access middleware leaves the caller's identity on the ASGI scope.
IDENTITY_SCOPE_KEY = "homeassistant_mcp.identity"


class IdentityError(Exception):
    """The identity list is unusable, or a request carries no identity."""


class IdentityConfig(BaseModel):
    """One `HA_IDENTITIES` entry as configured: the token is named, never held."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    # Audit lines carry the name, so it is a plain slug: no spaces, newlines or `%`.
    name: str = Field(pattern=r"^[a-z0-9_-]+$")
    emails: list[str] = Field(min_length=1)
    role: Role
    # A variable name, never a token: the pattern rejects a pasted one before it can be logged.
    token_env: str = Field(pattern=r"^[A-Z][A-Z0-9_]*$")
    deny_entities: list[str] = Field(
        default_factory=list,
        description="Entity id globs a household caller may not control. Reads still work.",
    )


@dataclass(frozen=True)
class Identity:
    name: str
    role: Role
    token: str = field(repr=False)
    ws_token: str = field(repr=False)
    deny_entities: tuple[str, ...] = ()


def load_identities(settings: Settings, environ: Mapping[str, str]) -> dict[str, Identity]:
    """Resolve the identity list to lower-cased email -> identity, or raise IdentityError."""
    if not settings.identities:
        raise IdentityError("HA_IDENTITIES is empty: no one could call this server.")
    if settings.ws_token and sum(e.role == "owner" for e in settings.identities) > 1:
        raise IdentityError("HA_WS_TOKEN belongs to one owner; unset it to list several.")
    by_email: dict[str, Identity] = {}
    names: set[str] = set()
    tokens: set[str] = set()
    for entry in settings.identities:
        if entry.name in names:
            raise IdentityError(f"Identity {entry.name!r} appears more than once.")
        names.add(entry.name)
        if entry.deny_entities and entry.role == "owner":
            # Ignoring it would look like protection that is not there.
            raise IdentityError(f"Identity {entry.name!r} is an owner: drop deny_entities.")
        token = environ.get(entry.token_env, "").strip()
        if not token:
            raise IdentityError(f"Identity {entry.name!r}: {entry.token_env} is not set.")
        if token in tokens:
            raise IdentityError(f"Identity {entry.name!r} shares a token with another identity.")
        tokens.add(token)
        # HA_WS_TOKEN is the owner's admin token. A household caller never gets it.
        ws_token = (settings.ws_token or token) if entry.role == "owner" else token
        identity = Identity(
            name=entry.name,
            role=entry.role,
            token=token,
            ws_token=ws_token,
            deny_entities=tuple(p.strip().lower() for p in entry.deny_entities),
        )
        for raw in entry.emails:
            email = raw.strip().lower()
            if not email:
                raise IdentityError(f"Identity {entry.name!r} has an empty email.")
            if email in by_email:
                raise IdentityError(f"Identity {entry.name!r} repeats an email already listed.")
            by_email[email] = identity
    return by_email
