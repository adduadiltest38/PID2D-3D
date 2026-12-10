"""Instrument: housing + round dial (the P&ID bubble) facing the front (-Y), on a stem.

`on_pipe`: a stem from the pipe surface outward (`stem_dir`, up or to the front) carries the head.
`node`: the head sits where its impulse pipes end, on a thin stand down to grade.
"""
from mathutils import Vector

from parts import materials
from parts.core import Part

HEAD_R = 0.1
STEM_M = 0.35
FRONT = Vector((0, -1, 0))


def instrument(x: dict, stem_dir=(0, 0, 1)) -> Part:
    p = Part()
    yellow, dark = materials.get("instrument"), materials.get("steel_dark")
    base = Vector(x["position"])
    if x["mount"] == "on_pipe":
        head = base + Vector(stem_dir).normalized() * STEM_M
        p.cylinder(base, head, 0.015, dark)
    else:
        head = base
        if head.z > HEAD_R + 0.05:
            p.cylinder(Vector((head.x, head.y, 0.0)), head - Vector((0, 0, HEAD_R)), 0.02, dark)
            p.box(Vector((head.x, head.y, 0.005)), (0.2, 0.2, 0.01), dark)
    p.box(head, (1.2 * HEAD_R, 1.2 * HEAD_R, 1.2 * HEAD_R), yellow)
    p.cylinder(head + FRONT * (0.6 * HEAD_R), head + FRONT * (0.6 * HEAD_R + 0.04), HEAD_R, yellow)
    p.cylinder(head + FRONT * (0.6 * HEAD_R + 0.04), head + FRONT * (0.6 * HEAD_R + 0.045), 0.85 * HEAD_R,
               materials.get("instrument_face"))
    return p
