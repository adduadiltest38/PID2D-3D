"""Blender builder: pipe geometry, scene checks, runner, build step + API, real headless build; model download."""
import json
import math
import struct
import subprocess
import sys
import threading
import time
from itertools import pairwise
from pathlib import Path

import pytest
from sqlalchemy import select

from app.api.v1.models3d import download_name
from app.core.config import Settings, get_settings
from app.db.models import Artifact
from app.pipeline import build as build_step
from app.pipeline.build import BUILD_FAILED_MSG
from app.pipeline.scene_builder import build_scene
from app.schemas.scene import SceneSpec
from app.services import blender_runner
from app.services.blender_runner import BlenderError, BlenderUnavailable, RunResult, run_blender
from blender import geom
from blender.scene_check import SceneError, check_scene
from tests.test_layout import graph, node
from tests.test_review import review_job  # noqa: F401 (fixture)
from tests.test_validate import app_client  # noqa: F401 (fixture)

API = "/api/v1/jobs"
DEFAULT_BLENDER = Path("C:/Program Files/Blender Foundation/Blender 5.2/blender.exe")


def _pipe(id, a, b, points, size=2.0, kind="process", service=None):
    return {"id": id, "edge_ids": [id], "from_id": a, "to_id": b, "kind": kind, "size_in": size,
            "diameter_m": round(size * 0.0254, 4), "points": points, "service": service}


def tiny_scene() -> dict:
    """Every part type and valve variant once; straight / bent pipes between them."""
    eq = [
        {"id": "V1", "tag": "V-101", "subtype": "separator_h", "part": "vessel_h", "position": [0, 0, 1.75],
         "size": [5, 1.5, 1.5], "diameter_m": 1.5, "length_m": 5, "elevation_m": 1.0},
        {"id": "V2", "tag": "V-102", "part": "vessel_v", "position": [8, 0, 3.0], "size": [1.2, 1.2, 4],
         "diameter_m": 1.2, "length_m": 4, "elevation_m": 1.0},
        {"id": "P1", "tag": "P-101", "subtype": "pump", "part": "pump", "position": [12, 0, 0.8],
         "size": [1.5, 0.6, 1.0], "elevation_m": 0.3},
        {"id": "K1", "tag": "K-101", "subtype": "compressor", "part": "compressor", "position": [16, 0, 1.3],
         "size": [3, 1.5, 2.0], "elevation_m": 0.3},
        {"id": "B1", "tag": "H-101", "subtype": "heater", "part": "box", "position": [20, 0, 1.3],
         "size": [2, 1, 2], "elevation_m": 0.3},
    ]
    variants = ["gate", "globe", "ball", "check", "control", "shutdown", "relief", None]
    valves = [{"id": f"v{i}", "tag": f"XV-{i}", "subtype": s, "position": [-4 + 1.0 * i, -2, 0.75],
               "axis": "x", "size_in": 2, "length_m": 0.25, "pipe_ids": []} for i, s in enumerate(variants)]
    valves.append({"id": "vz", "subtype": "gate", "position": [3, -2, 3.0], "axis": "z", "size_in": 4,
                   "length_m": 0.3, "pipe_ids": ["p_up"]})
    pipes = [
        _pipe("p_v", "V1", "v0", [[-2.5, 0, 1.75], [-3, 0, 1.75], [-3, -2, 1.75], [-4, -2, 1.75], [-4, -2, 0.75]]),
        _pipe("p_up", "V1", "vz", [[0, 0, 2.5], [0, 0, 3.0], [3, 0, 3.0], [3, -2, 3.0]], size=4),
        _pipe("p_k", "V2", "P1", [[8.6, 0, 3.0], [11.25, 0, 3.0], [11.25, 0, 1.3]], service="oil"),
        _pipe("p_i", "V1", "LT", [[1, -0.75, 1.75], [1, -1.5, 1.75]], size=0.5, kind="impulse"),
    ]
    valves[0]["pipe_ids"] = ["p_v"]
    instruments = [
        {"id": "PT", "tag": "PT-1", "subtype": "PT", "position": [1.5, 0, 3.0], "mount": "on_pipe",
         "pipe_ids": ["p_up"], "offset_m": 2.0, "edge_ids": []},
        {"id": "LT", "tag": "LT-1", "subtype": "LT", "position": [1, -1.5, 1.75], "mount": "node", "pipe_ids": ["p_i"]},
    ]
    markers = [
        {"id": "c1", "tag": "OBL", "kind": "connector", "position": [-6, -2, 0.75], "axis": "x", "pipe_ids": []},
        {"id": "c2", "tag": "OBL", "kind": "connector", "position": [24, 0, 1.0], "axis": "x", "pipe_ids": []},
        {"id": "o1", "kind": "other", "position": [24, 2, 1.0], "axis": "x", "pipe_ids": []},
    ]
    scene = {"equipment": eq, "valves": valves, "instruments": instruments, "markers": markers, "pipes": pipes,
             "meta": {"grid_m": 0.25}}
    return SceneSpec.model_validate(scene).model_dump(mode="json")  # the API's own gate passes too


