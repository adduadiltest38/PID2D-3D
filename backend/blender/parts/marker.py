"""Markers: off-sheet connector = hexagon plate across its pipe axis; `other` node = small cube."""
from mathutils import Vector

from parts import materials
from parts.core import Part

AXES = {"x": (1, 0, 0), "y": (0, 1, 0), "z": (0, 0, 1)}


def marker(m: dict) -> Part:
    p = Part()
    c, blue = Vector(m["position"]), materials.get("marker")
    if m["kind"] == "connector":
        n = Vector(AXES[m["axis"]])
        p.cylinder(c - n * 0.04, c + n * 0.04, 0.25, blue, seg=6)
    else:
        p.box(c, (0.2, 0.2, 0.2), blue)
    return p
