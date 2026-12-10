"""Pump, compressor and plain block: drawn inside the body box, on a concrete plinth down to grade.

Local frame: body centre, X = skid length before `rotation_deg` about Z.
"""
from parts import materials
from parts.core import Part
from parts.vessel import _placer


def _plinth(p: Part, e: dict, at, rot) -> float:
    """Concrete plinth from grade to the body bottom; returns local z of the body bottom."""
    l, w, h = e["size"]
    grade, bottom = -e["position"][2], -h / 2
    if bottom - grade > 1e-3:
        p.box(at(0, 0, (grade + bottom) / 2), (l * 1.05, w * 1.1, bottom - grade), materials.get("concrete"), rot)
    return bottom


def pump(e: dict) -> Part:
    l, w, h = e["size"]
    c, rot, at = _placer(e)
    p = Part()
    bottom = _plinth(p, e, at, rot)
    skid = 0.1 * h
    p.box(at(0, 0, bottom + skid / 2), (l, w, skid), materials.get("steel_dark"), rot)
    base = bottom + skid
    rm = min(w, h - skid) * 0.4  # motor radius
    p.cylinder(at(-0.48 * l, 0, base + rm), at(-0.02 * l, 0, base + rm), rm, materials.get("motor"))
    p.cylinder(at(-0.02 * l, 0, base + rm), at(0.12 * l, 0, base + rm), 0.3 * rm, materials.get("steel_dark"))
    rc = min(0.5 * (h - skid), 0.18 * l)  # volute casing, axis along Y
    p.cylinder(at(0.3 * l, -0.3 * w, base + rc), at(0.3 * l, 0.3 * w, base + rc), rc, materials.get("machine"))
    p.cylinder(at(0.12 * l, 0, base + rm), at(0.3 * l, 0, base + rm), 0.45 * rm, materials.get("machine"))
    return p


def compressor(e: dict) -> Part:
    l, w, h = e["size"]
    c, rot, at = _placer(e)
    p = Part()
    bottom = _plinth(p, e, at, rot)
    skid = 0.08 * h
    p.box(at(0, 0, bottom + skid / 2), (l, w, skid), materials.get("steel_dark"), rot)
    base = bottom + skid
    body_h = 0.6 * (h - skid)
    rm = min(w, h - skid) * 0.35
    p.cylinder(at(-0.48 * l, 0, base + rm), at(-0.08 * l, 0, base + rm), rm, materials.get("motor"))
    p.box(at(0.2 * l, 0, base + body_h / 2), (0.5 * l, 0.7 * w, body_h), materials.get("machine"), rot)
    rcyl = min(0.12 * l, 0.25 * (h - skid))
    for x in (0.08 * l, 0.32 * l):  # cylinders across the frame
        p.cylinder(at(x, -0.5 * w, base + body_h * 0.6), at(x, 0.5 * w, base + body_h * 0.6), rcyl,
                   materials.get("steel"))
    return p


def block(e: dict) -> Part:
    l, w, h = e["size"]
    c, rot, at = _placer(e)
    p = Part()
    _plinth(p, e, at, rot)
    p.box(at(0, 0, 0), (l, w, h), materials.get("steel"), rot)
    return p
