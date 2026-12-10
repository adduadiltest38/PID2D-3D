"""Vessels: cylinder + 2:1 elliptical heads, inside the scene body box (pipes were routed around that box).

`vessel_h` sits on two saddles, `vessel_v` on a skirt. Local frame: body centre, X = vessel axis
(horizontal) before `rotation_deg` about Z; grade is at local z = -centre z.
"""
import math

from mathutils import Matrix, Vector

from parts import materials
from parts.core import SEG_BIG, Part


def _placer(e: dict):
    c = Vector(e["position"])
    rot = Matrix.Rotation(math.radians(e.get("rotation_deg", 0.0)), 3, "Z")
    return c, rot, (lambda x, y, z: c + rot @ Vector((x, y, z)))


def vessel_h(e: dict) -> Part:
    length, dia = e["size"][0], e["size"][1]
    c, rot, at = _placer(e)
    r, head = dia / 2, min(dia / 4, length / 4)
    steel, dark = materials.get("steel"), materials.get("steel_dark")
    p = Part()
    p.cylinder(at(-length / 2 + head, 0, 0), at(length / 2 - head, 0, 0), r, steel, SEG_BIG)
    for sign in (-1, 1):
        p.ellipsoid(at(sign * (length / 2 - head), 0, 0), (head, r, r), steel, rot, SEG_BIG)
    grade = -c.z
    top = -0.3 * r  # saddle top tucked under the shell
    width = min(max(0.12 * dia, 0.1), 0.4)
    for sign in (-1, 1):
        x = sign * 0.6 * (length / 2 - head)
        if top > grade:
            p.box(at(x, 0, (grade + top) / 2), (width, 0.8 * dia, top - grade), dark, rot)
            p.box(at(x, 0, grade + 0.01), (width * 1.6, 0.9 * dia, 0.02), dark, rot)
    return p


def vessel_v(e: dict) -> Part:
    dia, length = e["size"][0], e["size"][2]
    c, rot, at = _placer(e)
    r, head = dia / 2, min(dia / 4, length / 4)
    steel, dark = materials.get("steel"), materials.get("steel_dark")
    p = Part()
    p.cylinder(at(0, 0, -length / 2 + head), at(0, 0, length / 2 - head), r, steel, SEG_BIG)
    for sign in (-1, 1):
        p.ellipsoid(at(0, 0, sign * (length / 2 - head)), (r, r, head), steel, rot, SEG_BIG)
    grade, skirt_top = -c.z, -length / 2 + head
    if skirt_top > grade:
        p.cylinder(at(0, 0, grade), at(0, 0, skirt_top), 0.98 * r, dark, SEG_BIG)
        p.cylinder(at(0, 0, grade), at(0, 0, grade + 0.03), 1.15 * r, dark, SEG_BIG)
    return p
