"""The one rule for turning an upstream number into a float (#280)."""

from __future__ import annotations

import math
from typing import Any

#: Largest magnitude accepted. Far beyond any hydrologic quantity, and small enough that
#: a delta, sum or mean over a whole history budget cannot overflow to infinity.
MAX_MAGNITUDE = 1e300


def finite_float(raw: Any) -> float | None:
    """`raw` as a finite float, or None when it is missing or not a usable number.

    Numeric strings are accepted. Booleans, NaN, infinities, magnitudes above
    `MAX_MAGNITUDE` and anything unparseable are not. Callers that must tell a genuine
    null from a malformed number check `raw is None` themselves.
    """
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and abs(value) <= MAX_MAGNITUDE else None


__all__ = ["MAX_MAGNITUDE", "finite_float"]
