"""Valves: flanged body along the flow axis plus a variant top (handwheel, lever, actuator, bonnet).

Variant from the subtype text: gate / globe / ball / check / control / shutdown / relief (PSV);
anything else is drawn as a gate valve. Local frame: X = flow axis, Z = stem (up, or toward the
front for a vertical valve).
"""
from mathutils import Vector

from parts import materials
from parts.core import Part, frame
from parts.flange import flange, thickness

MIN_D = 0.02  # m: smaller valves are drawn at 3/4" so they stay visible
_VARIANTS = (  # (keywords, variant), first match wins
    (("relief", "psv", "prv", "safety"), "relief"),
    (("shutdown", "sdv", "esd", "xv"), "shutdown"),
    (("control", "cv", "fcv", "lcv", "pcv"), "control"),
    (("check", "nrv"), "check"),
    (("ball",), "ball"),
    (("globe", "needle"), "globe"),
    (("gate",), "gate"),
)
_FRAMES = {"x": ((1, 0, 0), (0, 0, 1)), "y": ((0, 1, 0), (0, 0, 1)), "z": ((0, 0, 1), (0, -1, 0))}


def variant(subtype: str | None) -> str:
    text = (subtype or "").lower()
    return next((v for words, v in _VARIANTS if any(w in text for w in words)), "gate")


def valve(v: dict) -> Part:
    c = Vector(v["position"])
    rot = frame(*_FRAMES[v["axis"]])
    d = max(v["size_in"] * 0.0254, MIN_D)
    half = v["length_m"] / 2
    t = thickness(d)

    def at(x, y, z):
        return c + rot @ Vector((x, y, z))

    red, wheel, act = materials.get("valve"), materials.get("handwheel"), materials.get("actuator")
    kind = variant(v.get("subtype"))
    p = Part()
    for sign in (-1, 1):
        flange(p, at(sign * (half - t / 2), 0, 0), rot @ Vector((1, 0, 0)), d)
    if kind in ("globe", "control", "relief"):
        p.cylinder(at(-half + t, 0, 0), at(half - t, 0, 0), 0.4 * d, red)
        p.sphere(at(0, 0, 0), min(0.8 * d, half), red)
    elif kind in ("ball", "shutdown"):
        p.cylinder(at(-half + t, 0, 0), at(half - t, 0, 0), 0.45 * d, red)
        p.sphere(at(0, 0, 0), min(0.75 * d, half), red)
    else:
        p.cylinder(at(-half + t, 0, 0), at(half - t, 0, 0), 0.55 * d, red)

    stem = max(0.06 * d, 0.006)
    if kind in ("gate", "globe"):
        p.cone(at(0, 0, 0), at(0, 0, 1.2 * d), 0.5 * d, 0.3 * d, red)
        p.cylinder(at(0, 0, 1.2 * d), at(0, 0, 2.2 * d), stem, materials.get("steel_dark"))
        p.cylinder(at(0, 0, 2.2 * d), at(0, 0, 2.2 * d + max(0.08 * d, 0.01)), 0.8 * d, wheel)
    elif kind == "ball":
        p.cylinder(at(0, 0, 0), at(0, 0, 0.95 * d), stem * 2, materials.get("steel_dark"))
        p.box(at(0.6 * d, 0, 0.95 * d), (1.6 * d, 0.15 * d, 0.08 * d), wheel, rot)
    elif kind == "check":
        p.cylinder(at(0, 0, 0), at(0, 0, 0.8 * d), 0.5 * d, red)
        p.cylinder(at(0, 0, 0.8 * d), at(0, 0, 0.9 * d), 0.6 * d, materials.get("flange"))
    elif kind == "control":
        ra = max(1.2 * d, 0.12)
        p.cylinder(at(0, 0, 0), at(0, 0, 2.0 * d + 0.1), stem * 2, materials.get("steel_dark"))
        p.ellipsoid(at(0, 0, 2.0 * d + 0.1 + 0.25 * ra), (ra, ra, 0.3 * ra), act, rot)
    elif kind == "shutdown":
        p.cylinder(at(0, 0, 0), at(0, 0, 1.0 * d + 0.05), stem * 2, materials.get("steel_dark"))
        size = max(1.2 * d, 0.12)
        p.box(at(0, 0, 1.0 * d + 0.05 + size / 2), (1.6 * size, size, size), act, rot)
    else:  # relief: side outlet to the back, tall spring bonnet with a cap
        p.cylinder(at(0, 0, 0), at(0, half, 0), 0.4 * d, red)
        flange(p, at(0, half - t / 2, 0), rot @ Vector((0, 1, 0)), d)
        p.cone(at(0, 0, 0), at(0, 0, 2.5 * d + 0.05), 0.45 * d, 0.3 * d, red)
        p.cylinder(at(0, 0, 2.5 * d + 0.05), at(0, 0, 2.8 * d + 0.06), 0.2 * d, materials.get("steel_dark"))
    return p
