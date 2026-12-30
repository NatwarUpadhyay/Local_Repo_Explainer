# backend/app/api/health.py
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..database import get_db

router = APIRouter()


class HealthResponse(BaseModel):
    status: str
    services: dict


def _database_ok(db: Session) -> bool:
    """Run a tiny query to confirm the database answers."""
    try:
        db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


@router.get("/system/health", response_model=HealthResponse)
async def health_check(db: Session = Depends(get_db)):
    """
    Health check endpoint. The database entry is a real query; the other
    entries remain placeholder labels for now.
    """
    db_ok = _database_ok(db)
    return {
        "status": "ok" if db_ok else "degraded",
        "services": {
            "database": "ok" if db_ok else "error",
            "cache": "not_checked",
            "queue": "not_checked",
            "llm_service": "not_checked",
        },
    }
