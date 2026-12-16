"""Dynamic lists: filter-defined lists whose items refresh on a schedule.

A dynamic list is a regular ``List`` plus a ``DynamicListConfig`` holding
the filters (e.g. "thriller movies, rating 8.0+, released after 2010, not
watched yet"). Refreshing runs the filters against TMDB Discover, drops
titles the owner already watched, and materializes the result into
``list_items`` - so the web UI, Kodi, Trakt/MDBList list sync and exports
all see an ordinary, always-current list with no manual maintenance.
"""

import logging
from datetime import datetime, timedelta
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from core import tmdb
from core.enrichment import create_media_safely
from core.timeutil import utcnow
from models.base import MediaType
from models.dynamic_list import DynamicListConfig
from models.events import WatchEvent
from models.lists import List as ListModel, ListItem
from models.media import Media
from models.users import UserSettings

logger = logging.getLogger(__name__)

MOVIE_GENRE_IDS: dict[str, int] = {
    "Action": 28, "Adventure": 12, "Animation": 16, "Comedy": 35,
    "Crime": 80, "Documentary": 99, "Drama": 18, "Family": 10751,
    "Fantasy": 14, "History": 36, "Horror": 27, "Music": 10402,
    "Mystery": 9648, "Romance": 10749, "Science Fiction": 878,
    "Thriller": 53, "War": 10752, "Western": 37,
}

TV_GENRE_IDS: dict[str, int] = {
    "Action & Adventure": 10759, "Animation": 16, "Comedy": 35,
    "Crime": 80, "Documentary": 99, "Drama": 18, "Family": 10751,
    "Kids": 10762, "Mystery": 9648, "News": 10763, "Reality": 10764,
    "Sci-Fi & Fantasy": 10765, "Soap": 10766, "Talk": 10767,
    "War & Politics": 10768, "Western": 37,
}

# Friendly sort names -> TMDB discover sort_by values (movie / tv differ
# only for the release-date sorts).
SORT_OPTIONS: dict[str, tuple[str, str]] = {
    "popularity": ("popularity.desc", "popularity.desc"),
    "rating": ("vote_average.desc", "vote_average.desc"),
    "newest": ("primary_release_date.desc", "first_air_date.desc"),
    "oldest": ("primary_release_date.asc", "first_air_date.asc"),
    "title": ("original_title.asc", "original_name.asc"),
}

# Cap on Discover pages scanned per refresh (20 results each), so a list
# with exclude_watched still fills up even if the owner watched most of
# the first pages, without hammering TMDB.
MAX_DISCOVER_PAGES = 25


class DynamicFilters(BaseModel):
    """The filter definition of a dynamic list, stored as JSON."""

    media_type: Literal["movie", "series"] = "movie"
    genres: list[str] = Field(default_factory=list)
    exclude_genres: list[str] = Field(default_factory=list)
    min_rating: Optional[float] = Field(default=None, ge=0, le=10)
    max_rating: Optional[float] = Field(default=None, ge=0, le=10)
    min_votes: int = Field(default=50, ge=0, le=100_000)
    year_from: Optional[int] = Field(default=None, ge=1900, le=2100)
    year_to: Optional[int] = Field(default=None, ge=1900, le=2100)
    exclude_watched: bool = True
    sort_by: Literal["popularity", "rating", "newest", "oldest", "title"] = "popularity"
    limit: int = Field(default=50, ge=1, le=200)

    @field_validator("genres", "exclude_genres")
    @classmethod
    def _clean_genres(cls, value: list[str]) -> list[str]:
        seen: list[str] = []
        for name in value or []:
            name = str(name).strip()
            if name and name not in seen:
                seen.append(name)
        return seen

    @model_validator(mode="after")
    def _validate(self) -> "DynamicFilters":
        genre_map = MOVIE_GENRE_IDS if self.media_type == "movie" else TV_GENRE_IDS
        canonical = {name.lower(): name for name in genre_map}
        for field in ("genres", "exclude_genres"):
            normalized = []
            for name in getattr(self, field):
                match = canonical.get(name.lower())
                if match is None:
                    raise ValueError(
                        f"Unknown {self.media_type} genre: {name!r}. "
                        f"Valid genres: {', '.join(sorted(genre_map))}"
                    )
                if match not in normalized:
                    normalized.append(match)
            setattr(self, field, normalized)
        overlap = set(self.genres) & set(self.exclude_genres)
        if overlap:
            raise ValueError(f"Genres cannot be both included and excluded: {', '.join(sorted(overlap))}")
        if self.year_from is not None and self.year_to is not None and self.year_from > self.year_to:
            raise ValueError("year_from must not be after year_to")
        if self.min_rating is not None and self.max_rating is not None and self.min_rating > self.max_rating:
            raise ValueError("min_rating must not be greater than max_rating")
        return self

    @property
    def genre_ids(self) -> list[int]:
        genre_map = MOVIE_GENRE_IDS if self.media_type == "movie" else TV_GENRE_IDS
        return [genre_map[name] for name in self.genres]

    @property
    def exclude_genre_ids(self) -> list[int]:
        genre_map = MOVIE_GENRE_IDS if self.media_type == "movie" else TV_GENRE_IDS
        return [genre_map[name] for name in self.exclude_genres]

    @property
    def tmdb_sort_by(self) -> str:
        return SORT_OPTIONS[self.sort_by][0 if self.media_type == "movie" else 1]


