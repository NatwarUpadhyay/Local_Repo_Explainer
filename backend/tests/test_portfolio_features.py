"""Tests for job listing, delete, result, graph, retry, health, request id, and upload guards."""

import io
import zipfile
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from backend.app.api.health import _database_ok
from backend.app.database import get_db
from backend.app.main import app
from backend.app.models import Job, JobStatus

engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)


def _override_get_db():
    with Session(engine) as session:
        yield session


@pytest.fixture(name="client")
def client_fixture():
    SQLModel.metadata.create_all(engine)
    previous = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous
        SQLModel.metadata.drop_all(engine)


def make_zip(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buffer.getvalue()


def set_job(job_id: str, **fields) -> None:
    with Session(engine) as session:
        job = session.get(Job, UUID(job_id))
        for key, value in fields.items():
            setattr(job, key, value)
        session.add(job)
        session.commit()


def create_job(client, repo_url="https://github.com/owner/repo", mocker=None) -> str:
    if mocker is not None:
        mocker.patch("backend.app.worker.analyze_repository_task.delay", mocker.MagicMock())
    response = client.post("/api/v1/jobs/", json={"repo_url": repo_url, "source_type": "git"})
    assert response.status_code == 201
    return response.json()["id"]


def test_list_jobs_filters_and_pages(client, mocker):
    ids = [create_job(client, f"https://github.com/owner/repo{i}", mocker) for i in range(3)]
    listed = client.get("/api/v1/jobs/")
    assert listed.status_code == 200
    assert {row["id"] for row in listed.json()} == set(ids)

    set_job(ids[0], status=JobStatus.FAILED)
    failed = client.get("/api/v1/jobs/", params={"status": "FAILED"})
    assert [row["id"] for row in failed.json()] == [ids[0]]

    page = client.get("/api/v1/jobs/", params={"limit": 1, "offset": 1})
    assert len(page.json()) == 1
    assert client.get("/api/v1/jobs/", params={"status": "NOPE"}).status_code == 422
    assert client.get("/api/v1/jobs/", params={"limit": 0}).status_code == 422
    assert client.get("/api/v1/jobs/", params={"offset": -1}).status_code == 422


def test_delete_job(client, mocker):
    job_id = create_job(client, mocker=mocker)
    assert client.delete(f"/api/v1/jobs/{job_id}").status_code == 204
    assert client.get(f"/api/v1/jobs/{job_id}").status_code == 404
    assert client.delete(f"/api/v1/jobs/{job_id}").status_code == 404


def test_result_and_graph_endpoints(client, mocker):
    job_id = create_job(client, mocker=mocker)
    missing_result = client.get(f"/api/v1/jobs/{job_id}/result")
    assert missing_result.status_code == 409
    assert "no result yet" in missing_result.json()["detail"]

    await_graph = client.get(f"/api/v1/jobs/{job_id}/graph")
    assert await_graph.status_code == 400

    result = {"nodes": [{"id": "a"}], "edges": [{"source": "a", "target": "b"}]}
    set_job(job_id, status=JobStatus.COMPLETED, result=result)
    stored = client.get(f"/api/v1/jobs/{job_id}/result")
    assert stored.status_code == 200
    assert stored.json()["result"] == result
    graph = client.get(f"/api/v1/jobs/{job_id}/graph")
    assert graph.status_code == 200
    assert graph.json()["source"] == "stored_result"
    assert graph.json()["nodes"] == result["nodes"]
    assert graph.json()["edges"] == result["edges"]

    set_job(job_id, result={"graph": {"nodes": [{"id": "n"}], "edges": []}})
    nested = client.get(f"/api/v1/jobs/{job_id}/graph").json()
    assert nested["nodes"] == [{"id": "n"}]

    set_job(job_id, result="not a graph")
    empty = client.get(f"/api/v1/jobs/{job_id}/graph").json()
    assert empty["source"] == "empty"
    assert empty["nodes"] == [] and empty["edges"] == []


def test_retry_job_rules(client, mocker):
    delay = mocker.MagicMock()
    mocker.patch("backend.app.worker.analyze_repository_task.delay", delay)
    response = client.post("/api/v1/jobs/", json={"repo_url": "https://github.com/a/b"})
    job_id = response.json()["id"]
    assert delay.call_count == 1

    active = client.post(f"/api/v1/jobs/{job_id}/retry")
    assert active.status_code == 409

    set_job(job_id, status=JobStatus.FAILED, progress=60,
            result={"nodes": [], "edges": []})
    retried = client.post(f"/api/v1/jobs/{job_id}/retry")
    assert retried.status_code == 200
    body = retried.json()
    assert body["status"] == "QUEUED"
    assert body["progress"] == 0
    assert body["result"] is None
    assert delay.call_count == 2

    assert client.post("/api/v1/jobs/00000000-0000-0000-0000-000000000000/retry").status_code == 404


def test_upload_job_cannot_be_retried(client, mocker):
    mocker.patch("backend.app.worker.analyze_repository_task.delay", mocker.MagicMock())
    response = client.post(
        "/api/v1/jobs/upload",
        files={"file": ("repo.zip", make_zip({"app.py": "print('hi')"}), "application/zip")},
    )
    assert response.status_code == 201
    job_id = response.json()["id"]
    set_job(job_id, status=JobStatus.FAILED)
    retry = client.post(f"/api/v1/jobs/{job_id}/retry")
    assert retry.status_code == 409
    assert "new upload" in retry.json()["detail"]


def test_upload_rejects_empty_archive_and_skips_macos_junk(client, mocker):
    mocker.patch("backend.app.worker.analyze_repository_task.delay", mocker.MagicMock())
    empty = make_zip({"onlydir/": ""})
    response = client.post(
        "/api/v1/jobs/upload",
        files={"file": ("empty.zip", empty, "application/zip")},
    )
    assert response.status_code == 400
    assert "no files" in response.json()["detail"]

    junk = make_zip({"__MACOSX/._app.py": "junk", ".DS_Store": "junk", "app.py": "print('ok')"})
    response = client.post(
        "/api/v1/jobs/upload",
        files={"file": ("repo.zip", junk, "application/zip")},
    )
    assert response.status_code == 201


def test_health_checks_database(client):
    response = client.get("/api/v1/health/system/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["services"]["database"] == "ok"
    assert body["services"]["cache"] == "not_checked"

    class Broken:
        def execute(self, *args, **kwargs):
            raise RuntimeError("database down")

    assert _database_ok(Broken()) is False


def test_request_id_middleware(client):
    generated = client.get("/")
    assert generated.status_code == 200
    assert len(generated.headers["X-Request-ID"]) == 32

    echoed = client.get("/", headers={"X-Request-ID": "abc-123"})
    assert echoed.headers["X-Request-ID"] == "abc-123"

    cleaned = client.get("/", headers={"X-Request-ID": "abc def<script>"})
    assert cleaned.headers["X-Request-ID"] == "abcdefscript"
