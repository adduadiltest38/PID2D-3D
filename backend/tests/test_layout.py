"""Layout, routing, scene builder + layout / scene API. Pure code: no LLM, no network."""
import time
from itertools import combinations, pairwise

import pytest
from sqlalchemy import select

from app.core.config import PROJECT_DIR
from app.db.models import Artifact, Job
from app.pipeline import scene_builder
from app.pipeline.layout import CLEARANCE_M, GRID_M, MIN_ELEVATION_M, Cell
from app.pipeline.routing import End, Grid, corners, segment_hits_box
from app.pipeline.scene_builder import LAYOUT_FAILED_MSG, build_scene, reduce_triangles
from app.schemas.graph import Edge, PIDGraph
from app.schemas.scene import SceneSpec
from tests.test_review import review_job  # noqa: F401 (fixture)
from tests.test_validate import app_client  # noqa: F401 (fixture)

API = "/api/v1/jobs"
GT = PROJECT_DIR / "pids" / "ground_truth"
SHEETS = ("01_HP_Separator.json", "06_Wellhead_Line_Heater.json")


def load(name: str) -> PIDGraph:
    return PIDGraph.model_validate_json((GT / name).read_text(encoding="utf-8"))


def node(id, kind, box=None, subtype=None, tag=None, **attrs) -> dict:
    bbox = None if box is None else dict(zip(("x0", "y0", "x1", "y1"), box), page=1)
    return {"id": id, "kind": kind, "tag": tag, "subtype": subtype, "bbox": bbox, "attrs": attrs}


def graph(nodes, edges) -> PIDGraph:
    return PIDGraph.model_validate({
        "nodes": nodes,
        "edges": [{"id": f"e{i}", "from": a, "to": b, "service": svc} for i, (a, b, svc) in enumerate(edges, 1)],
    })


def box(e) -> tuple[tuple, tuple]:
    return (tuple(c - s / 2 for c, s in zip(e.position, e.size)), tuple(c + s / 2 for c, s in zip(e.position, e.size)))


def covered(scene: SceneSpec) -> set[str]:
    return {i for p in scene.pipes for i in p.edge_ids} | {i for x in scene.instruments for i in x.edge_ids}


# --- sample sheets: the layout checks --------------------------------------------------

@pytest.fixture(scope="module", params=SHEETS)
def sheet(request):
    g = load(request.param)
    started = time.perf_counter()
    scene = build_scene(g)
    return g, scene, time.perf_counter() - started


def test_sheet_scene_meets_layout_rules(sheet):
    g, scene, seconds = sheet
    assert seconds < 5
    assert SceneSpec.model_validate_json(scene.model_dump_json()) == scene

    for a, b in combinations(scene.equipment, 2):  # no overlaps (one row: X ranges apart by >= clearance)
        (alo, ahi), (blo, bhi) = box(a), box(b)
        assert ahi[0] + CLEARANCE_M <= blo[0] + 1e-6 or bhi[0] + CLEARANCE_M <= alo[0] + 1e-6

    pipe_ids = {e.id for e in g.edges if e.service != "signal" and e.from_ != e.to}
    assert pipe_ids <= covered(scene)  # every pipe edge is routed or stands in a routed pipe / tap
    assert all(p.routed for p in scene.pipes)

    for p in scene.pipes:
        for a, b in pairwise(p.points):
            assert sum(abs(x - y) > 1e-6 for x, y in zip(a, b)) <= 1, f"{p.id} not orthogonal"
            for e in scene.equipment:
                assert not segment_hits_box(a, b, *box(e)), f"{p.id} goes through {e.id}"
            assert min(a[2], b[2]) >= 0
    for item in (*scene.valves, *scene.instruments, *scene.markers):
        assert item.position[2] >= MIN_ELEVATION_M - 1e-6


def test_same_graph_gives_the_same_scene():
    g = load(SHEETS[1])
    assert build_scene(g).model_dump_json() == build_scene(g).model_dump_json()


def test_datasheet_dims_and_saddles():
    g = load(SHEETS[0])
    v101 = next(n for n in g.nodes if n.tag == "V-101")
    v101.attrs.update(diameter_m=1.52, length_m=5.64, orientation="horizontal", dims_source="datasheet")
    eq = build_scene(g).equipment[0]
    assert (eq.part, eq.size, eq.diameter_m, eq.length_m) == ("vessel_h", (5.64, 1.52, 1.52), 1.52, 5.64)
    assert eq.elevation_m == 1.0 and eq.position[2] == pytest.approx(1.0 + 0.76)
    assert eq.dims_source == "datasheet"


