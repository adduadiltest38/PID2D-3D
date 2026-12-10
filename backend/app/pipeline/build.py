"""Blender build: scene.json -> model.glb via headless Blender; job `laid_out -> built`.

The scene is validated with `SceneSpec` here, then again by the Blender script's own plain checks.
Blender writes `model.partial.glb`; it is renamed only after a clean run, so a failed build never
leaves a half model. The run's output is kept as the `build_log` artifact (also on failure).
"""
import logging
import os

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models import Artifact, Job
from app.pipeline.scene_builder import ANIMATION, BUILD_LOG, BUILD_LOG_FILE, MODEL, MODEL_FILE, SCENE
from app.schemas.job import JobState
from app.schemas.scene import SceneSpec
from app.services import blender_runner, storage

log = logging.getLogger(__name__)

BUILD_FAILED_MSG = "Build failed."
PARTIAL_FILE = "model.partial.glb"


class BuildStateError(Exception):
    """Job is not laid out (or built / failed in build), or has no scene."""


def _buildable(job: Job) -> bool:
    return job.state in (JobState.laid_out, JobState.built) or (
        job.state == JobState.failed and job.error == BUILD_FAILED_MSG
    )


def _save_log(db: Session, settings: Settings, job: Job, text: str) -> None:
    path = storage.job_work_dir(settings.data_dir, job.id) / BUILD_LOG_FILE
    storage.write_atomic(path, text)
    db.add(Artifact(job_id=job.id, kind=BUILD_LOG, path=storage.rel_path(settings.data_dir, path)))


def build_model(db: Session, settings: Settings, job: Job) -> Artifact:
    """Build (or rebuild) model.glb from scene.json. Job ends in `built`; on error -> failed.

    Raises BuildStateError (wrong state / no scene) or BlenderUnavailable (no Blender configured)
    before touching the job.
    """
    scene_artifact = next((a for a in job.artifacts if a.kind == SCENE), None)
    if not _buildable(job) or scene_artifact is None:
        raise BuildStateError(job.state)
    blender_runner.blender_exe(settings)

    work = storage.job_work_dir(settings.data_dir, job.id)
    partial = work / PARTIAL_FILE
    run_log = ""
    try:
        for old in [a for a in job.artifacts if a.kind in (MODEL, BUILD_LOG, ANIMATION)]:
            storage.delete_file(settings.data_dir, old.path)
            db.delete(old)
        db.commit()

        scene_path = storage.safe_join(settings.data_dir, scene_artifact.path)
        scene = SceneSpec.model_validate_json(scene_path.read_text(encoding="utf-8"))
        partial.unlink(missing_ok=True)
        try:
            result = blender_runner.run_blender(settings, scene_path, partial)
        except blender_runner.BlenderError as exc:
            run_log = exc.log or str(exc)
            raise
        run_log = result.log
        expected = len(scene.equipment) + len(scene.valves) + len(scene.instruments) + len(scene.markers) \
            + len(scene.pipes)
        accounted = sum(v for k, v in result.counts.items() if k != "seconds")  # built + skipped
        if accounted != expected:
            raise blender_runner.BlenderError(f"built {accounted} items, scene has {expected}", run_log)
        built = accounted - result.counts.get("skipped", 0)

        path = work / MODEL_FILE
        os.replace(partial, path)
        artifact = Artifact(job_id=job.id, kind=MODEL, path=storage.rel_path(settings.data_dir, path))
        db.add(artifact)
        _save_log(db, settings, job, run_log)
        job.state, job.error = JobState.built, None
        db.commit()
        log.info("build done", extra={
            "job_id": str(job.id), "objects": built, "bytes": path.stat().st_size,
            "seconds": round(result.seconds, 2),
        })
        return artifact
    except Exception as exc:
        db.rollback()
        partial.unlink(missing_ok=True)
        log.warning("build failed", extra={"job_id": str(job.id), "error": type(exc).__name__, "reason": str(exc)})
        if run_log:
            _save_log(db, settings, job, run_log)
        job.state, job.error = JobState.failed, BUILD_FAILED_MSG
        db.commit()
        raise
