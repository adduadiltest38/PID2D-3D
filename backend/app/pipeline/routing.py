"""Pipe routing: orthogonal A* on a 3D grid. Pure, no LLM.

Cells are `GRID_M` cubes. Equipment bodies (+ one cell clearance) and other point nodes are
walls; nothing goes below `MIN_ELEVATION_M`. Each step costs 1, each bend `BEND_COST` more (so
paths keep few bends), and a cell another pipe already uses costs `SHARED_COST` more (pipes
spread out instead of stacking). Equipment ends get a nozzle on the body face that looks at the
other end; valve ends are entered along the valve axis. Paths are simplified to their corners.
"""
import heapq
import itertools
import math
from dataclasses import dataclass

from app.pipeline.layout import GRID_M, MIN_K, Cell, PlacedEquipment, centre_of
from app.schemas.scene import PartType, Vec3

DIRS = ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1))  # index // 2 = axis, ^ 1 = reverse
BEND_COST = 4.0
SHARED_COST = 0.5
MAX_EXPANSIONS = 100_000
PAD_CELLS = 12  # free space around everything for detours
NOZZLE_SHIFT_CELLS = 3  # a taken nozzle slides this far along the face before trying another face
_CYLINDER_AXIS = {PartType.vessel_h: 0, PartType.vessel_v: 2}


@dataclass(frozen=True)
class End:
    """One end of a pipe: grid cell the path starts / ends on, plus the exact end point if it is off-grid."""

    cell: Cell
    point: Vec3 | None = None  # nozzle on the equipment surface (None: the cell centre)
    out_dir: int | None = None  # direction leaving the end (nozzle normal), for bend costs
    axes: frozenset[int] | None = None  # allowed axes for the move into / out of the cell (valves)


