"""Default sizes for equipment and valves without datasheet dimensions (conceptual model).

Cylinders (vessels, tanks, heaters, exchangers): `diameter_m`, `length_m`, `orientation`
(length = seam-to-seam / tangent-to-tangent, or height when vertical).
Skids (pumps, compressors): `length_m`, `width_m`, `height_m`.
Valves: `line_size_in` (from the pipes on either side) and face-to-face `length_m`.
Every value set here is marked `dims_source = "default"`.
"""
import re

from app.schemas.graph import Edge

DEFAULT_LINE_SIZE_IN = 2.0

# (subtype keywords, attrs). First match wins; keywords are matched as substrings of the subtype.
_EQUIPMENT: tuple[tuple[tuple[str, ...], dict], ...] = (
    (("compressor",), {"length_m": 3.0, "width_m": 1.5, "height_m": 1.8}),
    (("pump",), {"length_m": 1.5, "width_m": 0.6, "height_m": 0.8}),
    (("tank",), {"diameter_m": 4.0, "length_m": 5.0, "orientation": "vertical"}),
    (("exchanger", "cooler"), {"diameter_m": 0.6, "length_m": 4.0, "orientation": "horizontal"}),
    (("heater",), {"diameter_m": 1.2, "length_m": 5.0, "orientation": "horizontal"}),
    (("wellhead", "well_head"), {"diameter_m": 0.3, "length_m": 2.0, "orientation": "vertical"}),
    (("scrubber", "column", "tower", "_v"), {"diameter_m": 1.2, "length_m": 3.6, "orientation": "vertical"}),
    (("separator", "vessel", "drum", "filter", "receiver", "_h"),
     {"diameter_m": 1.5, "length_m": 4.5, "orientation": "horizontal"}),
)
_EQUIPMENT_FALLBACK = {"length_m": 1.0, "width_m": 1.0, "height_m": 1.0}

# Approximate ASME B16.10 class 150 gate valve face-to-face length (m) by nominal size (in).
_VALVE_LENGTH_M = ((0.5, 0.108), (1, 0.127), (1.5, 0.165), (2, 0.178), (3, 0.203), (4, 0.229),
                   (6, 0.267), (8, 0.292), (10, 0.330), (12, 0.356), (14, 0.381), (16, 0.406))

_FRACTION_RE = re.compile(r"(?:(\d+)[- ])?(\d+)/(\d+)\s*(?:\"|”|''|IN\b|INCH)", re.IGNORECASE)
_INCH_RE =re.compile(r"(\d+(?:\.\d+)?)\s*(?:\"|”|''|IN\b|INCH)", re.IGNORECASE)
_MM_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*MM\b", re.IGNORECASE)
_DN_RE = re.compile(r"\bDN\s*(\d+)", re.IGNORECASE)
_BARE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*$")
MAX_BARE_IN = 48  # a bare number above this is more likely mm than inches: not guessed


def equipment_defaults(subtype: str | None) -> dict:
    """Default dimension attrs for an equipment subtype (copy; caller may change it)."""
    sub = (subtype or "").lower()
    for keywords, attrs in _EQUIPMENT:
        if any(k in sub for k in keywords):
            return dict(attrs)
    return dict(_EQUIPMENT_FALLBACK)


def parse_line_size(size: str | None) -> float | None:
    """Pipe size as drawn -> inches: '8"' -> 8, '1-1/2"' -> 1.5, '88,9 mm' -> 3.5, 'DN150' -> 5.91, '6' -> 6."""
    if not size:
        return None
    if m := _FRACTION_RE.search(size):
        whole, num, den = m.groups()
        return int(whole or 0) + int(num) / int(den) if int(den) else None
    if m := _INCH_RE.search(size):
        return float(m.group(1))
    if m := _MM_RE.search(size):
        return round(float(m.group(1).replace(",", ".")) / 25.4, 2)
    if m := _DN_RE.search(size):
        return round(int(m.group(1)) / 25.4, 2)
    if (m := _BARE_RE.match(size)) and float(m.group(1)) <= MAX_BARE_IN:
        return float(m.group(1))
    return None


def valve_length_m(size_in: float) -> float:
    """Face-to-face length of the nearest listed size at or below `size_in`; above 16" ~ 1 x size."""
    if size_in > _VALVE_LENGTH_M[-1][0]:
        return round(0.0254 * size_in, 3)
    return next((length for nps, length in reversed(_VALVE_LENGTH_M) if size_in >= nps), _VALVE_LENGTH_M[0][1])


def valve_defaults(edges: list[Edge]) -> dict:
    """`edges` = the valve's edges. Line size = biggest size written on its pipes, else 2"."""
    sizes = [s for e in edges if e.service != "signal" if (s := parse_line_size(e.size)) is not None]
    size = max(sizes, default=DEFAULT_LINE_SIZE_IN)
    return {"line_size_in": size, "length_m": valve_length_m(size)}
