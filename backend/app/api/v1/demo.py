"""Demo mode: a pre-built job the home page can replay without an upload (no LLM calls, $0).

The job comes from `tools/seed_demo.py`, which runs the sample sheet into a project with a fixed name.
"""
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Document, Job, Project
from app.db.session import get_db
from app.schemas.job import JobState

router = APIRouter(prefix="/demo", tags=["demo"])

# Demo name -> project name written by tools/seed_demo.py.
DEMO_PROJECTS = {"sample01": "Demo sample 01"}
NOT_SET_UP_MSG = "Demo not set up. Run: python -m tools.seed_demo"


class DemoOut(BaseModel):
    project_id: uuid.UUID
    job_id: uuid.UUID


@router.get(
    "/{name}",
    response_model=DemoOut,
    responses={404: {"description": "Demo not set up (no built job in the demo project)"}},
)
def get_demo(name: Literal["sample01"], db: Session = Depends(get_db)) -> DemoOut:
    row = db.execute(
        select(Project.id, Job.id)
        .join(Document, Document.project_id == Project.id)
        .join(Job, Job.document_id == Document.id)
        .where(Project.name == DEMO_PROJECTS[name], Job.state == JobState.built)
        .order_by(Job.updated_at.desc())
        .limit(1)
    ).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_SET_UP_MSG)
    return DemoOut(project_id=row[0], job_id=row[1])