def test_huge_human_edited_dims_are_clamped():
    g = graph([node("V", "equipment", (0, 0, 100, 50), "separator_h", diameter_m=1e6, length_m=1e9)], [])
    eq = build_scene(g).equipment[0]
    assert eq.size == (30.0, 30.0, 30.0) and (eq.diameter_m, eq.length_m) == (30.0, 30.0)


# --- layout rules ----------------------------------------------------------------------

def test_flow_order_beats_drawing_order_and_supports_by_type():
    g = graph(
        [node("V", "equipment", (100, 100, 300, 200), "separator_v"),
         node("P", "equipment", (800, 100, 900, 200), "pump"),
         node("T", "equipment", (1500, 100, 1700, 300), "tank"),
         node("v1", "valve", (500, 140, 520, 160), "gate")],
        [("P", "v1", None), ("v1", "V", None), ("V", "T", None)],
    )
    scene = build_scene(g)
    assert [e.id for e in scene.equipment] == ["P", "V", "T"]  # P feeds V although drawn right of it
    xs = [e.position[0] for e in scene.equipment]
    assert xs == sorted(xs)
    assert {e.id: (e.part, e.elevation_m) for e in scene.equipment} == {
        "P": ("pump", 0.3), "V": ("vessel_v", 1.5), "T": ("vessel_v", 0.3),
    }


def test_triangles_lose_their_longest_edge_unless_protected():
    pos = {"a": (0, 0, 0), "b": (1, 0, 0), "c": (0, 3, 0)}
    edges = [Edge.model_validate({"id": i, "from": x, "to": y}) for i, x, y in
             (("ab", "a", "b"), ("bc", "b", "c"), ("ca", "c", "a"), ("ab2", "b", "a"))]
    length = lambda e: sum((pos[e.from_][k] - pos[e.to][k]) ** 2 for k in range(3)) ** 0.5  # noqa: E731
    index = {"a": 0, "b": 1, "c": 2}

    kept, cover = reduce_triangles(edges, length, set(), index)
    assert [e.id for e in kept] == ["ab", "ca"] and cover == {"ab2": "ab", "bc": "ab"}  # bc longest; via a

    kept, cover = reduce_triangles(edges, length, {"bc"}, index)
    assert [e.id for e in kept] == ["ab", "bc"] and cover == {"ab2": "ab", "ca": "bc"}  # via b