def item_count(scene: dict) -> int:
    return sum(len(scene[k]) for k in ("equipment", "valves", "instruments", "markers", "pipes"))


def glb_json(path: Path) -> dict:
    data = path.read_bytes()
    magic, _, total = struct.unpack_from("<4sII", data, 0)
    assert magic == b"glTF" and total == len(data)
    chunk_len, chunk_type = struct.unpack_from("<I4s", data, 12)
    assert chunk_type == b"JSON"
    return json.loads(data[20:20 + chunk_len])


# --- pipe geometry (plain Python) ------------------------------------------------------

def test_fillet_rounds_square_corners_inside_the_corner():
    pts = [(0, 0, 0), (2, 0, 0), (2, 0, 3)]
    out = geom.fillet(pts, 0.5, steps=4)
    assert out[0] == (0, 0, 0) and out[-1] == (2, 0, 3)
    assert len(out) == 2 + 5  # ends + arc points
    centre = (1.5, 0, 0.5)
    arc = out[1:-1]
    assert all(abs(math.dist(p, centre) - 0.5) < 1e-9 for p in arc)
    assert arc[0] == pytest.approx((1.5, 0, 0)) and arc[-1] == pytest.approx((2, 0, 0.5))


def test_fillet_radius_shrinks_on_short_legs_and_keeps_straight_runs():
    out = geom.fillet([(0, 0, 0), (0.2, 0, 0), (0.2, 1, 0)], 1.0, steps=2)
    assert math.dist(out[1], (0.2, 0, 0)) == pytest.approx(0.098)  # 0.49 x shortest leg
    assert geom.fillet([(0, 0, 0), (1, 0, 0), (2, 0, 0)], 0.5) == [(0, 0, 0), (2, 0, 0)]
    assert geom.fillet([(0, 0, 0), (1, 0, 0), (0, 0, 0.0001)], 0.5)[1] == (1, 0, 0)  # U-turn stays sharp


def test_trim_extend_point_at():
    pts = [(0, 0, 0), (1, 0, 0), (1, 2, 0)]
    assert geom.trim(pts, 0.3, 0.5) == [(0.3, 0, 0), (1, 0, 0), (1, 1.5, 0)]
    assert geom.trim([(0, 0, 0), (1, 0, 0)], 5, 5) == [(0.495, 0, 0), (0.505, 0, 0)]  # never flips
    assert geom.extend(pts, 0.2, 0.1) == [(-0.2, 0, 0), (1, 0, 0), (1, 2.1, 0)]
    assert geom.point_at(pts, 1.5) == ((1, 0.5, 0), (0, 1, 0))
    assert geom.point_at(pts, 99) == ((1, 2, 0), (0, 1, 0))


def test_frames_are_orthonormal_and_follow_the_path():
    path = geom.fillet([(0, 0, 0), (2, 0, 0), (2, 0, 2), (2, 3, 2)], 0.4)
    rings = geom.frames(path)
    assert len(rings) == len(path)
    for p, t, n in rings:
        assert abs(geom.length(t) - 1) < 1e-9 and abs(geom.length(n) - 1) < 1e-9
        assert abs(geom.dot(t, n)) < 1e-9
    for (_, t0, n0), (_, t1, n1) in pairwise(rings):  # no sudden twist between rings
        assert geom.dot(n0, n1) > 0.5


# --- scene checks inside Blender (plain Python) ------------------------------------------

def test_scene_check_accepts_api_scene():
    check_scene(tiny_scene())