def format_dynamic_config(config: Optional[DynamicListConfig]) -> Optional[dict]:
    if config is None:
        return None
    return {
        "filters": config.filters,
        "refresh_interval_hours": config.refresh_interval_hours,
        "enabled": config.enabled,
        "last_refreshed_at": config.last_refreshed_at.isoformat() if config.last_refreshed_at else None,
        "last_error": config.last_error,
    }


async def _watched_tmdb_ids(db: AsyncSession, user_id: int, media_type: MediaType) -> set[int]:
    """TMDB ids of this type the user has a completed watch for."""
    result = await db.execute(
        select(Media.tmdb_id)
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(
            WatchEvent.user_id == user_id,
            WatchEvent.completed.is_(True),
            Media.media_type == media_type,
            Media.tmdb_id.isnot(None),
        )
        .distinct()
    )
    return {row[0] for row in result.all()}


def _matches_locally(result: dict, filters: DynamicFilters) -> bool:
    """Defensive re-check of a Discover result against the filters.

    Discover already applies them server-side; this guards against TMDB
    quirks (e.g. rating sorts surfacing low-vote outliers) and makes the
    filter semantics testable without the network.
    """
    if filters.min_rating is not None and (result.get("vote_average") or 0) < filters.min_rating:
        return False
    if filters.max_rating is not None and (result.get("vote_average") or 0) > filters.max_rating:
        return False
    if (result.get("vote_count") or 0) < filters.min_votes:
        return False
    date = result.get("release_date") or result.get("first_air_date") or ""
    year = int(date[:4]) if len(date) >= 4 and date[:4].isdigit() else None
    if filters.year_from is not None and (year is None or year < filters.year_from):
        return False
    if filters.year_to is not None and (year is None or year > filters.year_to):
        return False
    genre_ids = set(result.get("genre_ids") or [])
    if filters.genre_ids and not genre_ids.intersection(filters.genre_ids):
        return False
    if genre_ids.intersection(filters.exclude_genre_ids):
        return False
    return True


async def _fetch_candidates(filters: DynamicFilters, api_key: Optional[str]) -> list[dict]:
    discover = tmdb.discover_movies if filters.media_type == "movie" else tmdb.discover_shows
    candidates: list[dict] = []
    seen: set[int] = set()
    # Scan extra pages when watched titles will be dropped afterwards.
    wanted = filters.limit * 3 if filters.exclude_watched else filters.limit
    for page in range(1, MAX_DISCOVER_PAGES + 1):
        data = await discover(
            page=page,
            genre_ids=filters.genre_ids or None,
            without_genre_ids=filters.exclude_genre_ids or None,
            min_rating=filters.min_rating,
            max_rating=filters.max_rating,
            vote_count_min=filters.min_votes,
            year_from=filters.year_from,
            year_to=filters.year_to,
            sort_by=filters.tmdb_sort_by,
            api_key=api_key,
        )
        results = (data or {}).get("results") or []
        if not results:
            break
        for result in results:
            tmdb_id = result.get("id")
            if not tmdb_id or tmdb_id in seen:
                continue
            seen.add(tmdb_id)
            if _matches_locally(result, filters):
                candidates.append(result)
        if len(candidates) >= wanted or page >= ((data or {}).get("total_pages") or page):
            break
    return candidates


