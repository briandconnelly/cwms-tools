"""Whether two reported units name the same physical unit (#277).

Numbers are compared only when both units are known and equal. Nothing is converted:
levels are requested in the observation's own unit, which CDA echoes back, so a
difference means the comparison cannot be trusted.
"""

from __future__ import annotations

from typing import Any

#: `EN`/`SI` name unit systems, not units: `EN` can mean ft, cfs or degF.
UNIT_SYSTEMS = frozenset({"en", "si"})

#: Labels that say the unit is not known; two of them agreeing proves nothing. Not an
#: allowlist of CDA's units: a frozen copy would stop comparing any unit CDA adds.
_PLACEHOLDERS = frozenset(
    {"unknown", "undefined", "unspecified", "none", "null", "nan", "n/a", "na", "-", "--", "?"}
)

#: Spellings of one unit, copied from CDA's `GET /units` (read 2026-12-24), for the units
#: CWMS levels commonly use. Matched case-insensitively: in that listing no spelling,
#: casefolded, belongs to two units. Other units must match exactly.
_ALIASES: tuple[frozenset[str], ...] = tuple(
    frozenset(group)
    for group in (
        ("ft", "feet", "foot"),
        ("m", "meter", "meters", "metre", "metres"),
        ("in", "inch", "inches"),
        ("mm", "millimeter", "millimeters"),
        ("ac-ft", "acft", "acre-feet", "acre-ft"),
        ("1000 ac-ft", "kaf"),
        ("m3", "cu m", "cu meter", "cu meters", "cubic meters"),
        ("cfs", "ft3/s", "ft3/sec", "ft^3/s", "cu-ft/sec", "cuft/sec", "cusecs"),
        ("kcfs", "1000 cfs", "1000 cu-ft/sec", "1000 ft3/sec"),
        ("cms", "m3/s", "m3/sec", "cu-meters/sec"),
        ("c", "degc", "deg c", "deg-c", "celsius", "centigrade"),
        ("f", "degf", "deg f", "deg-f", "fahrenheit"),
        ("%", "percent"),
        ("mg/l", "milligrams per liter"),
    )
)


def physical_unit(raw: Any) -> str | None:
    """`raw` as a usable unit, or None when missing, blank, a placeholder or a unit system."""
    if not isinstance(raw, str):
        return None
    unit = raw.strip()
    return unit if unit and unit.casefold() not in UNIT_SYSTEMS | _PLACEHOLDERS else None


def same_unit(a: Any, b: Any) -> bool:
    """True only when both are known physical units that name the same one."""
    left, right = physical_unit(a), physical_unit(b)
    if left is None or right is None:
        return False
    if left == right:
        return True
    pair = {left.casefold(), right.casefold()}
    return any(pair <= group for group in _ALIASES)


__all__ = ["physical_unit", "same_unit"]
