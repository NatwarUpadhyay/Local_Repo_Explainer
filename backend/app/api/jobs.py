# backend/app/api/jobs.py
"""
API endpoints for managing analysis jobs.
"""
import importlib
import os
import shutil
import tarfile
import tempfile
import zipfile
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from sqlalchemy.orm import Session
from .. import models
from ..database import get_db

router = APIRouter()

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_EXTRACTED_BYTES = 200 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 5000


def _is_within(base_dir: str, target_path: str) -> bool:
    """True only when target_path stays inside base_dir."""
    base = os.path.abspath(base_dir)
    target = os.path.abspath(target_path)
    try:
        return os.path.commonpath([base, target]) == base
    except ValueError:
        return False


def _safe_extract_zip(archive_path: str, extract_dir: str) -> None:
    total_bytes = 0
    members = 0
    with zipfile.ZipFile(archive_path, "r") as zip_ref:
        for info in zip_ref.infolist():
            if info.is_dir():
                continue
            members += 1
            total_bytes += info.file_size
            if members > MAX_ARCHIVE_MEMBERS or total_bytes > MAX_EXTRACTED_BYTES:
                raise ValueError("Archive is too large to extract safely")
            target = os.path.join(extract_dir, info.filename)
            if not _is_within(extract_dir, target):
                raise ValueError(f"Unsafe archive path: {info.filename}")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zip_ref.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)


def _safe_extract_tar(archive_path: str, extract_dir: str) -> None:
    total_bytes = 0
    members = 0
    with tarfile.open(archive_path, "r:gz") as tar_ref:
        for member in tar_ref.getmembers():
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError(f"Unsafe archive member: {member.name}")
            members += 1
            total_bytes += member.size
            if members > MAX_ARCHIVE_MEMBERS or total_bytes > MAX_EXTRACTED_BYTES:
                raise ValueError("Archive is too large to extract safely")
            target = os.path.join(extract_dir, member.name)
            if not _is_within(extract_dir, target):
                raise ValueError(f"Unsafe archive path: {member.name}")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            src = tar_ref.extractfile(member)
            if src is None:
                raise ValueError(f"Unsafe archive member: {member.name}")
            with src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)


@router.post("/", response_model=models.JobRead, status_code=201)
def create_job(
    *,
    db: Session = Depends(get_db),
    job_in: models.JobCreate,
):
    """
    Create a new analysis job for a repository.
    """
    db_job = models.Job(
        repo_url=job_in.repo_url,
        source_type=job_in.source_type,
        model_id=job_in.model_id or "llama-3.2-1b",
        model_path=job_in.model_path,
    )
    db.add(db_job)
    db.commit()
    db.refresh(db_job)

    # Enqueue the background task (lazy import to avoid import-time errors).
    # If Celery/broker is not available (e.g. Redis not installed), fall back
    # to running the task synchronously so analysis still works.
    worker_module = importlib.import_module("backend.app.worker")
    try:
        # Try to enqueue asynchronously
        worker_module.analyze_repository_task.delay(
            str(db_job.id),
            db_job.model_id,
            db_job.model_path,
        )
    except Exception:
        # Fallback: run the task synchronously in-process. Use .run() when
        # available, otherwise call the wrapped function directly.
        try:
            task = worker_module.analyze_repository_task
            # Celery Task exposes .run to call the underlying function synchronously
            if hasattr(task, "run"):
                task.run(str(db_job.id), db_job.model_id, db_job.model_path)
            elif hasattr(task, "__wrapped__"):
                task.__wrapped__(str(db_job.id), db_job.model_id, db_job.model_path)
            else:
                # As a last resort, call the attribute directly
                task(str(db_job.id), db_job.model_id, db_job.model_path)
        except Exception as e:
            # If fallback also errors, raise an HTTP error so the client sees failure
            raise HTTPException(
                status_code=500, detail=f"Failed to start analysis task: {e}"
            )

    return db_job


@router.get("/{job_id}", response_model=models.JobRead)
def get_job(*, db: Session = Depends(get_db), job_id: UUID):
    """
    Retrieve the status of a specific job.
    """
    job = db.get(models.Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@router.get("/{job_id}/graph")
def get_job_graph(*, db: Session = Depends(get_db), job_id: UUID):
    """
    Retrieve the resulting graph from a completed job.
    """
    job = db.get(models.Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status != models.JobStatus.COMPLETED:
        raise HTTPException(
            status_code=400,
            detail=f"Job is not complete. Current status: {job.status}",
        )

    # TODO: Return the actual graph data from job.result
    return {"message": "Graph data placeholder", "nodes": [], "edges": []}


@router.post("/upload", response_model=models.JobRead, status_code=201)
async def upload_and_analyze(
    *,
    db: Session = Depends(get_db),
    file: UploadFile = File(...),
    model_id: str = Form("llama-3.2-1b"),
    model_path: str = Form(None),
):
    """
    Upload a repository archive (.zip or .tar.gz) and create an analysis job.
    """
    filename = os.path.basename(file.filename or "")
    lowered = filename.lower()
    if not (lowered.endswith(".zip") or lowered.endswith(".tar.gz") or lowered.endswith(".tgz")):
        raise HTTPException(
            status_code=400, detail="Only .zip and .tar.gz files are supported"
        )

    temp_dir = tempfile.mkdtemp(prefix="upload_")
    try:
        content = await file.read()
        if len(content) > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Archive is too large. Max {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
            )

        temp_file = os.path.join(temp_dir, filename)
        with open(temp_file, "wb") as f:
            f.write(content)

        extract_dir = os.path.join(temp_dir, "extracted")
        os.makedirs(extract_dir, exist_ok=True)
        if lowered.endswith(".zip"):
            _safe_extract_zip(temp_file, extract_dir)
        else:
            _safe_extract_tar(temp_file, extract_dir)

        db_job = models.Job(
            repo_url=f"local:{filename}",
            source_type="upload",
            model_id=model_id or "llama-3.2-1b",
            model_path=model_path,
        )
        db.add(db_job)
        db.commit()
        db.refresh(db_job)

        worker_module = importlib.import_module("backend.app.worker")
        try:
            worker_module.analyze_repository_task.delay(
                str(db_job.id),
                db_job.model_id,
                db_job.model_path,
                local_path=extract_dir,
            )
        except Exception:
            try:
                task = worker_module.analyze_repository_task
                if hasattr(task, "run"):
                    task.run(
                        str(db_job.id),
                        db_job.model_id,
                        db_job.model_path,
                        local_path=extract_dir,
                    )
                elif hasattr(task, "__wrapped__"):
                    task.__wrapped__(
                        str(db_job.id),
                        db_job.model_id,
                        db_job.model_path,
                        local_path=extract_dir,
                    )
                else:
                    task(
                        str(db_job.id),
                        db_job.model_id,
                        db_job.model_path,
                        local_path=extract_dir,
                    )
            except Exception as e:
                raise HTTPException(
                    status_code=500, detail=f"Failed to start analysis: {e}"
                )

        return db_job
    except HTTPException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    except (ValueError, zipfile.BadZipFile, tarfile.TarError) as e:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=f"Invalid archive: {e}")
    except Exception as e:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(
            status_code=500, detail=f"Failed to process upload: {str(e)}"
        )
