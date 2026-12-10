"""Orchestrator state machine, job worker, run / rerun API. LLM HTTP and Blender are faked; no real calls."""
import logging
import sqlite3
import sys
import time
import uuid

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.agents import orchestrator
from app.core.config import Settings
from app.db.models import Artifact, Job
from app.db.session import init_db
from app.schemas.job import JobState, RunStatus, Step
from app.workers import job_queue
from app.workers.job_queue import JobQueue
from tests.conftest import upload
from tests.test_build import fake_runner
from tests.test_extract import hp_separator_pdf
from tests.test_validate import CLEAN_EXTRACT, Fake, app_client, use  # noqa: F401 (fixture)

API = "/api/v1/jobs"
ALL_STEPS = ["ingest", "extract", "validate", "layout", "build"]


def new_job(tc) -> str:
    pid = tc.post("/api/v1/projects", json={"name": "X"}).json()["id"]
    doc = upload(tc, pid, "hp.pdf", hp_separator_pdf()).json()  # vector: one extract call, no spec calls
    return tc.post(API, json={"document_id": doc["id"]}).json()["id"]


def drain(tc) -> int:
    """Run queued jobs in this thread (plain TestClient: no lifespan, so no worker threads)."""
    runs = 0
    while tc.app.state.job_queue.run_next():
        runs += 1
    return runs


def get(tc, job_id: str) -> dict:
    return tc.get(f"{API}/{job_id}").json()


def run(tc, job_id: str, from_step: str | None = None) -> dict:
    url = f"{API}/{job_id}/run" if from_step is None else f"{API}/{job_id}/rerun?from={from_step}"
    res = tc.post(url)
    assert res.status_code == 202, res.text
    assert res.json()["run_status"] == "queued"
    drain(tc)
    return get(tc, job_id)


def artifact_ids(tc, job_id: str, kind: str) -> list[int]:
    with tc.app.state.session_factory() as db:
        return list(db.scalars(select(Artifact.id).where(Artifact.job_id == uuid.UUID(job_id), Artifact.kind == kind)))


def model_created(tc, job_id: str):
    with tc.app.state.session_factory() as db:
        return db.scalar(select(Artifact.created_at).where(Artifact.job_id == uuid.UUID(job_id), Artifact.kind == "model"))


@pytest.fixture
def review_job(app_client):  # noqa: F811
    use(app_client, fake := Fake(CLEAN_EXTRACT))
    job_id = new_job(app_client)
    assert run(app_client, job_id)["state"] == "review"
    app_client.fake = fake
    return job_id


@pytest.fixture
def built_job(app_client, review_job, monkeypatch):  # noqa: F811
    app_client.post(f"{API}/{review_job}/approve")
    app_client.app.state.settings.blender_path = sys.executable  # any existing file; the run itself is faked
    fake_runner(monkeypatch)
    assert run(app_client, review_job)["state"] == "built"
    return review_job


# --- state machine ----------------------------------------------------------------

def test_state_tables_are_consistent():
    S = JobState
    for step in Step:
        assert orchestrator.NEXT[orchestrator.ENTRY[step]] == step  # a step starts where it is next
    assert [orchestrator.NEXT.get(s) for s in orchestrator.ORDER] == [
        Step.ingest, Step.extract, Step.validate, Step.validate, None, Step.layout, Step.build, None,
    ]
    assert orchestrator.SPAN[Step.ingest][0] == 0 and orchestrator.SPAN[Step.build][1] == 100
    spans = [orchestrator.SPAN[s] for s in Step]
    assert all(a[1] == b[0] for a, b in zip(spans, spans[1:]))
    assert S.failed not in orchestrator.ORDER


