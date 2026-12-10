"""Hero video tool: shared Blender runner (`run_script`), hero input checks, render_hero arg / file handling.

No real Blender here: the runner is faked; the real render is checked by hand (frame grabs).
"""
import json
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from PIL import Image

from app.core.config import Settings
from app.services import blender_runner, storage
from blender.hero_check import HeroError, check_hero, check_page
from tests.test_build import _settings, fake_popen
from tools import render_hero

JOB = uuid.UUID("b528e8f3-dd22-449a-8aa8-92c6c94d97f8")


# --- run_script -----------------------------------------------------------------------------------

def test_run_script_command_timeout_env_and_outputs(tmp_path, monkeypatch):
    settings = _settings(tmp_path, blender_timeout_s=42)
    a, b = tmp_path / "hero.webm", tmp_path / "hero.mp4"
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-secret")
    monkeypatch.setenv("PYTHONHOME", "x")

    def outputs(proc):
        a.write_bytes(b"webm")
        b.write_bytes(b"mp4")

    started = fake_popen(monkeypatch, output=b'HERO_OK {"frames": 240}\n', on_start=outputs)
    script = tmp_path / "hero_anim.py"
    result = blender_runner.run_script(settings, script, [tmp_path / "s.json", tmp_path / "out"], expect=[a, b],
                                       ok_prefix="HERO_OK ", cwd=tmp_path, timeout_s=900)
    proc = started[0]
    assert proc.cmd == [settings.blender_path, "-b", "--factory-startup", "-noaudio", "--python-exit-code", "1",
                        "-P", str(script), "--", str(tmp_path / "s.json"), str(tmp_path / "out")]
    assert proc.kw["shell"] is False and proc.kw["cwd"] == tmp_path and proc.timeouts == [900]
    if sys.platform == "win32":
        assert proc.kw["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
    assert not {"OPENROUTER_API_KEY", "PYTHONHOME"} & set(proc.kw["env"])
    assert result.counts == {"frames": 240}
    assert not blender_runner._running


def test_run_script_errors(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    a, b = tmp_path / "a.webm", tmp_path / "b.mp4"
    call = dict(expect=[a, b], ok_prefix="HERO_OK ", cwd=tmp_path)

    fake_popen(monkeypatch, output=b"HERO_OK {}", on_start=lambda p: a.write_bytes(b"x"))  # second file missing
    with pytest.raises(blender_runner.BlenderError, match="no output file"):
        blender_runner.run_script(settings, tmp_path / "x.py", [], **call)

    fake_popen(monkeypatch, output=b"BUILD_OK {}", on_start=lambda p: (a.write_bytes(b"x"), b.write_bytes(b"x")))
    with pytest.raises(blender_runner.BlenderError, match="no HERO_OK line"):
        blender_runner.run_script(settings, tmp_path / "x.py", [], **call)

    started = fake_popen(monkeypatch, hang=True)
    with pytest.raises(blender_runner.BlenderError, match="timed out after 0.05 s"):
        blender_runner.run_script(settings, tmp_path / "x.py", [], timeout_s=0.05, **call)
    assert started[0].killed.is_set() and started[0].timeouts[0] == 0.05


# --- hero.json / page checks ----------------------------------------------------------------------

FRAMES = {"loop": 240, "orbit": 240}  # hero_anim.py LAST_FRAMES


def _hero(**change) -> dict:
    return {"page_size": [3403, 2203], "anchors": {"n1": [0.1, 0.2, 0.3, 0.4], "ghost": [0, 0, 1, 1]},
            "stills": None} | change


def test_check_hero_accepts_and_drops_unknown_ids():
    out = check_hero(_hero(), {"n1", "n2"}, FRAMES)
    assert out["anchors"] == {"n1": (0.1, 0.2, 0.3, 0.4)} and out["stills"] is None
    assert (out["mode"], out["samples"], out["formats"]) == ("loop", None, ["webm", "mp4"])  # hero defaults
    orbit = check_hero(_hero(mode="orbit", samples=8, formats=["mp4"], stills=[240]), {"n1"}, FRAMES)
    assert (orbit["mode"], orbit["samples"], orbit["formats"], orbit["stills"]) == ("orbit", 8, ["mp4"], [240])
    assert check_hero(_hero(stills=[1, 240]), {"n1"}, FRAMES)["stills"] == [1, 240]


@pytest.mark.parametrize("change, message", [
    ({"page_size": [0, 10]}, "page_size"),
    ({"page_size": [True, 10]}, "page_size"),
    ({"page_size": "3403x2203"}, "page_size"),
    ({"anchors": []}, "anchors"),
    ({"anchors": {"n1": [0, 0, 1]}}, r"\[u0, v0, u1, v1\]"),
    ({"anchors": {"n1": [0, 0, 1.5, 1]}}, "0-1"),
    ({"anchors": {"n1": [0, 0, float("nan"), 1]}}, "0-1"),
    ({"anchors": {"n1": ["0", 0, 1, 1]}}, "0-1"),
    ({"anchors": {"n1": [0.5, 0, 0.4, 1]}}, "out of order"),
    ({"anchors": {"x" * 65: [0, 0, 1, 1]}}, "too long"),
    ({"stills": [0]}, "stills"),
    ({"stills": [241]}, "stills"),
    ({"stills": []}, "stills"),
    ({"stills": "1,2"}, "stills"),
    ({"mode": "clip"}, "mode"),
    ({"mode": ["loop"]}, "mode"),
    ({"mode": "orbit", "stills": [241]}, "stills"),
    ({"samples": 0}, "samples"),
    ({"samples": 65}, "samples"),
    ({"samples": True}, "samples"),
    ({"formats": []}, "formats"),
    ({"formats": ["avi"]}, "formats"),
    ({"formats": ["mp4", "mp4"]}, "formats"),
    ({"formats": [{}]}, "formats"),
    ({"formats": "mp4"}, "formats"),
])
def test_check_hero_rejects_bad_values(change, message):
    with pytest.raises(HeroError, match=message):
        check_hero(_hero(**change), {"n1"}, FRAMES)
    with pytest.raises(HeroError):
        check_hero(["not", "an", "object"], set(), FRAMES)


def test_check_page_needs_a_png(tmp_path):
    png = tmp_path / "p.png"
    Image.new("RGB", (4, 4)).save(png)
    check_page(png)
    fake = tmp_path / "f.png"
    fake.write_bytes(b"GIF89a....")
    with pytest.raises(HeroError, match="not a PNG"):
        check_page(fake)
    with pytest.raises(HeroError, match="missing"):
        check_page(tmp_path / "none.png")


# --- render_hero tool -----------------------------------------------------------------------------

def test_anchors_normalise_clamp_and_skip_other_pages():
    graph = {"nodes": [
        {"id": "a", "bbox": {"page": 1, "x0": 100, "y0": 50, "x1": 300, "y1": 150}},
        {"id": "b", "bbox": {"page": 1, "x0": 950, "y0": 600, "x1": 1100, "y1": 400}},  # past the edge, y swapped
        {"id": "c", "bbox": {"page": 2, "x0": 0, "y0": 0, "x1": 10, "y1": 10}},
        {"id": "d", "bbox": None},
    ]}
    out = render_hero.anchors(graph, (1000, 500))
    assert out == {"a": [0.1, 0.1, 0.3, 0.3], "b": [0.95, 0.8, 1.0, 1.0]}


def _job_files(data_dir: Path, graph_name: str = "graph.reviewed.json") -> Path:
    work = storage.job_work_dir(data_dir, JOB)
    work.mkdir(parents=True)
    (work / "scene.json").write_text("{}", encoding="utf-8")
    Image.new("RGB", (200, 100), "white").save(work / "page_1.png")
    (work / graph_name).write_text(json.dumps({"nodes": [
        {"id": "n1", "bbox": {"page": 1, "x0": 20, "y0": 10, "x1": 60, "y1": 30}}]}), encoding="utf-8")
    return work


def _fake_render(monkeypatch, tmp_path, *, fail=False):
    """Stands in for run_script: writes what hero_anim.py would, records the call."""
    calls = []
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", blender_path=str(tmp_path / "blender.exe"))
    monkeypatch.setattr(render_hero, "get_settings", lambda: settings)

    def run(settings, script, args, *, expect, ok_prefix, cwd, timeout_s):
        calls.append({"script": script, "args": args, "expect": expect, "ok_prefix": ok_prefix,
                      "timeout_s": timeout_s, "hero": json.loads(args[2].read_text(encoding="utf-8"))})
        if fail:
            raise blender_runner.BlenderError("exit code 1", "Traceback ...")
        out = args[3]
        hero = calls[-1]["hero"]
        if hero["stills"]:
            for f in hero["stills"]:
                Image.new("RGB", (32, 18), "navy").save(out / f"still_{f:04d}.png")
            return blender_runner.RunResult("HERO_OK", 1.0, {"stills": len(hero["stills"])})
        (out / "frames").mkdir()
        for i in range(1, 241):  # down-then-up ramp: every step the same size, seam (240 -> 1) = one step
            Image.new("RGB", (32, 18), (0, 0, abs(120 - i))).save(out / "frames" / f"f_{i:04d}.png")
        (out / "hero.webm").write_bytes(b"w" * 10)
        (out / "hero.mp4").write_bytes(b"m" * 20)
        return blender_runner.RunResult("HERO_OK", 1.0, {"last_frame": 240, "poster_frame": 166,
                                                          "storyboard": [1, 166, 240]})

    monkeypatch.setattr(blender_runner, "run_script", run)
    return calls


def test_render_full_moves_media_and_reports_loop(tmp_path, monkeypatch, capsys):
    calls = _fake_render(monkeypatch, tmp_path)
    work = _job_files(tmp_path / "data")
    out, grabs = tmp_path / "media", tmp_path / "grabs"
    assert render_hero.main(["--job", str(JOB), "--out", str(out), "--frames-dir", str(grabs)]) == 0

    call = calls[0]
    assert call["script"] == render_hero.HERO_SCRIPT and call["ok_prefix"] == "HERO_OK "
    assert call["args"][:2] == [work / "scene.json", work / "page_1.png"]
    assert call["timeout_s"] == render_hero.DEFAULT_TIMEOUT_S
    assert call["hero"] == {"page_size": [200, 100], "anchors": {"n1": [0.1, 0.1, 0.3, 0.3]}, "stills": None}
    assert {p.name for p in out.iterdir()} == {"hero.webm", "hero.mp4", "hero-poster.jpg"}
    with Image.open(out / "hero-poster.jpg") as poster:
        assert poster.format == "JPEG" and poster.getpixel((0, 0))[2] == pytest.approx(46, abs=3)
    assert sorted(p.name for p in grabs.iterdir()) == ["frame_0001.png", "frame_0166.png", "frame_0240.png"]
    report = json.loads(capsys.readouterr().out.split("...\n", 1)[1])
    assert report["bytes"]["hero.mp4"] == 20 and report["loop"]["seam"] == report["loop"]["max_step"]


def test_render_stills_copy_only_the_stills(tmp_path, monkeypatch):
    calls = _fake_render(monkeypatch, tmp_path)
    _job_files(tmp_path / "data", "graph.validated.json")
    out = tmp_path / "preview"
    assert render_hero.main(["--job", str(JOB), "--out", str(out), "--stills", "1,120", "--timeout", "60"]) == 0
    assert calls[0]["hero"]["stills"] == [1, 120] and calls[0]["timeout_s"] == 60
    assert sorted(p.name for p in out.iterdir()) == ["still_0001.png", "still_0120.png"]


def test_render_refuses_missing_job_files_and_reports_blender_failure(tmp_path, monkeypatch, capsys):
    calls = _fake_render(monkeypatch, tmp_path)
    assert render_hero.main(["--job", str(JOB), "--out", str(tmp_path / "m")]) == 2  # no work dir
    assert "needs a built job" in capsys.readouterr().err and calls == []

    work = _job_files(tmp_path / "data")
    (work / "scene.json").unlink()
    assert render_hero.main(["--job", str(JOB), "--out", str(tmp_path / "m")]) == 2

    (work / "scene.json").write_text("{}", encoding="utf-8")
    calls = _fake_render(monkeypatch, tmp_path, fail=True)
    assert render_hero.main(["--job", str(JOB), "--out", str(tmp_path / "m")]) == 1
    assert "render failed: exit code 1" in capsys.readouterr().err
    assert not any((tmp_path / "m").iterdir())  # nothing half-written into the media folder


@pytest.mark.parametrize("argv", [
    ["--job", "../../etc"],
    ["--job", str(JOB), "--stills", "0"],
    ["--job", str(JOB), "--stills", "1,x"],
    ["--job", str(JOB), "--timeout", "0"],
    [],
])
def test_render_bad_arguments(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        render_hero.main(argv)
    assert exc.value.code == 2
