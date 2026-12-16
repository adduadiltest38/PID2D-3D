"""File storage under DATA_DIR. Names are server-generated UUIDs; user input never builds a path."""
import hashlib
import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

UPLOADS = "uploads"
WORK = "work"  # per-job step outputs: work/<job_id>/...


class UnsafePathError(ValueError):
    pass


@dataclass(frozen=True)
class StoredFile:
    stored_name: str  # "<uuid>.<ext>", relative to DATA_DIR/uploads
    sha256: str
    size: int


def safe_join(base: Path, *parts: str) -> Path:
    """Join parts under base; raise if the result escapes base (traversal, absolute, drive).

    Stored paths are POSIX (see rel_path), so a backslash or a colon (Windows drive, NTFS stream)
    is refused on every OS: the same input is rejected on Windows, macOS and Linux alike.
    """
    if any("\\" in str(p) or ":" in str(p) for p in parts):
        raise UnsafePathError("path escapes storage root")
    base = base.resolve()
    target = base.joinpath(*parts).resolve()
    if not target.is_relative_to(base) or target == base:
        raise UnsafePathError("path escapes storage root")
    return target


def save_upload(data_dir: Path, content: bytes, ext: str) -> StoredFile:
    uploads = data_dir / UPLOADS
    uploads.mkdir(parents=True, exist_ok=True)
    stored_name = f"{uuid.uuid4().hex}.{ext}"
    # "xb": fail rather than overwrite if a name ever collides.
    with safe_join(uploads, stored_name).open("xb") as fh:
        fh.write(content)
    return StoredFile(stored_name, hashlib.sha256(content).hexdigest(), len(content))


def upload_path(data_dir: Path, stored_name: str) -> Path:
    return safe_join(data_dir / UPLOADS, stored_name)


def delete_file(data_dir: Path, rel_path: str) -> None:
    """Delete a file given its path relative to DATA_DIR. Missing file is not an error."""
    safe_join(data_dir, rel_path).unlink(missing_ok=True)


def job_work_dir(data_dir: Path, job_id: uuid.UUID) -> Path:
    return safe_join(data_dir / WORK, str(job_id))


def delete_job_work(data_dir: Path, job_id: uuid.UUID) -> None:
    """Remove a job's whole work dir. Missing dir is not an error."""
    work = job_work_dir(data_dir, job_id)
    if work.exists():
        shutil.rmtree(work)


def rel_path(data_dir: Path, path: Path) -> str:
    """Path relative to DATA_DIR, as stored in Artifact.path."""
    return path.resolve().relative_to(data_dir.resolve()).as_posix()


def write_atomic(path: Path, text: str) -> None:
    """Write UTF-8 text via a temp file + rename, so a crash never leaves half a file."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
