"""Pipe: circle swept along the routed polyline, square corners rounded into long-radius elbows."""
import geom
from parts.core import Part
from parts.flange import flange

MIN_D = 0.015  # m: impulse lines stay visible
ELBOW_R = 1.5  # bend radius / pipe diameter (long-radius elbow)


def pipe(points: list, d: float, mat, flanges: list[tuple] = ()) -> Part:
    """`flanges`: (centre, direction) pairs, e.g. at equipment nozzles."""
    d = max(d, MIN_D)
    p = Part()
    path = geom.fillet(points, max(ELBOW_R * d, 0.03))
    p.tube(geom.frames(path), d / 2, mat)
    for centre, direction in flanges:
        flange(p, centre, direction, d)
    return p
