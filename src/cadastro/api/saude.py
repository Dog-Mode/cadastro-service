"""Liveness endpoint, dependency-free by design."""

from fastapi import APIRouter

router = APIRouter()


@router.get("/health")
async def health() -> dict[str, str]:
    """Answer whether the process is up; touches no database or dependency."""
    return {"status": "ok"}