@pytest.mark.parametrize("change, message", [
    (lambda s: s["equipment"][0].update(part="exec"), "part"),
    (lambda s: s["equipment"][0].update(part=["vessel_h"]), "part"),  # unhashable: no TypeError
    (lambda s: s["pipes"][0].update(size_in="2"), "size_in"),
    (lambda s: s["equipment"][0].update(size=[1, 1, float("nan")]), "size"),
    (lambda s: s["equipment"][0].update(size=[1, 1, 1e6]), "size"),
    (lambda s: s["valves"][0].update(size_in=True), "size_in"),
    (lambda s: s["valves"][0].update(axis="w"), "axis"),
    (lambda s: s["valves"][1].update(id="V1"), "duplicate"),
    (lambda s: s["pipes"][0].update(to_id="nowhere"), "unknown item"),
    (lambda s: s["pipes"][0].update(points=[[0, 0, 0]]), "points"),
    (lambda s: s["pipes"][0].update(points=[[0, 0, 0]] * 5001), "points"),
    (lambda s: s["markers"][0].update(pipe_ids=["nope"]), "unknown pipe"),
    (lambda s: s["instruments"][0].update(pipe_ids=[]), "on_pipe"),
    (lambda s: s["instruments"][0].update(tag="x" * 201), "tag"),
    (lambda s: s.pop("meta"), "meta"),
    (lambda s: s.update(pipes="__import__('os')"), "pipes"),
])
def test_scene_check_rejects_bad_values(change, message):
    scene = tiny_scene()
    change(scene)
    with pytest.raises(SceneError, match=message):
        check_scene(scene)


def test_layout_clamps_sizes_so_blender_accepts_the_scene():
    g = graph(
        [node("V", "equipment", (100, 100, 500, 300), "separator_h"),
         node("v1", "valve", (600, 190, 620, 210), "gate", line_size_in=400, length_m=50),
         node("c", "connector", (900, 190, 950, 210), tag="OBL")],
        [("V", "v1", None), ("v1", "c", None)],
    )
    g.edges[1].size = '0.01"'
    scene = build_scene(g)
    assert scene.valves[0].size_in == 120 and scene.valves[0].length_m == 5
    assert sorted(p.size_in for p in scene.pipes) == [0.125, 120]
    check_scene(scene.model_dump(mode="json"))


# --- runner (subprocess mocked) -------------------------------------------------------------

def _settings(tmp_path: Path, **kw) -> Settings:
    exe = tmp_path / "blender.exe"
    exe.write_bytes(b"")
    return Settings(_env_file=None, data_dir=tmp_path / "data", blender_path=str(exe), **kw)


class FakePopen:
    """Stands in for subprocess.Popen in runner tests. `hang` = communicate times out until killed."""

    def __init__(self, cmd, *, output=b"", returncode=0, hang=False, on_start=None, **kw):
        self.cmd, self.kw, self.pid = cmd, kw, 4242
        self._out, self.returncode, self.hang = output, None, hang
        self._final_rc = returncode
        self.killed = threading.Event()
        self.timeouts = []
        if on_start:
            on_start(self)

    def communicate(self, timeout=None):
        self.timeouts.append(timeout)
        if self.hang and not self.killed.wait(timeout):
            raise subprocess.TimeoutExpired(self.cmd, timeout, output=b"half way")
        self.returncode = 1 if self.killed.is_set() else self._final_rc
        return (b"half way" if self.killed.is_set() else self._out), b""

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed.set()


def fake_popen(monkeypatch, **behaviour) -> list[FakePopen]:
    started: list[FakePopen] = []

    def make(cmd, **kw):
        started.append(FakePopen(cmd, **behaviour, **kw))
        return started[-1]

    monkeypatch.setattr(subprocess, "Popen", make)
    monkeypatch.setattr(blender_runner, "_kill_tree", lambda proc: proc.kill())
    return started