async def refresh_dynamic_list(
    db: AsyncSession,
    lst: ListModel,
    config: DynamicListConfig,
    api_key: Optional[str] = None,
) -> dict:
    """Rebuild a dynamic list's items from its filters. Commits on success.

    On failure the previous items are left untouched, the error is stored
    on the config for display, and the exception is re-raised.
    """
    filters = DynamicFilters(**(config.filters or {}))
    media_type = MediaType.movie if filters.media_type == "movie" else MediaType.series
    try:
        candidates = await _fetch_candidates(filters, api_key)
        if filters.exclude_watched:
            watched = await _watched_tmdb_ids(db, lst.user_id, media_type)
            candidates = [c for c in candidates if c.get("id") not in watched]
        candidates = candidates[: filters.limit]

        media_rows: list[Media] = []
        for result in candidates:
            existing = (
                await db.execute(
                    select(Media).where(Media.tmdb_id == result["id"], Media.media_type == media_type)
                )
            ).scalars().first()
            if existing is not None:
                media_rows.append(existing)
                continue
            media, _created = await create_media_safely(
                db,
                result["id"],
                media_type,
                title=result.get("title") or result.get("name") or "Unknown",
                original_title=result.get("original_title") or result.get("original_name"),
                overview=result.get("overview"),
                poster_path=result.get("poster_path"),
                backdrop_path=result.get("backdrop_path"),
                release_date=result.get("release_date") or result.get("first_air_date"),
                tmdb_rating=result.get("vote_average"),
                tmdb_data={"genre_ids": result.get("genre_ids") or []},
            )
            media_rows.append(media)

        # The refresh owns the list contents: replace wholesale so titles
        # that no longer match (watched, rating dropped, ...) disappear.
        await db.execute(delete(ListItem).where(ListItem.list_id == lst.id))
        for index, media in enumerate(media_rows):
            db.add(ListItem(list_id=lst.id, media_id=media.id, sort_order=index))

        config.last_refreshed_at = utcnow()
        config.last_error = None
        lst.updated_at = utcnow()
        await db.commit()
        return {
            "list_id": lst.id,
            "item_count": len(media_rows),
            "last_refreshed_at": config.last_refreshed_at.isoformat(),
        }
    except Exception as exc:
        await db.rollback()
        config.last_error = str(exc)[:1000]
        try:
            await db.commit()
        except Exception:
            await db.rollback()
        raise


async def refresh_due_dynamic_lists(db: AsyncSession, now: Optional[datetime] = None) -> int:
    """Refresh every enabled dynamic list whose interval has elapsed.

    Called from the auto-sync scheduler tick. One list failing (TMDB down,
    bad key) never blocks the others. Returns how many were refreshed.
    """
    now = now or utcnow()
    result = await db.execute(
        select(DynamicListConfig, ListModel)
        .join(ListModel, ListModel.id == DynamicListConfig.list_id)
        .where(DynamicListConfig.enabled.is_(True))
    )
    refreshed = 0
    for config, lst in result.all():
        due_at = (
            config.last_refreshed_at + timedelta(hours=config.refresh_interval_hours)
            if config.last_refreshed_at
            else None
        )
        if due_at is not None and due_at > now:
            continue
        settings = (
            await db.execute(select(UserSettings).where(UserSettings.user_id == lst.user_id))
        ).scalar_one_or_none()
        try:
            await refresh_dynamic_list(db, lst, config, api_key=settings.tmdb_api_key if settings else None)
            refreshed += 1
        except Exception:
            logger.exception("Dynamic list refresh failed for list %s", lst.id)
    return refreshed