class Grid:
    def __init__(self, blocked: set[Cell], cells: list[Cell]):
        self.blocked = set(blocked)
        pts = list(cells) + list(blocked)
        self.lo = tuple(min(c[a] for c in pts) - PAD_CELLS for a in range(3))
        self.hi = tuple(max(c[a] for c in pts) + PAD_CELLS for a in range(3))
        self.lo = (self.lo[0], self.lo[1], MIN_K)
        self.used: dict[Cell, int] = {}

    def inside(self, c: Cell) -> bool:
        return all(self.lo[a] <= c[a] <= self.hi[a] for a in range(3))

    def mark(self, path: list[Cell]) -> None:
        for c in path:
            self.used[c] = self.used.get(c, 0) + 1

    def can_enter(self, end: End, target: Cell) -> bool:
        """Some free neighbour of `end` lies along one of its allowed axes (else an axis-bound search is hopeless)."""
        if end.axes is None:
            return True
        c = end.cell
        for nd, step in enumerate(DIRS):
            nxt = (c[0] + step[0], c[1] + step[1], c[2] + step[2])
            if nd // 2 in end.axes and self.inside(nxt) and (nxt not in self.blocked or nxt == target):
                return True
        return False

    def astar(self, start: End, goal: End) -> list[Cell] | None:
        """Cheapest orthogonal cell path start -> goal, or None (walled in / too far)."""
        s, g = start.cell, goal.cell
        if s == g:
            return [s]
        if not (self.can_enter(start, g) and self.can_enter(goal, s)):
            return None
        counter = itertools.count()

        def h(c: Cell, d: int | None) -> float:
            """Steps left + the fewest bends still needed (admissible: never more than the true cost)."""
            diff = (g[0] - c[0], g[1] - c[1], g[2] - c[2])
            axes = sum(v != 0 for v in diff)
            bends = max(axes - 1, 0)
            if d is not None and axes and diff[d // 2] * DIRS[d][d // 2] <= 0:
                bends += 1  # heading off every axis that still needs travel: one more turn first
            return abs(diff[0]) + abs(diff[1]) + abs(diff[2]) + BEND_COST * bends

        heap = [(h(s, start.out_dir), 0.0, next(counter), s, start.out_dir)]
        best = {(s, start.out_dir): 0.0}
        came: dict[tuple, tuple] = {}
        expansions = 0
        while heap:
            _, neg, _, cell, d = heapq.heappop(heap)
            cost = abs(neg)
            if cost > best[(cell, d)]:
                continue
            if cell == g:
                if goal.axes is None or (d is not None and d // 2 in goal.axes):
                    return _unwind(came, (cell, d))
                continue  # arrived along the wrong axis: never pass through a node
            expansions += 1
            if expansions > MAX_EXPANSIONS:
                return None
            for nd, step in enumerate(DIRS):
                if d is not None and nd == d ^ 1:
                    continue
                if cell == s and start.axes is not None and nd // 2 not in start.axes:
                    continue
                nxt = (cell[0] + step[0], cell[1] + step[1], cell[2] + step[2])
                if not self.inside(nxt) or (nxt in self.blocked and nxt != g):
                    continue
                new = cost + 1 + (BEND_COST if d is not None and nd != d else 0) + SHARED_COST * self.used.get(nxt, 0)
                if new < best.get((nxt, nd), math.inf):
                    best[(nxt, nd)] = new
                    came[(nxt, nd)] = (cell, d)
                    heapq.heappush(heap, (new + h(nxt, nd), -new, next(counter), nxt, nd))
        return None


def _unwind(came: dict, state: tuple) -> list[Cell]:
    path = [state[0]]
    while state in came:
        state = came[state]
        path.append(state[0])
    return path[::-1]


def corners(path: list[Cell]) -> list[Cell]:
    """Keep the ends and every cell where the direction changes."""
    if len(path) <= 2:
        return list(path)
    out = [path[0]]
    for prev, cur, nxt in zip(path, path[1:], path[2:]):
        if tuple(b - a for a, b in zip(prev, cur)) != tuple(b - a for a, b in zip(cur, nxt)):
            out.append(cur)
    out.append(path[-1])
    return out


def manhattan(a: Cell, b: Cell) -> list[Cell]:
    """Fallback when A* finds nothing: X, then Y, then Z legs (may cross walls)."""
    legs = [a, (b[0], a[1], a[2]), (b[0], b[1], a[2]), b]
    return [c for i, c in enumerate(legs) if i == 0 or c != legs[i - 1]]


def polyline(path: list[Cell], start: End, goal: End) -> list[Vec3]:
    """Corner points in metres, with off-grid nozzle points at the ends; never fewer than 2 points."""
    pts = [centre_of(c) for c in corners(path)]
    if start.point is not None:
        pts.insert(0, start.point)
    if goal.point is not None:
        pts.append(goal.point)
    out = [tuple(round(v, 3) for v in p) for p in pts]
    out = [p for i, p in enumerate(out) if i == 0 or p != out[i - 1]]
    return out if len(out) >= 2 else [out[0], out[0]]


class Nozzles:
    """Picks a free nozzle on the equipment face that looks at the other end of the pipe."""

    def __init__(self, grid: Grid):
        self.grid = grid
        self.taken: set[Cell] = set()

    def end(self, eq: PlacedEquipment, toward: Vec3) -> End:
        c, half = eq.position, tuple(s / 2 for s in eq.size)
        faces = sorted(
            ((axis, sign) for axis in range(3) for sign in (1, -1)),
            key=lambda f: -((toward[f[0]] - c[f[0]]) * f[1] / max(half[f[0]], 1e-6)),
        )
        cyl_axis = _CYLINDER_AXIS.get(eq.part)
        fallback = None
        for axis, sign in faces:
            others = [a for a in range(3) if a != axis]
            # On a curved shell the nozzle sits on the centre line (else it would float off the surface).
            curved = {a for a in others if cyl_axis is not None and axis != cyl_axis and a != cyl_axis}
            base = {a: round(c[a] / GRID_M) if a in curved else self._face_index(toward[a], c[a] - half[a], c[a] + half[a])
                    for a in others}
            normal = self._port_index(axis, sign, c[axis] + sign * half[axis])
            span = [range(1) if a in curved else range(-NOZZLE_SHIFT_CELLS, NOZZLE_SHIFT_CELLS + 1) for a in others]
            shifts = sorted(itertools.product(*span), key=lambda s: (abs(s[0]) + abs(s[1]), s))
            for s0, s1 in shifts:
                idx = {axis: normal, others[0]: base[others[0]] + s0, others[1]: base[others[1]] + s1}
                cell = (idx[0], idx[1], idx[2])
                face_pt = [idx[a] * GRID_M for a in range(3)]
                if any(not (c[a] - half[a] - 1e-9 <= face_pt[a] <= c[a] + half[a] + 1e-9) for a in others):
                    continue  # slid off the face
                if not self.grid.inside(cell) or cell in self.grid.blocked:
                    continue
                face_pt[axis] = c[axis] + sign * half[axis]
                end = End(cell, tuple(round(v, 3) for v in face_pt), out_dir=2 * axis + (0 if sign > 0 else 1))
                fallback = fallback or end
                if cell not in self.taken:
                    self.taken.add(cell)
                    return end
        if fallback is None:
            raise ValueError(f"no nozzle position on {eq.node.id}")
        return fallback  # every slot taken: share one

    @staticmethod
    def _face_index(v: float, lo: float, hi: float) -> int:
        """Grid index nearest `v` that lies on [lo, hi]; the centre one if the face is narrower than a cell."""
        i = round(min(max(v, lo), hi) / GRID_M)
        if i * GRID_M < lo - 1e-9:
            i += 1
        if i * GRID_M > hi + 1e-9:
            i -= 1
        return i if lo - 1e-9 <= i * GRID_M <= hi + 1e-9 else round((lo + hi) / 2 / GRID_M)

    @staticmethod
    def _port_index(axis: int, sign: int, surface: float) -> int:
        """First grid index outside the body + one cell clearance along the face normal."""
        edge = surface + sign * GRID_M
        return math.floor(edge / GRID_M + 1e-9) + 1 if sign > 0 else math.ceil(edge / GRID_M - 1e-9) - 1


def segment_hits_box(a: Vec3, b: Vec3, lo: Vec3, hi: Vec3, eps: float = 1e-6) -> bool:
    """True if segment a-b passes through the open box (lo, hi) shrunk by eps (touching the surface is fine)."""
    t0, t1 = 0.0, 1.0
    for i in range(3):
        d, l, h = b[i] - a[i], lo[i] + eps, hi[i] - eps
        if abs(d) < 1e-12:
            if not l < a[i] < h:
                return False
            continue
        u, v = (l - a[i]) / d, (h - a[i]) / d
        t0, t1 = max(t0, min(u, v)), min(t1, max(u, v))
        if t0 >= t1:
            return False
    return True
