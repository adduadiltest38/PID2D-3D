"""Flange: a raised disc around a pipe end, sized from the nominal pipe diameter."""
from mathutils import Vector

from parts import materials
from parts.core import Part


def thickness(d: float) -> float:
    return max(0.02, 0.12 * d)


def flange(p: Part, centre, direction, d: float) -> None:
    """Disc centred on `centre`, its face normal along `direction`, for a pipe of diameter `d`."""
    c, n = Vector(centre), Vector(direction).normalized()
    t = thickness(d)
    p.cylinder(c - n * (t / 2), c + n * (t / 2), 0.95 * d + 0.01, materials.get("flange"))
