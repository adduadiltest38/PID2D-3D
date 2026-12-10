import uuid

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_app_settings
from app.db.models import Project
from app.db.session import get_db
from app.schemas.project import ProjectCreate, ProjectDetail, ProjectOut
from app.services import retention

router = APIRouter(prefix="/projects", tags=["projects"])


def get_project_or_404(db: Session, project_id: uuid.UUID) -> Project:
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found.")
    return project


@router.post("", response_model=ProjectOut, status_code=status.HTTP_201_CREATED)
def create_project(body: ProjectCreate, db: Session = Depends(get_db)) -> Project:
    project = Project(name=body.name)
    db.add(project)
    db.commit()
    return project


@router.get("", response_model=list[ProjectOut])
def list_projects(db: Session = Depends(get_db)) -> list[Project]:
    return list(db.scalars(select(Project).order_by(Project.created_at.desc())))


@router.get("/{project_id}", response_model=ProjectDetail)
def get_project(project_id: uuid.UUID, db: Session = Depends(get_db)) -> Project:
    return get_project_or_404(db, project_id)


@router.delete(
    "/{project_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"description": "Project not found"}, 409: {"description": "A job is queued or running"}},
)
def delete_project(
    project_id: uuid.UUID,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    project = get_project_or_404(db, project_id)
    if not retention.purge_project(db, settings, project):
        raise HTTPException(status.HTTP_409_CONFLICT, "A job of this project is queued or running.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
