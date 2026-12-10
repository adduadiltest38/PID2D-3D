"""Animation clip download: render request / status / file API, animation worker, stale + drop rules."""
import json
import threading
import uuid

import pytest
from sqlalchemy import update

from app.db.models import Job
from app.pipeline import animation
from app.schemas.job import AnimStatus, RunStatus
from app.services import blender_runner
from app.services.blender_runner import BlenderError, RunResult
from tests.test_build import API, artifacts, fake_runner, laid_out_job  # noqa: F401 (fixture)
from tests.test_review import review_job  # noqa: F401 (fixture)
from tests.test_validate import app_client  # noqa: F401 (fixture)

CLIP = b"\x00\x00\x00\x18ftypmp42fake"


@pytest.fixture
def built_job(app_client, laid_out_job, monkeypatch):  # noqa: F811
    fake_runner(monkeypatch)
    assert app_client.post(f"{API}/{laid_out_job}/build").json()["state"] == "built"
    return laid_out_job


def fake_render(monkeypatch, *, fail: str | None = None, during=None) -> list[dict]:
    """Stands in for run_script: writes what hero_anim.py writes in orbit mode, records the call."""
    calls = []

    def run(settings, script, args, *, expect, ok_prefix, cwd, timeout_s=None):
        scene, page, hero, out = args
        calls.append({"script": script, "hero": json.loads(hero.read_text(encoding="utf-8")),
                      "timeout_s": timeout_s, "ok_prefix": ok_prefix, "page": page.read_bytes()[:8]})
        if during:
            during()
        if fail:
            raise BlenderError(fail, "blender said no")
        (out / "frames").mkdir()
        (out / "frames" / "f_0240.png").write_bytes(b"png")
        expect[0].write_bytes(CLIP)
        return RunResult(log="HERO_OK {}", seconds=0.1, counts={"last_frame": 240, "labels": 49})

    monkeypatch.setattr(blender_runner, "run_script", run)
    return calls


def status(tc, job_id) -> dict:
    return tc.get(f"{API}/{job_id}/animation").json()


def set_job(tc, job_id, **values) -> None:
    with tc.app.state.session_factory() as db:
        db.execute(update(Job).where(Job.id == uuid.UUID(job_id)).values(**values))
        db.commit()


def test_render_queue_run_and_download(app_client, built_job, monkeypatch):
    tc = app_client
    calls = fake_render(monkeypatch)
    assert status(tc, built_job) == {"status": "none", "progress": 0, "error_id": None}
    assert tc.get(f"{API}/{built_job}/animation.mp4").status_code == 404

    res = tc.post(f"{API}/{built_job}/animation")
    assert res.status_code == 202 and res.json()["status"] == "queued"
    assert tc.post(f"{API}/{built_job}/animation").json()["status"] == "queued"  # no second queue entry

    assert tc.app.state.anim_queue.run_next() is True
    assert tc.app.state.anim_queue.run_next() is False  # rendered once
    (call,) = calls
    assert call["script"] == animation.ANIM_SCRIPT and call["ok_prefix"] == "HERO_OK "
    assert call["page"] == b"\x89PNG\r\n\x1a\n"
    hero = call["hero"]
    assert hero["mode"] == "orbit" and hero["formats"] == ["mp4"] and hero["stills"] is None
    assert hero["samples"] == tc.app.state.settings.animation_samples
    assert call["timeout_s"] == tc.app.state.settings.animation_timeout_s
    assert hero["anchors"] == {}  # orbit: no drawing story

    assert status(tc, built_job) == {"status": "ready", "progress": 100, "error_id": None}
    res = tc.get(f"{API}/{built_job}/animation.mp4")
    assert res.status_code == 200 and res.content == CLIP
    assert res.headers["content-type"] == "video/mp4"
    assert res.headers["content-disposition"] == 'attachment; filename="hp.mp4"'  # document hp.pdf
    assert res.headers["cache-control"] == "no-cache"

    res = tc.post(f"{API}/{built_job}/animation")  # ready: nothing queued
    assert res.status_code == 200 and res.json()["status"] == "ready"
    assert tc.app.state.anim_queue.run_next() is False