def test_run_steps_in_order_pauses_at_review_then_builds(app_client, monkeypatch):
    tc = app_client
    use(tc, fake := Fake(CLEAN_EXTRACT))
    seen: list[tuple[str, str, str]] = []
    progress: list[tuple[int, str]] = []

    def spy(name):
        real = getattr(orchestrator, name)

        def wrapped(db, settings, *args, **kwargs):
            job = args[-1]
            before = job.state
            if "on_progress" in kwargs:
                report = kwargs["on_progress"]

                def on_progress(*a):
                    report(*a)
                    progress.append((job.progress, job.message))

                kwargs["on_progress"] = on_progress
            result = real(db, settings, *args, **kwargs)
            seen.append((name, before, job.state))
            return result

        monkeypatch.setattr(orchestrator, name, wrapped)

    for name in ("ingest", "extract", "validate", "lay_out", "build_model"):
        spy(name)

    job_id = new_job(tc)
    job = get(tc, job_id)
    assert (job["run_status"], job["next_step"], job["rerun_steps"], job["progress"]) == ("idle", "ingest", ["ingest"], 0)
    assert tc.post(f"{API}/{job_id}/run").status_code == 202
    assert tc.post(f"{API}/{job_id}/run").json()["detail"] == "Job is already queued or running."
    assert tc.post(f"{API}/{job_id}/ingest").status_code == 409  # step endpoints wait for the worker
    assert drain(tc) == 1

    job = get(tc, job_id)
    assert seen == [("ingest", "uploaded", "ingested"), ("extract", "ingested", "extracted"),
                    ("validate", "extracted", "review")]
    assert progress == [(60, "Extracting symbols (call 1/1)")]
    assert (job["state"], job["run_status"], job["step"], job["progress"], job["message"]) == (
        "review", "idle", "validate", 75, "Waiting for review")
    assert job["next_step"] is None and job["rerun_steps"] == ["ingest", "extract", "validate"]
    assert tc.post(f"{API}/{job_id}/run").json()["detail"] == "Job is waiting for review."

    assert tc.post(f"{API}/{job_id}/approve").json()["next_step"] == "layout"
    tc.app.state.settings.blender_path = sys.executable
    fake_runner(monkeypatch)
    job = run(tc, job_id)
    assert seen[3:] == [("lay_out", "approved", "laid_out"), ("build_model", "laid_out", "built")]
    assert (job["state"], job["step"], job["progress"], job["message"], job["error"], job["error_id"]) == (
        "built", "build", 100, "Done", None, None)
    assert job["next_step"] is None and job["rerun_steps"] == ALL_STEPS
    assert tc.post(f"{API}/{job_id}/run").json()["detail"] == "Job is already built; use rerun."
    assert len(fake.bodies) == 1  # the one extract call


def test_project_delete_refused_while_job_queued(app_client):
    tc = app_client
    job_id = new_job(tc)
    project_id = tc.get("/api/v1/projects").json()[0]["id"]
    tc.post(f"{API}/{job_id}/run")
    assert tc.delete(f"/api/v1/projects/{project_id}").status_code == 409
    with tc.app.state.session_factory() as db:  # worker done
        db.get(Job, uuid.UUID(job_id)).run_status = RunStatus.idle
        db.commit()
    assert tc.delete(f"/api/v1/projects/{project_id}").status_code == 204


# --- failures + retry -------------------------------------------------------------

def test_failed_step_gets_error_id_and_run_retries_only_that_step(app_client, caplog):
    tc = app_client
    fake = Fake(CLEAN_EXTRACT)
    use(tc, fake)
    answers = fake.answer
    fake.answer = lambda body: httpx2.Response(500, json={"error": "down"})
    job_id = new_job(tc)
    with caplog.at_level(logging.ERROR, logger="app.agents.orchestrator"):
        job = run(tc, job_id)

    assert (job["state"], job["step"], job["error"], job["message"]) == (
        "failed", "extract", "Extraction failed: LLM service unavailable.", "Extracting symbols failed")
    assert len(job["error_id"]) == 32
    assert any(getattr(r, "error_id", None) == job["error_id"] for r in caplog.records)  # same id in the log
    assert job["next_step"] == "extract" and job["rerun_steps"] == ["ingest", "extract"]
    ingest_ids = artifact_ids(tc, job_id, "ingest")

    fake.answer = answers
    job = run(tc, job_id)
    assert (job["state"], job["error"], job["error_id"]) == ("review", None, None)
    assert artifact_ids(tc, job_id, "ingest") == ingest_ids  # ingest not repeated


