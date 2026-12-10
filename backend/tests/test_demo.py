"""Demo mode endpoint: newest built job of the demo project, 404 until seeded."""
import uuid
from datetime import UTC, datetime, timedelta

from app.api.v1.demo import DEMO_PROJECTS, NOT_SET_UP_MSG
from app.db.models import Document, Job, Project

URL = "/api/v1/demo/sample01"


def add_job(tc, project_name: str, state: str, age_s: int = 0) -> tuple[str, str]:
    """One project + document + job straight in the DB; returns (project_id, job_id)."""
    with tc.app.state.session_factory() as db:
        project = Project(name=project_name)
        doc = Document(project=project, orig_name="01.png", stored_name=f"{uuid.uuid4().hex}.png",
                       mime="image/png", sha256="0" * 64, size=1, pages=1)
        job = Job(document=doc, state=state, updated_at=datetime.now(UTC) - timedelta(seconds=age_s))
        db.add_all([project, doc, job])
        db.commit()
        return str(project.id), str(job.id)


def test_demo_not_set_up_is_404_with_hint(client):
    add_job(client, DEMO_PROJECTS["sample01"], "review")  # not built yet
    add_job(client, "Other project", "built")  # built, but not the demo project
    res = client.get(URL)
    assert res.status_code == 404 and res.json()["detail"] == NOT_SET_UP_MSG


def test_demo_returns_newest_built_job(client):
    name = DEMO_PROJECTS["sample01"]
    add_job(client, name, "built", age_s=60)
    project_id, job_id = add_job(client, name, "built")
    add_job(client, name, "failed")
    res = client.get(URL)
    assert res.status_code == 200
    assert res.json() == {"project_id": project_id, "job_id": job_id}


def test_demo_unknown_name_is_rejected(client):
    assert client.get("/api/v1/demo/sample02").status_code == 422
