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
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from sqlalchemy.orm import Session
from sqlmodel import select

from .. import models
from ..database import get_db

router = APIRouter()

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_EXTRACTED_BYTES = 200 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 5000


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _is_within(base_dir: str, target_path: str) -> bool:
    """True only when target_path stays inside base_dir."""
    base = os.path.abspath(base_dir)
    target = os.path.abspath(target_path)
    try:
        return os.path.commonpath([base, target]) == base
    except ValueError:
        return False


def _is_junk_member(name: str) -> bool:
    """True for macOS metadata entries that should not be extracted."""
    parts = name.replace("\\", "/").split("/")
    return parts[0] == "__MACOSX" or parts[-1] == ".DS_Store"


def _safe_extract_zip(archive_path: str, extract_dir: str) -> None:
    total_bytes = 0
    members = 0
    with zipfile.ZipFile(archive_path, "r") as zip_ref:
        for info in zip_ref.infolist():
            if info.is_dir():
                continue
            if _is_junk_member(info.filename):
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
            if _is_junk_member(member.name):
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


def _extracted_file_count(extract_dir: str) -> int:
    count = 0
    for _, _, files in os.walk(extract_dir):
        count += len(files)
    return count


def _enqueue(job: models.Job, local_path: str | None = None) -> None:
    """Enqueue the Celery task, or run it in-process when no broker answers."""
    worker_module = importlib.import_module("backend.app.worker")
    args = (str(job.id), job.model_id, job.model_path)
    kwargs = {"local_path": local_path} if local_path is not None else {}
    try:
        worker_module.analyze_repository_task.delay(*args, **kwargs)
    except Exception:
        try:
            task = worker_module.analyze_repository_task
            if hasattr(task, "run"):
                task.run(*args, **kwargs)
            elif hasattr(task, "__wrapped__"):
                task.__wrapped__(*args, **kwargs)
            else:
                task(*args, **kwargs)
        except Exception as e:
            raise HTTPException(
                status_code=500, detail=f"Failed to start analysis task: {e}"
            )


@router.get("/", response_model=list[models.JobRead])
def list_jobs(
    *,
    db: Session = Depends(get_db),
    status: models.JobStatus | None = Query(None, description="Filter by job status"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """List jobs, newest first, with an optional status filter and paging."""
    statement = select(models.Job)
    if status is not None:
        statement = statement.where(models.Job.status == status)
    statement = (
        statement.order_by(models.Job.created_at.desc()).offset(offset).limit(limit)
    )
    return list(db.exec(statement).all())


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

    _enqueue(db_job)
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


@router.delete("/{job_id}", status_code=204)
def delete_job(*, db: Session = Depends(get_db), job_id: UUID):
    """Delete a job record."""
    job = db.get(models.Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    db.delete(job)
    db.commit()
    return None


@router.get("/{job_id}/result")
def get_job_result(*, db: Session = Depends(get_db), job_id: UUID):
    """Return the stored analysis result, or a clear conflict while it is pending."""
    job = db.get(models.Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.result is None:
        raise HTTPException(
            status_code=409,
            detail=f"Job has no result yet. Current status: {job.status.value if hasattr(job.status, 'value') else job.status}",
        )
    return {"job_id": str(job.id), "status": job.status, "result": job.result}


def _graph_from_result(result) -> tuple[list, list]:
    """Read nodes and edges from a stored result shape, or return empty lists."""
    if isinstance(result, dict):
        graph = result.get("graph") if isinstance(result.get("graph"), dict) else result
        nodes = graph.get("nodes") if isinstance(graph, dict) else None
        edges = graph.get("edges") if isinstance(graph, dict) else None
        return (
            nodes if isinstance(nodes, list) else [],
            edges if isinstance(edges, list) else [],
        )
    return [], []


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

    nodes, edges = _graph_from_result(job.result)
    return {
        "job_id": str(job.id),
        "source": "stored_result" if (nodes or edges) else "empty",
        "nodes": nodes,
        "edges": edges,
    }


@router.post("/{job_id}/retry", response_model=models.JobRead)
def retry_job(*, db: Session = Depends(get_db), job_id: UUID):
    """Reset a finished git job to QUEUED and enqueue it again."""
    job = db.get(models.Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status in (models.JobStatus.QUEUED, models.JobStatus.PARSING,
                      models.JobStatus.BUILDING_GRAPH, models.JobStatus.EXPLAINING):
        raise HTTPException(
            status_code=409, detail=f"Job is still active. Current status: {job.status}"
        )
    if job.source_type == "upload":
        raise HTTPException(
            status_code=409, detail="Upload jobs need a new upload to run again"
        )
    job.status = models.JobStatus.QUEUED
    job.progress = 0
    job.result = None
    job.updated_at = _now()
    db.add(job)
    db.commit()
    db.refresh(job)
    _enqueue(job)
    return job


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
        if _extracted_file_count(extract_dir) == 0:
            raise ValueError("Archive has no files to analyze")

        db_job = models.Job(
            repo_url=f"local:{filename}",
            source_type="upload",
            model_id=model_id or "llama-3.2-1b",
            model_path=model_path,
        )
        db.add(db_job)
        db.commit()
        db.refresh(db_job)

        _enqueue(db_job, local_path=extract_dir)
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
