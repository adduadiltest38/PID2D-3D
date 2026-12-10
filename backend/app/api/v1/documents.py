import uuid

from fastapi import APIRouter, Depends, HTTPException, UploadFile, status
from sqlalchemy.orm import Session

from app.api.v1.projects import get_project_or_404
from app.core import security
from app.core.config import Settings, get_app_settings
from app.core.ratelimit import RATE_LIMITED, rate_limit
from app.db.models import Document
from app.db.session import get_db
from app.schemas.project import DocumentOut
from app.services import storage

router = APIRouter(tags=["documents"])


@router.post(
    "/projects/{project_id}/documents",
    response_model=DocumentOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit("upload"))],
    responses={
        400: {"description": "Invalid name, type, content or page/pixel count"},
        404: {"description": "Project not found"},
        413: {"description": "File too large"},
        **RATE_LIMITED,
    },
)
def upload_document(
    project_id: uuid.UUID,
    file: UploadFile,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Document:
    get_project_or_404(db, project_id)
    name = security.check_filename(file.filename)

    # Read at most cap+1 bytes so an oversize file is detected without loading it all.
    content = file.file.read(settings.max_upload_bytes + 1)
    if len(content) > settings.max_upload_bytes:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "File too large.")
    if not content:
        raise security.bad_request("Empty file.")

    kind = security.detect_kind(name, content[:16])
    pages = security.count_pages(kind, content, settings)

    stored = storage.save_upload(settings.data_dir, content, kind.ext)
    doc = Document(
        project_id=project_id,
        orig_name=name,
        stored_name=stored.stored_name,
        mime=kind.mime,
        sha256=stored.sha256,
        size=stored.size,
        pages=pages,
    )
    try:
        db.add(doc)
        db.commit()
    except Exception:
        db.rollback()
        storage.delete_file(settings.data_dir, f"{storage.UPLOADS}/{stored.stored_name}")
        raise
    return doc
