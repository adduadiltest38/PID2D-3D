import uuid

import pytest

from app.db.models import Artifact, Job
from app.services import storage
from tests.conftest import SAMPLE_PNG, upload

MISSING = "00000000-0000-0000-0000-000000000000"


def test_project_crud(client):
    res = client.post("/api/v1/projects", json={"name": "  Separator Unit  "})
    assert res.status_code == 201
    project = res.json()
    assert project["name"] == "Separator Unit"

    assert [p["id"] for p in client.get("/api/v1/projects").json()] == [project["id"]]
    detail = client.get(f"/api/v1/projects/{project['id']}").json()
    assert detail["documents"] == []

    assert client.delete(f"/api/v1/projects/{project['id']}").status_code == 204
    assert client.get(f"/api/v1/projects/{project['id']}").status_code == 404


def test_project_validation(client):
    assert client.post("/api/v1/projects", json={"name": "   "}).status_code == 422
    assert client.post("/api/v1/projects", json={"name": "x" * 201}).status_code == 422
    assert client.get("/api/v1/projects/not-a-uuid").status_code == 422
    assert client.get(f"/api/v1/projects/{MISSING}").status_code == 404
    assert client.delete(f"/api/v1/projects/{MISSING}").status_code == 404


def test_jobs(client, project_id):
    doc = upload(client, project_id, SAMPLE_PNG.name, SAMPLE_PNG.read_bytes()).json()
    res = client.post("/api/v1/jobs", json={"document_id": doc["id"]})
    assert res.status_code == 201
    job = res.json()
    assert job["state"] == "uploaded" and job["error"] is None

    assert client.get(f"/api/v1/jobs/{job['id']}").json()["id"] == job["id"]
    assert [j["id"] for j in client.get(f"/api/v1/jobs?document_id={doc['id']}").json()] == [job["id"]]
    assert client.get(f"/api/v1/jobs?document_id={MISSING}").json() == []
    assert client.post("/api/v1/jobs", json={"document_id": MISSING}).status_code == 404
    assert client.get(f"/api/v1/jobs/{MISSING}").status_code == 404


def test_delete_cascade_removes_rows_and_files(client, project_id):
    data_dir = client.app.state.settings.data_dir
    doc = upload(client, project_id, SAMPLE_PNG.name, SAMPLE_PNG.read_bytes()).json()
    job_id = client.post("/api/v1/jobs", json={"document_id": doc["id"]}).json()["id"]

    # Simulate a pipeline artifact on disk (the pipeline steps create these for real).
    artifact_rel = f"work/{job_id}/graph.json"
    (data_dir / artifact_rel).parent.mkdir(parents=True)
    (data_dir / artifact_rel).write_text("{}")
    with client.app.state.session_factory() as db:
        job = db.get(Job, uuid.UUID(job_id))
        db.add(Artifact(job_id=job.id, kind="graph", path=artifact_rel))
        db.commit()

    uploads = list((data_dir / storage.UPLOADS).glob("*"))
    assert len(uploads) == 1

    assert client.delete(f"/api/v1/projects/{project_id}").status_code == 204
    assert not uploads[0].exists()
    assert not (data_dir / artifact_rel).exists()
    assert client.get(f"/api/v1/jobs/{job_id}").status_code == 404
    with client.app.state.session_factory() as db:
        assert db.query(Artifact).count() == 0


def test_safe_join_rejects_traversal(tmp_path):
    for bad in ("../x", "..\\x", "/abs/x", "C:\\x", "a/../../x", ""):
        with pytest.raises(storage.UnsafePathError):
            storage.safe_join(tmp_path, bad)
    assert storage.safe_join(tmp_path, "uploads", "a.pdf") == (tmp_path / "uploads" / "a.pdf").resolve()