def test_instruments_tapped_mounted_or_skipped():
    g = graph(
        [node("V", "equipment", (100, 100, 500, 300), "separator_h"),
         node("v1", "valve", (600, 190, 620, 210), "gate", line_size_in=4, length_m=0.229),
         node("c", "connector", (900, 190, 950, 210), tag="OBL"),
         node("PT", "instrument", (750, 150, 770, 170), "PT", tag="PT-1"),
         node("LT", "instrument", (300, 350, 320, 370), "LT", tag="LT-1"),
         node("PIC", "instrument", (600, 50, 620, 70), "PIC", tag="PIC-1"),
         node("x", "valve", (50, 50, 60, 60), "gate")],
        [("V", "v1", None), ("v1", "c", None), ("PT", "v1", None), ("PT", "c", None), ("LT", "V", None),
         ("PIC", "v1", "signal")],
    )
    scene = build_scene(g)
    inst = {i.id: i for i in scene.instruments}
    pipes = {p.id: p for p in scene.pipes}

    pt = inst["PT"]
    assert pt.mount == "on_pipe" and pt.pipe_ids == ["e2"] and pt.edge_ids == ["e3", "e4"]
    host = pipes["e2"]
    length = sum(((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2 + (b[2] - a[2]) ** 2) ** 0.5 for a, b in pairwise(host.points))
    assert 0 < pt.offset_m < length
    assert min(_dist_point_segment(pt.position, a, b) for a, b in pairwise(host.points)) < 1e-3

    lt = inst["LT"]
    assert lt.mount == "node" and lt.pipe_ids == ["e5"] and pipes["e5"].kind == "impulse"
    assert pipes["e5"].size_in == 0.5 and pipes["e1"].size_in == 4  # valve size when none is written
    assert {(s.id, s.reason) for s in scene.meta.skipped} == {("PIC", "signal lines only"), ("x", "no connections")}
    assert "e6" not in covered(scene) and set(pipes) == {"e1", "e2", "e5"}
    assert scene.markers[0].position[0] > max(e.position[0] + e.size[0] / 2 for e in scene.equipment)  # plot edge


def _dist_point_segment(p, a, b) -> float:
    ab = [b[i] - a[i] for i in range(3)]
    den = sum(v * v for v in ab) or 1
    t = min(max(sum((p[i] - a[i]) * ab[i] for i in range(3)) / den, 0), 1)
    return sum((p[i] - a[i] - t * ab[i]) ** 2 for i in range(3)) ** 0.5


def test_valve_pipes_arrive_along_the_valve_axis():
    g = graph(
        [node("V", "equipment", (100, 100, 500, 300), "separator_h"),
         node("v1", "valve", (600, 400, 620, 420), "gate"),
         node("v2", "valve", (800, 400, 820, 420), "gate"),
         node("c", "connector", (1000, 600, 1050, 620), tag="OBL")],
        [("V", "v1", None), ("v1", "v2", None), ("v2", "c", None)],
    )
    scene = build_scene(g)
    axis_index = {"x": 0, "y": 1, "z": 2}
    for v in scene.valves:
        for pid in v.pipe_ids:
            pts = next(p.points for p in scene.pipes if p.id == pid)
            a, b = (pts[0], pts[1]) if pts[0] == v.position else (pts[-2], pts[-1])
            moved = [k for k in range(3) if abs(a[k] - b[k]) > 1e-6]
            assert moved == [axis_index[v.axis]], (v.id, pid, pts)


# --- routing -------------------------------------------------------------------------

def test_astar_goes_around_a_wall_with_few_bends():
    wall: set[Cell] = {(5, 0, k) for k in range(0, 6)} | {(5, j, k) for j in (-1, 1) for k in range(0, 6)}
    grid = Grid(wall, [(0, 0, 2), (10, 0, 2)])
    path = grid.astar(End((0, 0, 2)), End((10, 0, 2)))
    assert path[0] == (0, 0, 2) and path[-1] == (10, 0, 2) and not set(path) & wall
    assert all(sum(abs(x - y) for x, y in zip(a, b)) == 1 for a, b in pairwise(path))
    assert len(corners(path)) - 2 == 2  # sidestep, across, back: the fewest bends

    boxed = Grid(wall | {(0, 0, 3), (0, 0, 1), (1, 0, 2), (-1, 0, 2), (0, 1, 2), (0, -1, 2)}, [(0, 0, 2)])
    assert boxed.astar(End((0, 0, 2)), End((10, 0, 2))) is None


def test_segment_box_test():
    lo, hi = (0, 0, 0), (2, 2, 2)
    assert segment_hits_box((-1, 1, 1), (3, 1, 1), lo, hi)
    assert not segment_hits_box((-1, 1, 2), (3, 1, 2), lo, hi)  # along the surface
    assert not segment_hits_box((2, 1, 1), (3, 1, 1), lo, hi)  # nozzle: starts on the surface, goes out
    assert GRID_M == 0.25


# --- job step + API ----------------------------------------------------------------------

def test_layout_api_from_approved_and_rerun(app_client, review_job):
    tc = app_client
    assert tc.post(f"{API}/{review_job}/layout").status_code == 409  # still in review
    assert tc.get(f"{API}/{review_job}/scene").status_code == 404
    assert tc.post(f"{API}/{review_job}/approve").json()["state"] == "approved"

    res = tc.post(f"{API}/{review_job}/layout")
    assert res.status_code == 200 and res.json()["state"] == "laid_out"
    scene = SceneSpec.model_validate(tc.get(f"{API}/{review_job}/scene").json())
    assert [e.tag for e in scene.equipment] == ["V-101"] and len(scene.pipes) == 2

    assert tc.post(f"{API}/{review_job}/layout").json()["state"] == "laid_out"  # re-run
    with tc.app.state.session_factory() as db:
        assert len(db.scalars(select(Artifact).where(Artifact.kind == "scene")).all()) == 1
    assert tc.get(f"{API}/{review_job}/scene").json() == scene.model_dump(mode="json")


def test_layout_failure_fails_job_and_can_rerun(app_client, review_job, monkeypatch):
    tc = app_client
    tc.post(f"{API}/{review_job}/approve")

    def boom(graph):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(scene_builder, "build_scene", boom)
    res = tc.post(f"{API}/{review_job}/layout")
    assert res.status_code == 500 and "secret" not in res.text
    job = tc.get(f"{API}/{review_job}").json()
    assert (job["state"], job["error"]) == ("failed", LAYOUT_FAILED_MSG)

    monkeypatch.undo()
    assert tc.post(f"{API}/{review_job}/layout").json()["state"] == "laid_out"


def test_layout_refused_after_another_steps_failure(app_client, review_job):
    tc = app_client
    tc.post(f"{API}/{review_job}/approve")
    with tc.app.state.session_factory() as db:
        job = db.scalars(select(Job)).one()
        job.state, job.error = "failed", "Validation failed."
        db.commit()
    assert tc.post(f"{API}/{review_job}/layout").status_code == 409
