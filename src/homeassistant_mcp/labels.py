"""Label id validation shared by the tool modules (must not import `server`)."""

from __future__ import annotations

import re

_LABEL_ID_RE = re.compile(r"^[a-z0-9_\-]+$")
LABEL_ID_ERROR = "Error: `label` must be a label_id (lowercase letters, digits, `_`, `-`)."


def valid_label_id(label: str) -> bool:
    """True if `label` is safe to interpolate into a template as a label id."""
    return _LABEL_ID_RE.fullmatch(label) is not None
