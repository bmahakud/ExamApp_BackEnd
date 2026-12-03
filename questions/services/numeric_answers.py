"""Shared parsing for numerical answer keys and responses."""

import math
import re
from typing import Optional


_NUMERIC_WITH_UNIT_RE = re.compile(
    r'^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(?:\s*[a-zA-Z°%µΩ][a-zA-Z0-9°%/^²³·\-\s]*)?\s*$'
)


def parse_numeric_value(raw) -> Optional[float]:
    """Parse a numeric value, stripping an optional trailing unit (e.g. '4 m')."""
    if raw is None:
        return None
    text = str(raw).strip().replace('\u03bc', '\u00b5')
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        match = _NUMERIC_WITH_UNIT_RE.match(text)
        if not match:
            return None
        value = float(match.group(1))
    return value if math.isfinite(value) else None
