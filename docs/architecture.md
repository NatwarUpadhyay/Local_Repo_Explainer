# Architecture

## High-level design

This is the architecture of the code in this repo today. The backend stores jobs
in SQLModel, runs analysis in a Celery task when a broker answers, and falls
back to running the task in-process when it does not. The LLM is local and
optional.

```mermaid
flowchart LR
  subgraph Front[Next.js frontend]
    Page[Upload, job progress, results, chat]
  end
  subgraph Backend[FastAPI backend]
    API[Jobs, models, chat, health routes]
    MW[Request ID middleware]
    DB[(SQLModel database)]
    Worker[Celery task or synchronous fallback]
    Guards[Upload guards: type, size, safe paths, empty archive]
    Parsers[Language parsers and code analyzer]
  end
  subgraph Model[Model layer]
    LLM[Local LLM service]
  end
  Page --> MW --> API
  API --> Guards
  API --> DB
  Result[Result and graph read from job.result]
  API --> Result
  API -->|enqueue, fallback to run| Worker
  Worker --> Parsers
  Worker --> LLM
  Worker --> DB
  Page -->|chat with context| API
  Health[Health check: real SELECT 1 for database] --> DB
```

## Jobs API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/v1/jobs/` | List jobs, newest first; optional `status`, `limit`, `offset` |
| POST | `/api/v1/jobs/` | Create a git job and enqueue it |
| GET | `/api/v1/jobs/{id}` | Job status and record |
| DELETE | `/api/v1/jobs/{id}` | Delete the job record |
| GET | `/api/v1/jobs/{id}/result` | Stored result; 409 while there is none |
| GET | `/api/v1/jobs/{id}/graph` | Nodes and edges from the stored result; 400 until complete |
| POST | `/api/v1/jobs/{id}/retry` | Reset a finished git job to QUEUED and enqueue again |
| POST | `/api/v1/jobs/upload` | Upload a `.zip`, `.tar.gz`, or `.tgz` archive |

## Limits

- The upload worker runs from a temporary extracted folder. A finished upload
  job cannot be retried in place; upload the archive again.
- The graph endpoint reads nodes and edges from the stored result. It does not
  build a graph itself.
- Health checks the database with a real query. Cache, queue, and LLM entries
  are reported as `not_checked`.
- No test calls a live LLM. Worker and broker calls are mocked in tests.