def test_runner_command_is_fixed_and_env_has_no_secrets(tmp_path, monkeypatch):
    settings = _settings(tmp_path, blender_timeout_s=42)
    out = tmp_path / "model.partial.glb"

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-secret")
    monkeypatch.setenv("SOME_TOKEN", "t")
    monkeypatch.setenv("PYTHONPATH", "x")
    started = fake_popen(monkeypatch, output=b'Blender\nBUILD_OK {"pipes": 2, "seconds": 0.1}\n',
                         on_start=lambda p: out.write_bytes(b"glTF"))
    result = run_blender(settings, tmp_path / "scene.json", out)

    proc = started[0]
    seen = {"cmd": proc.cmd, **proc.kw}
    assert seen["cmd"] == [settings.blender_path, "-b", "--factory-startup", "-noaudio", "--python-exit-code", "1",
                           "-P", str(blender_runner.BUILD_SCRIPT), "--", str(tmp_path / "scene.json"), str(out)]
    assert seen["shell"] is False and proc.timeouts == [42] and seen["stdin"] == subprocess.DEVNULL
    if sys.platform == "win32":
        assert seen["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
    assert not {"OPENROUTER_API_KEY", "SOME_TOKEN", "PYTHONPATH"} & set(seen["env"])
    assert seen["env"]["PYTHONNOUSERSITE"] == "1"
    assert result.counts == {"pipes": 2, "seconds": 0.1} and "BUILD_OK" in result.log


def test_runner_errors(tmp_path, monkeypatch):
    out = tmp_path / "m.glb"
    with pytest.raises(BlenderUnavailable):
        run_blender(Settings(_env_file=None, blender_path=""), tmp_path / "s.json", out)
    with pytest.raises(BlenderUnavailable):
        run_blender(Settings(_env_file=None, blender_path=str(tmp_path / "missing.exe")), tmp_path / "s.json", out)

    settings = _settings(tmp_path)

    started = fake_popen(monkeypatch, hang=True)
    with pytest.raises(BlenderError, match="timed out") as exc:
        run_blender(settings.model_copy(update={"blender_timeout_s": 0.05}), tmp_path / "s.json", out)
    assert exc.value.log == "half way"
    assert started[0].killed.is_set()  # whole tree killed, then output collected with a bounded wait
    assert started[0].timeouts == [0.05, blender_runner.KILL_WAIT_S]

    fake_popen(monkeypatch, output=b"SCENE_INVALID x", returncode=2)
    with pytest.raises(BlenderError, match="exit code 2") as exc:
        run_blender(settings, tmp_path / "s.json", out)
    assert "SCENE_INVALID" in exc.value.log

    fake_popen(monkeypatch, output=b"ok")
    with pytest.raises(BlenderError, match="no output file"):
        run_blender(settings, tmp_path / "s.json", out)
    assert not blender_runner._running  # registry emptied after every run


def test_kill_all_stops_running_build_without_failing_it(tmp_path, monkeypatch):
    """Server stop: the run raises BlenderStopped (not an Exception), so no step marks the job failed."""
    settings = _settings(tmp_path)
    started = fake_popen(monkeypatch, hang=True)
    raised = []

    def build():
        try:
            run_blender(settings, tmp_path / "s.json", tmp_path / "m.glb")
        except BaseException as exc:  # noqa: BLE001 (the test inspects the type)
            raised.append(exc)

    thread = threading.Thread(target=build)
    thread.start()
    deadline = time.monotonic() + 5
    while not blender_runner._running and time.monotonic() < deadline:
        time.sleep(0.01)
    assert blender_runner.kill_all() == 1
    thread.join(5)
    assert started[0].killed.is_set()
    assert len(raised) == 1 and isinstance(raised[0], blender_runner.BlenderStopped)
    assert not isinstance(raised[0], Exception)
    assert not blender_runner._running and not blender_runner._stopped


def test_no_new_run_after_kill_all_until_allowed(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    out = tmp_path / "m.glb"
    started = fake_popen(monkeypatch, output=b'BUILD_OK {"pipes": 0}', on_start=lambda p: out.write_bytes(b"glTF"))
    blender_runner.kill_all()
    with pytest.raises(blender_runner.BlenderStopped):
        run_blender(settings, tmp_path / "s.json", out)
    assert started == []  # refused before starting a process
    blender_runner.allow_runs()  # worker start
    assert run_blender(settings, tmp_path / "s.json", out).counts == {"pipes": 0}


def test_unexpected_error_still_kills_blender(tmp_path, monkeypatch):
    started = fake_popen(monkeypatch, hang=True)

    def interrupted(self, timeout=None):
        raise KeyboardInterrupt

    monkeypatch.setattr(FakePopen, "communicate", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run_blender(_settings(tmp_path), tmp_path / "s.json", tmp_path / "m.glb")
    assert started[0].killed.is_set() and not blender_runner._running


def test_kill_tree_kills_grandchildren():
    """Real processes: a child that started a grandchild holding the same stdout pipe. Killing only
    the child would leave communicate() blocked on the grandchild."""
    grandchild = "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)"
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if sys.platform == "win32" else {"start_new_session": True}
    proc = subprocess.Popen([sys.executable, "-c", grandchild], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, **group)
    time.sleep(1.0)  # let it start the grandchild
    started = time.monotonic()
    blender_runner._kill_tree(proc)
    proc.communicate(timeout=10)  # pipes close only when the grandchild is dead too
    assert proc.returncode is not None and time.monotonic() - started < 10


# --- build step + API (runner faked) -----------------------------------------------------------

@pytest.fixture
def laid_out_job(app_client, review_job):  # noqa: F811
    tc = app_client
    tc.post(f"{API}/{review_job}/approve")
    assert tc.post(f"{API}/{review_job}/layout").json()["state"] == "laid_out"
    tc.app.state.settings.blender_path = sys.executable  # any existing file; the run itself is faked
    return review_job


def fake_runner(monkeypatch, fail: str | None = None):
    def run(settings, scene_path, out):
        if fail:
            raise BlenderError(fail, "blender said no")
        scene = json.loads(Path(scene_path).read_text(encoding="utf-8"))
        out.write_bytes(b"glTF-fake")
        counts = {k: len(scene[k]) for k in ("equipment", "valves", "instruments", "markers", "pipes")}
        return RunResult(log="BUILD_OK", seconds=0.1, counts={**counts, "skipped": 0, "seconds": 0.1})

    monkeypatch.setattr(blender_runner, "run_blender", run)


def artifacts(tc, kind: str) -> list[Artifact]:
    with tc.app.state.session_factory() as db:
        return list(db.scalars(select(Artifact).where(Artifact.kind == kind)))


def test_build_api_from_laid_out_and_rerun(app_client, laid_out_job, monkeypatch):
    tc = app_client
    fake_runner(monkeypatch)
    res = tc.post(f"{API}/{laid_out_job}/build")
    assert res.status_code == 200 and res.json()["state"] == "built"
    data = tc.app.state.settings.data_dir
    (model,), (log,) = artifacts(tc, "model"), artifacts(tc, "build_log")
    assert model.path.endswith("model.glb") and (data / model.path).read_bytes() == b"glTF-fake"
    assert (data / log.path).read_text(encoding="utf-8") == "BUILD_OK"
    assert not list(data.rglob("model.partial.glb"))

    assert tc.post(f"{API}/{laid_out_job}/build").json()["state"] == "built"  # re-run
    assert len(artifacts(tc, "model")) == 1 and len(artifacts(tc, "build_log")) == 1

    assert tc.post(f"{API}/{laid_out_job}/layout").json()["state"] == "laid_out"  # re-layout drops the model
    assert artifacts(tc, "model") == [] and not list(data.rglob("model.glb"))


def test_model_download_by_job_id(app_client, laid_out_job, monkeypatch):
    tc = app_client
    assert tc.get(f"{API}/{laid_out_job}/model.glb").status_code == 404  # laid out, not built yet
    fake_runner(monkeypatch)
    tc.post(f"{API}/{laid_out_job}/build")
    res = tc.get(f"{API}/{laid_out_job}/model.glb")
    assert res.status_code == 200 and res.content == b"glTF-fake"
    assert res.headers["content-type"] == "model/gltf-binary"
    assert res.headers["content-disposition"] == 'attachment; filename="hp.glb"'  # document hp.pdf
    assert res.headers["cache-control"] == "no-cache"
    assert "default-src 'self'" in res.headers["content-security-policy"]

    tc.post(f"{API}/{laid_out_job}/layout")  # re-layout drops the model
    assert tc.get(f"{API}/{laid_out_job}/model.glb").status_code == 404
    assert tc.get(f"{API}/00000000-0000-0000-0000-000000000000/model.glb").status_code == 404
    assert tc.get(f"{API}/not-a-uuid/model.glb").status_code == 422


@pytest.mark.parametrize(("orig", "expected"), [
    ("01_HP_Separator_Kenexis.png", "01_HP_Separator_Kenexis.glb"),
    ('Plant "A"; rev 2.pdf', "Plant_A_rev_2.glb"),
    ("Überdruck Behälter.pdf", "berdruck_Beh_lter.glb"),
    ("....pdf", "model.glb"),
    ("ü.pdf", "model.glb"),
    ("x" * 300 + ".pdf", "x" * 100 + ".glb"),
])
def test_download_name_is_header_safe(orig, expected):
    assert download_name(orig) == expected


def test_build_refused_without_scene_or_blender(app_client, review_job, monkeypatch):  # noqa: F811
    tc = app_client
    fake_runner(monkeypatch)
    assert tc.post(f"{API}/{review_job}/build").status_code == 409  # still in review
    tc.post(f"{API}/{review_job}/approve")
    assert tc.post(f"{API}/{review_job}/build").status_code == 409  # approved, no scene yet
    tc.post(f"{API}/{review_job}/layout")
    res = tc.post(f"{API}/{review_job}/build")  # blender_path empty in tests
    assert res.status_code == 503 and res.json()["detail"] == "3D builder not available."
    assert tc.get(f"{API}/{review_job}").json()["state"] == "laid_out"  # job unchanged


def test_build_failure_fails_job_keeps_log_and_can_rerun(app_client, laid_out_job, monkeypatch):
    tc = app_client
    fake_runner(monkeypatch, fail="exit code 1 C:\\secret\\path")
    res = tc.post(f"{API}/{laid_out_job}/build")
    assert res.status_code == 500 and "secret" not in res.text
    job = tc.get(f"{API}/{laid_out_job}").json()
    assert (job["state"], job["error"]) == ("failed", BUILD_FAILED_MSG)
    assert artifacts(tc, "model") == [] and len(artifacts(tc, "build_log")) == 1

    fake_runner(monkeypatch)
    assert tc.post(f"{API}/{laid_out_job}/build").json()["state"] == "built"


def test_build_fails_when_blender_builds_fewer_objects(app_client, laid_out_job, monkeypatch):
    tc = app_client
    monkeypatch.setattr(blender_runner, "run_blender", lambda s, scene, out: (
        out.write_bytes(b"x"), RunResult(log="", seconds=0, counts={"pipes": 0, "seconds": 0}))[1])
    assert tc.post(f"{API}/{laid_out_job}/build").status_code == 500
    assert tc.get(f"{API}/{laid_out_job}").json()["state"] == "failed"
    assert not list(tc.app.state.settings.data_dir.rglob("*.glb"))


def test_layout_refused_from_build_failure(app_client, laid_out_job, monkeypatch):
    tc = app_client
    fake_runner(monkeypatch, fail="boom")
    tc.post(f"{API}/{laid_out_job}/build")
    assert tc.post(f"{API}/{laid_out_job}/layout").status_code == 409  # failed in build: build re-run only


# --- real Blender (skipped when it is not installed) ------------------------------------------

def _blender() -> str | None:
    path = get_settings().blender_path or str(DEFAULT_BLENDER)
    return path if Path(path).is_file() else None


needs_blender = pytest.mark.skipif(_blender() is None, reason="Blender not installed")


@needs_blender
def test_real_blender_builds_tiny_scene(tmp_path):
    scene = tiny_scene()
    scene_path, out = tmp_path / "scene.json", tmp_path / "model.partial.glb"
    scene_path.write_text(json.dumps(scene), encoding="utf-8")
    settings = Settings(_env_file=None, data_dir=tmp_path, blender_path=_blender())

    started = time.perf_counter()
    result = run_blender(settings, scene_path, out)
    assert time.perf_counter() - started < 30
    assert out.is_file() and out.stat().st_size > 0

    gltf = glb_json(out)
    nodes = [n for n in gltf["nodes"] if "mesh" in n]
    assert len(nodes) == len(gltf["nodes"]) == item_count(scene)
    assert result.counts["skipped"] == 0 and sum(v for k, v in result.counts.items() if k != "seconds") == item_count(scene)
    ids = {n["extras"]["id"] for n in nodes}
    assert ids == {x["id"] for k in ("equipment", "valves", "instruments", "markers", "pipes") for x in scene[k]}
    by_id = {n["extras"]["id"]: n for n in nodes}
    assert by_id["V1"]["name"] == "V-101 [V1]" and by_id["V1"]["extras"]["kind"] == "equipment"
    assert by_id["o1"]["name"] == "o1"  # no tag: the id
    # Z-up scene -> glTF Y-up: vessel centre (0, 0, 1.75) lands at y = 1.75
    assert by_id["V1"]["translation"] == pytest.approx([0, 1.75, 0], abs=1e-6)
    names = {m["name"] for m in gltf["materials"]}
    assert {"steel", "valve", "instrument", "pipe_process", "pipe_impulse", "pipe_oil", "marker"} <= names


@needs_blender
def test_real_blender_rejects_bad_scene(tmp_path):
    scene = tiny_scene()
    scene["equipment"][0]["part"] = "__import__('os').system('calc')"
    scene_path, out = tmp_path / "scene.json", tmp_path / "model.partial.glb"
    scene_path.write_text(json.dumps(scene), encoding="utf-8")
    settings = Settings(_env_file=None, data_dir=tmp_path, blender_path=_blender())
    with pytest.raises(BlenderError, match="exit code 2") as exc:
        run_blender(settings, scene_path, out)
    assert "SCENE_INVALID" in exc.value.log and not out.exists()
