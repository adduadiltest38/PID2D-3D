"""Polyline geometry for pipes: plain Python (no bpy), so pytest can check it outside Blender.

Points are (x, y, z) tuples in metres.
"""
import math

Vec3 = tuple[float, float, float]
EPS = 1e-6


def sub(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def add(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def scale(a: Vec3, s: float) -> Vec3:
    return (a[0] * s, a[1] * s, a[2] * s)


def dot(a: Vec3, b: Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def cross(a: Vec3, b: Vec3) -> Vec3:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def length(a: Vec3) -> float:
    return math.sqrt(dot(a, a))


def unit(a: Vec3) -> Vec3:
    n = length(a)
    return (0.0, 0.0, 0.0) if n < EPS else scale(a, 1 / n)


def clean(points: list[Vec3]) -> list[Vec3]:
    """Drop repeated points and middle points of straight runs (keeps the two ends)."""
    out: list[Vec3] = []
    for p in points:
        p = tuple(float(v) for v in p)
        if out and length(sub(p, out[-1])) < EPS:
            continue
        if len(out) >= 2:
            d0, d1 = unit(sub(out[-1], out[-2])), unit(sub(p, out[-1]))
            if length(cross(d0, d1)) < EPS and dot(d0, d1) > 0:
                out[-1] = p
                continue
        out.append(p)
    return out


def fillet(points: list[Vec3], radius: float, steps: int = 6) -> list[Vec3]:
    """Round each square corner with a quarter arc (an elbow).

    The radius shrinks so two neighbouring elbows never share more than half a segment each.
    Non-square corners (and U-turns) stay sharp.
    """
    pts = clean(points)
    if len(pts) < 3 or radius <= 0:
        return pts
    out = [pts[0]]
    for prev, p, nxt in zip(pts, pts[1:], pts[2:]):
        a, b = unit(sub(p, prev)), unit(sub(nxt, p))
        r = min(radius, 0.49 * length(sub(p, prev)), 0.49 * length(sub(nxt, p)))
        if abs(dot(a, b)) > 1e-3 or r < EPS:
            out.append(p)
            continue
        centre = add(sub(p, scale(a, r)), scale(b, r))
        for i in range(steps + 1):
            t = (math.pi / 2) * i / steps
            out.append(add(centre, add(scale(b, -r * math.cos(t)), scale(a, r * math.sin(t)))))
    out.append(pts[-1])
    return out


def trim(points: list[Vec3], start: float, end: float, keep: float = 0.01) -> list[Vec3]:
    """Shorten the polyline by `start` / `end` metres along its first / last segment.

    Each cut stops `keep` short of that segment's other end (a short pipe is cut less, never flipped).
    """
    pts = clean(points)
    if len(pts) < 2:
        return pts
    share = 2 if len(pts) == 2 else 1  # one segment: each end may take half of it
    first, last = sub(pts[1], pts[0]), sub(pts[-2], pts[-1])
    cut0 = min(max(start, 0.0), max(length(first) - keep, 0.0) / share)
    cut1 = min(max(end, 0.0), max(length(last) - keep, 0.0) / share)
    pts[0] = add(pts[0], scale(unit(first), cut0))
    pts[-1] = add(pts[-1], scale(unit(last), cut1))
    return pts


def extend(points: list[Vec3], start: float, end: float) -> list[Vec3]:
    """Lengthen the polyline by `start` / `end` metres straight on (a nozzle stub into a body)."""
    pts = clean(points)
    if len(pts) < 2:
        return pts
    pts[0] = add(pts[0], scale(unit(sub(pts[0], pts[1])), start))
    pts[-1] = add(pts[-1], scale(unit(sub(pts[-1], pts[-2])), end))
    return pts


def point_at(points: list[Vec3], offset: float) -> tuple[Vec3, Vec3]:
    """(point, unit direction) at `offset` metres along the polyline (clamped to its ends)."""
    pts = clean(points)
    if len(pts) < 2:
        return (pts[0] if pts else (0.0, 0.0, 0.0)), (1.0, 0.0, 0.0)
    left = max(offset, 0.0)
    for i, (a, b) in enumerate(zip(pts, pts[1:])):
        seg = length(sub(b, a))
        if left <= seg or i == len(pts) - 2:
            t = 0.0 if seg < EPS else min(left / seg, 1.0)
            return add(a, scale(sub(b, a), t)), unit(sub(b, a))
        left -= seg
    return pts[-1], unit(sub(pts[-1], pts[-2]))


def any_normal(t: Vec3) -> Vec3:
    """A unit vector at right angles to `t`."""
    helper = (0.0, 0.0, 1.0) if abs(t[2]) < 0.9 else (1.0, 0.0, 0.0)
    return unit(cross(t, helper))


def frames(points: list[Vec3]) -> list[tuple[Vec3, Vec3, Vec3]]:
    """(point, tangent, normal) per point; normals parallel-transported so tube rings never twist."""
    n = len(points)
    if n < 2:
        return []
    tangents = []
    for i in range(n):
        if i == 0:
            t = sub(points[1], points[0])
        elif i == n - 1:
            t = sub(points[-1], points[-2])
        else:
            t = add(unit(sub(points[i], points[i - 1])), unit(sub(points[i + 1], points[i])))
            if length(t) < EPS:  # U-turn: keep the incoming direction
                t = sub(points[i], points[i - 1])
        tangents.append(unit(t))
    normal = any_normal(tangents[0])
    out = [(points[0], tangents[0], normal)]
    for i in range(1, n):
        normal = sub(normal, scale(tangents[i], dot(normal, tangents[i])))  # project onto the new ring plane
        normal = unit(normal) if length(normal) > EPS else any_normal(tangents[i])
        out.append((points[i], tangents[i], normal))
    return out