def test_build_failure_then_retry_keeps_scene(app_client, review_job, monkeypatch):  # noqa: F811
    tc = app_client
    tc.post(f"{API}/{review_job}/approve")
    job = run(tc, review_job)  # blender_path empty in tests: refused before touching the job
    assert (job["state"], job["step"], job["error"], job["next_step"]) == (
        "failed", "build", "3D builder not available.", "build")
    assert job["error_id"]
    scene_ids = artifact_ids(tc, review_job, "scene")

    tc.app.state.settings.blender_path = sys.executable
    fake_runner(monkeypatch, fail="boom")
    job = run(tc, review_job)
    assert (job["state"], job["error"], job["next_step"]) == ("failed", "Build failed.", "build")
    assert job["rerun_steps"] == ["ingest", "extract", "validate", "layout", "build"]

    fake_runner(monkeypatch)
    job = run(tc, review_job)
    assert job["state"] == "built" and artifact_ids(tc, review_job, "scene") == scene_ids  # layout not repeated
    assert len(tc.fake.bodies) == 1


def test_unexpected_step_error_fails_cleanly(app_client, monkeypatch):
    tc = app_client
    use(tc, Fake(CLEAN_EXTRACT))
    monkeypatch.setattr(orchestrator, "extract", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug")))
    job_id = new_job(tc)
    job = run(tc, job_id)
    assert (job["state"], job["error"], job["run_status"], job["next_step"]) == (
        "failed", "Pipeline step failed.", "idle", "extract")


def test_worker_crash_never_leaves_job_running(app_client, monkeypatch):
    tc = app_client
    job_id = new_job(tc)

    def crash(*args):
        raise RuntimeError("bug")

    monkeypatch.setattr(orchestrator, "run_job", crash)
    tc.post(f"{API}/{job_id}/run")
    assert drain(tc) == 1
    job = get(tc, job_id)
    assert (job["state"], job["error"], job["run_status"]) == ("failed", job_queue.WORKER_ERROR_MSG, "idle")
    assert len(job["error_id"]) == 32


# --- rerun ------------------------------------------------------------------------

def test_rerun_from_extract_reuses_ingest_and_llm_cache(app_client, built_job):  # noqa: F811
    tc = app_client
    ingest_ids, model_ids = artifact_ids(tc, built_job, "ingest"), artifact_ids(tc, built_job, "model")
    assert model_ids
    job = run(tc, built_job, "extract")
    assert job["state"] == "review" and job["progress"] == 75
    assert artifact_ids(tc, built_job, "ingest") == ingest_ids
    assert artifact_ids(tc, built_job, "model") == artifact_ids(tc, built_job, "scene") == []  # stale outputs gone
    assert len(tc.fake.bodies) == 1  # extract served from the LLM cache
    assert tc.get(f"{API}/{built_job}/model.glb").status_code == 404


def test_rerun_from_validate_keeps_raw_graph_and_drops_review_edits(app_client, review_job):  # noqa: F811
    tc = app_client
    g = tc.get(f"{API}/{review_job}/graph").json()
    g["nodes"][0]["tag"] = "V-999"
    tc.put(f"{API}/{review_job}/graph", json=g)
    raw_ids = artifact_ids(tc, review_job, "graph_raw")

    job = run(tc, review_job, "validate")
    assert job["state"] == "review"
    assert artifact_ids(tc, review_job, "graph_raw") == raw_ids
    assert artifact_ids(tc, review_job, "graph_reviewed") == []
    assert tc.get(f"{API}/{review_job}/graph").json()["nodes"][0]["tag"] == "V-101"


def test_rerun_from_build_keeps_scene(app_client, built_job):  # noqa: F811
    tc = app_client
    scene_ids, model_at = artifact_ids(tc, built_job, "scene"), model_created(tc, built_job)
    queued = tc.post(f"{API}/{built_job}/rerun?from=build").json()
    assert (queued["run_status"], queued["progress"], queued["message"]) == ("queued", 85, "Queued")
    drain(tc)
    job = get(tc, built_job)
    assert job["state"] == "built"
    assert artifact_ids(tc, built_job, "scene") == scene_ids
    assert model_created(tc, built_job) > model_at  # rebuilt (SQLite reuses freed integer ids)


def test_rerun_refused_past_the_job(app_client, review_job):  # noqa: F811
    tc = app_client
    res = tc.post(f"{API}/{review_job}/rerun?from=layout")
    assert res.status_code == 409 and res.json()["detail"] == "Job cannot be re-run from layout in its current state."
    assert tc.post(f"{API}/{review_job}/rerun?from=nope").status_code == 422
    assert tc.post(f"{API}/{review_job}/rerun").status_code == 422
    assert get(tc, review_job)["run_status"] == "idle"


# --- restart ----------------------------------------------------------------------

def _mark_running(tc, job_id: str) -> None:
    """What a process killed mid-step leaves behind."""
    with tc.app.state.session_factory() as db:
        job = db.get(Job, uuid.UUID(job_id))
        job.run_status, job.step = RunStatus.running, Step.extract
        db.commit()


def test_recover_requeues_running_jobs(app_client):
    tc = app_client
    use(tc, Fake(CLEAN_EXTRACT))
    job_id = new_job(tc)
    _mark_running(tc, job_id)
    assert JobQueue(tc.app.state).recover() == 1
    job = get(tc, job_id)
    assert (job["run_status"], job["message"]) == ("queued", job_queue.RESUMED_MSG)
    assert drain(tc) == 1 and get(tc, job_id)["state"] == "review"


def test_worker_thread_resumes_job_after_restart(app_client):
    tc = app_client
    use(tc, Fake(CLEAN_EXTRACT))
    job_id = new_job(tc)
    _mark_running(tc, job_id)
    with TestClient(tc.app) as live:  # lifespan: recover + worker thread
        deadline = time.monotonic() + 60
        while (job := get(live, job_id))["run_status"] != "idle" and time.monotonic() < deadline:
            time.sleep(0.1)
        assert job["state"] == "review"

        second = new_job(live)
        assert live.post(f"{API}/{second}/run").status_code == 202  # notify wakes the thread
        while (job := get(live, second))["run_status"] != "idle" and time.monotonic() < deadline:
            time.sleep(0.1)
        assert job["state"] == "review"


# --- schema upgrade ---------------------------------------------------------------

def test_init_db_adds_new_job_columns_to_old_database(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    con = sqlite3.connect(data / "app.db")
    con.executescript("""
        CREATE TABLE jobs (id CHAR(32) PRIMARY KEY, document_id CHAR(32) NOT NULL, state VARCHAR(32) NOT NULL,
                           error TEXT, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL);
        INSERT INTO jobs VALUES ('a', 'd', 'built', NULL, '2026-01-01', '2026-01-01');
    """)
    con.close()
    engine, _ = init_db(Settings(_env_file=None, data_dir=data))
    init_db(Settings(_env_file=None, data_dir=data))  # idempotent
    engine.dispose()
    con = sqlite3.connect(data / "app.db")
    cols = {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
    assert {"error_id", "run_status", "run_from", "queued_at", "step", "progress", "message"} <= cols
    assert con.execute("SELECT run_status, progress, step FROM jobs").fetchone() == ("idle", 0, None)
    con.close()
