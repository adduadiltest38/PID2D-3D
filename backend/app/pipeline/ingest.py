"""Ingest step: document -> ingest.json + page images + tiles under work/<job>/."""
import logging
from pathlib import Path

import pymupdf
from PIL import Image
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models import Artifact, Job
from app.schemas.ingest import IngestResult, PageImage, PageIngest, Tile
from app.schemas.job import JobState
from app.services import pdf_extract, raster, storage

log = logging.getLogger(__name__)

INGESTABLE = {JobState.uploaded, JobState.ingested, JobState.failed}
FAILED_MSG = "Ingest failed."


class IngestStateError(Exception):
    """Job is past ingest (or otherwise not in a state that allows it)."""


def ingest(db: Session, settings: Settings, job: Job) -> list[Artifact]:
    """Run (or re-run) ingest for a job. On error: job -> failed, exception re-raised."""
    if job.state not in INGESTABLE:
        raise IngestStateError(job.state)

    try:
        # Clear any previous run first and commit, so a later rollback cannot revive rows
        # whose files are already gone.
        for old in list(job.artifacts):
            db.delete(old)
        db.commit()
        storage.delete_job_work(settings.data_dir, job.id)

        files = _run(settings, job)
        artifacts = [
            Artifact(job_id=job.id, kind=kind, path=storage.rel_path(settings.data_dir, path))
            for kind, path in files
        ]
        db.add_all(artifacts)
        job.state, job.error = JobState.ingested, None
        db.commit()
        return artifacts
    except Exception:
        db.rollback()
        log.warning("ingest failed", extra={"job_id": str(job.id)})
        try:
            storage.delete_job_work(settings.data_dir, job.id)
        except OSError:
            log.warning("work dir cleanup failed", extra={"job_id": str(job.id)})
        job.state, job.error = JobState.failed, FAILED_MSG
        db.commit()
        raise


def _run(settings: Settings, job: Job) -> list[tuple[str, Path]]:
    doc = job.document
    src = storage.upload_path(settings.data_dir, doc.stored_name)
    source_kind = Path(doc.stored_name).suffix.lstrip(".")  # server-generated: pdf | png | jpg
    work = storage.job_work_dir(settings.data_dir, job.id)
    work.mkdir(parents=True)
    files: list[tuple[str, Path]] = []
    pages: list[PageIngest] = []

    if source_kind == "pdf":
        with pymupdf.open(src) as pdf:
            if not 1 <= pdf.page_count <= settings.max_pdf_pages:
                raise ValueError("page count out of range")
            for number, page in enumerate(pdf, start=1):
                vp = pdf_extract.extract_page(page)
                image, dpi = raster.render_page(page, settings.render_dpi, settings.render_max_pixels)
                # dpi/72 is the exact render transform (pixmap size is that, rounded up).
                page_image, tiles = _save_page(settings, work, number, image, dpi, dpi / 72, files)
                pages.append(PageIngest(
                    number=number, width=vp.width, height=vp.height, unit="pt",
                    is_vector=pdf_extract.is_vector(vp, settings.vector_min_words, settings.vector_min_items),
                    word_count=vp.word_count, drawing_items=vp.drawing_items,
                    spans=vp.spans, segments=vp.segments, rects=vp.rects, curves=vp.curves,
                    image=page_image, tiles=tiles,
                ))
    else:
        image, width, height, scale = raster.load_image(src, settings.max_image_pixels, settings.render_max_pixels)
        page_image, tiles = _save_page(settings, work, 1, image, None, scale, files)
        pages.append(PageIngest(
            number=1, width=width, height=height, unit="px", is_vector=False,
            word_count=0, drawing_items=0, spans=[], segments=[], rects=[], curves=[],
            image=page_image, tiles=tiles,
        ))

    result_path = work / "ingest.json"
    result_path.write_text(IngestResult(source_kind=source_kind, pages=pages).model_dump_json(), encoding="utf-8")
    files.insert(0, ("ingest", result_path))
    return files


def _save_page(
    settings: Settings, work: Path, number: int, image: Image.Image, dpi: float | None,
    scale: float, files: list[tuple[str, Path]],
) -> tuple[PageImage, list[Tile]]:
    page_path = work / f"page_{number}.png"
    image.save(page_path, "PNG")
    files.append(("page", page_path))

    boxes = raster.tile_grid(image.width, image.height, settings.tile_size, settings.tile_overlap)
    files.extend(("tile", p) for p in raster.save_tiles(image, boxes, work / "tiles", number))
    return (
        PageImage(width=image.width, height=image.height, dpi=dpi, scale=round(scale, 6)),
        [Tile(index=i, box=b) for i, b in enumerate(boxes)],
    )