def test_refused_before_built_while_pipeline_busy_and_without_blender(app_client, laid_out_job, monkeypatch):  # noqa: F811
    tc = app_client
    fake_render(monkeypatch)
    res = tc.post(f"{API}/{laid_out_job}/animation")
    assert res.status_code == 409 and res.json()["detail"] == "Job has no built model yet."

    fake_runner(monkeypatch)
    tc.post(f"{API}/{laid_out_job}/build")
    set_job(tc, laid_out_job, run_status=RunStatus.queued)
    assert tc.post(f"{API}/{laid_out_job}/animation").status_code == 409
    set_job(tc, laid_out_job, run_status=RunStatus.idle)

    tc.app.state.settings.blender_path = ""
    assert tc.post(f"{API}/{laid_out_job}/animation").status_code == 503
    assert status(tc, laid_out_job)["status"] == "none"
    assert tc.post(f"{API}/00000000-0000-0000-0000-000000000000/animation").status_code == 404
    assert tc.get(f"{API}/00000000-0000-0000-0000-000000000000/animation").status_code == 404


def test_render_failure_then_retry(app_client, built_job, monkeypatch):
    tc = app_client
    fake_render(monkeypatch, fail="exit code 1")
    tc.post(f"{API}/{built_job}/animation")
    assert tc.app.state.anim_queue.run_next() is True
    out = status(tc, built_job)
    assert out["status"] == "failed" and len(out["error_id"]) == 32
    assert artifacts(tc, "animation") == []
    assert not list(tc.app.state.settings.data_dir.rglob("*.mp4"))

    fake_render(monkeypatch)
    assert tc.post(f"{API}/{built_job}/animation").json() == {"status": "queued", "progress": 0, "error_id": None}
    tc.app.state.anim_queue.run_next()
    assert status(tc, built_job)["status"] == "ready"


def test_rebuild_during_render_discards_the_clip(app_client, built_job, monkeypatch):
    tc = app_client
    fake_render(monkeypatch, during=lambda: tc.post(f"{API}/{built_job}/build"))  # new model row
    tc.post(f"{API}/{built_job}/animation")
    tc.app.state.anim_queue.run_next()
    assert status(tc, built_job) == {"status": "none", "progress": 100, "error_id": None}
    assert artifacts(tc, "animation") == []
    assert not list(tc.app.state.settings.data_dir.rglob("*.mp4"))


@pytest.mark.parametrize("step", ["layout", "build"])
def test_relayout_or_rebuild_drops_the_clip(app_client, built_job, monkeypatch, step):
    tc = app_client
    fake_render(monkeypatch)
    tc.post(f"{API}/{built_job}/animation")
    tc.app.state.anim_queue.run_next()
    assert status(tc, built_job)["status"] == "ready"

    assert tc.post(f"{API}/{built_job}/{step}").status_code == 200
    assert status(tc, built_job)["status"] == "none"
    assert tc.get(f"{API}/{built_job}/animation.mp4").status_code == 404
    assert not list(tc.app.state.settings.data_dir.rglob("*.mp4"))


def test_job_delete_waits_for_the_render(app_client, built_job, monkeypatch):
    tc = app_client
    fake_render(monkeypatch)
    tc.post(f"{API}/{built_job}/animation")
    assert tc.delete(f"{API}/{built_job}").status_code == 409  # queued
    tc.app.state.anim_queue.run_next()
    assert tc.delete(f"{API}/{built_job}").status_code == 204


def test_recover_requeues_a_render_left_running(app_client, built_job):
    tc = app_client
    set_job(tc, built_job, anim_status=AnimStatus.rendering, anim_progress=40)
    assert tc.app.state.anim_queue.recover() == 1
    assert status(tc, built_job) == {"status": "queued", "progress": 0, "error_id": None}


def test_stopped_render_stays_rendering(app_client, built_job, monkeypatch):
    tc = app_client

    def stopped(*args, **kw):
        raise blender_runner.BlenderStopped("server stopping")

    monkeypatch.setattr(blender_runner, "run_script", stopped)
    tc.post(f"{API}/{built_job}/animation")
    with pytest.raises(blender_runner.BlenderStopped):
        tc.app.state.anim_queue.run_next()
    assert status(tc, built_job)["status"] == "rendering"


def test_progress_counts_rendered_frames(tmp_path, monkeypatch):
    monkeypatch.setattr(animation, "PROGRESS_POLL_S", 0.01)
    frames = tmp_path / "frames"
    frames.mkdir()
    for i in range(1, 136):
        (frames / f"f_{i:04d}.png").write_bytes(b"")
    seen, stop = [], threading.Event()

    def report(percent):
        seen.append(percent)
        stop.set()

    animation._watch_frames(frames, report, stop)
    assert seen == [135 * animation.RENDER_SHARE // animation.CLIP_FRAMES]  # 53 %

    seen.clear()
    stop.clear()
    animation._watch_frames(tmp_path / "missing", report, stop)  # no frames dir yet: 0 %
    assert seen == [0]
