"""Endpoints behind the selectable rating sources (Settings -> Display)."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core import external_ratings
from db import get_db
from dependencies import get_current_user
from models.users import User, UserSettings

router = APIRouter()


async def _display_sources(db: AsyncSession, user_id: int) -> list[str]:
    row = (await db.execute(
        select(UserSettings.rating_sources, UserSettings.rating_source, UserSettings.rating_show_tmdb)
        .where(UserSettings.user_id == user_id)
    )).first()
    if not row:
        return ["tmdb"]
    return external_ratings.normalize_sources(row[0], row[1], bool(row[2]))


@router.get("/status")
async def get_ratings_status(current_user: User = Depends(get_current_user)):
    """Per-service rate-limit state (MDBList/OMDb) for Settings -> Display.

    In-memory state: a service shows "paused" with a reason
    (rate_limited/daily_limit/invalid_key) and retry time while fetches are
    being skipped; resets to "ok" on restart.
    """
    return {"services": external_ratings.service_status()}


@router.get("/map")
async def get_rating_map(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Selected sources plus every cached value of each (poster badges).

    ``source``/``values``/``missing`` keep the legacy single-source shape
    (first external source) for older clients.
    """
    sources = await _display_sources(db, current_user.id)
    ext = [s for s in sources if s != "tmdb"]
    if not ext:
        return {"sources": sources, "source": "tmdb", "show_tmdb": "tmdb" in sources,
                "values": {}, "values_by_source": {}, "stale": [], "missing": [], "missing_by_source": {}}
    values_by_source, missing_by_source, stale = await external_ratings.cached_map_multi(db, ext)
    return {
        "sources": sources,
        "source": ext[0],
        "show_tmdb": "tmdb" in sources,
        "values": values_by_source.get(ext[0], {}),
        "values_by_source": values_by_source,
        "stale": stale,
        "missing": missing_by_source.get(ext[0], []),
        "missing_by_source": missing_by_source,
    }


@router.get("/{media_type}/{tmdb_id}")
async def get_title_ratings(
    media_type: str,
    tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Ratings for one title, refreshed when older than a day.

    MDBList when a key is configured (only source with the RT audience
    score), otherwise OMDb when the user set an OMDb key in Settings.
    """
    kind = external_ratings.MEDIA_TYPES.get(media_type)
    if not kind:
        raise HTTPException(status_code=400, detail="media_type must be movie or show")
    sources = await _display_sources(db, current_user.id)
    api_key = await external_ratings.resolve_api_key(db, current_user.id)
    omdb_key = None if api_key else await external_ratings.resolve_omdb_key(db, current_user.id)
    tmdb_key = await external_ratings.resolve_tmdb_key(db, current_user.id) if omdb_key else None
    ratings = await external_ratings.get_ratings(
        db, api_key, kind, tmdb_id, omdb_key=omdb_key, tmdb_key=tmdb_key)
    ext = [s for s in sources if s != "tmdb"]
    return {
        "sources": sources,
        "source": ext[0] if ext else "tmdb",
        "show_tmdb": "tmdb" in sources,
        "ratings": ratings,
        "has_api_key": bool(api_key or omdb_key),
        "provider": "mdblist" if api_key else "omdb" if omdb_key else None,
    }
