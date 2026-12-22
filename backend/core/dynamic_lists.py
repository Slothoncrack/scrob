"""Dynamic lists: filter-defined lists whose items refresh on a schedule.

A dynamic list is a regular ``List`` plus a ``DynamicListConfig`` holding
the filters (e.g. "thriller movies, rating 8.0+, released after 2010, not
watched yet"). Refreshing runs the filters against TMDB Discover, drops
titles the owner already watched, and materializes the result into
``list_items`` - so the web UI, Kodi, Trakt/MDBList list sync and exports
all see an ordinary, always-current list with no manual maintenance.
"""

import logging
import re
from datetime import date, datetime, timedelta
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from core import external_ratings, tmdb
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
    "most_voted": ("vote_count.desc", "vote_count.desc"),
    # revenue is a movie-only Discover sort; series fall back to popularity
    # (validated below so it is rejected for series instead).
    "revenue": ("revenue.desc", "popularity.desc"),
}

# Award presets. TMDB Discover has no awards parameter, so these map to
# community-maintained TMDB keywords (verified on themoviedb.org keyword
# pages, Dec 2026). Tagging is imperfect: coverage depends on contributors,
# and e.g. there is no "academy award nominee" keyword, only winner ones.
AWARD_PRESETS: dict[str, list[int]] = {
    # "academy award winner" (353465) OR "oscar-winner" (337571)
    "academy_award_winner": [353465, 337571],
    # "bafta-nominated" (320648) - nominees incl. winners, no winner-only tag
    "bafta_nominee": [320648],
    # "golden globe award" (341034) - does not distinguish win vs nomination
    "golden_globe": [341034],
    # "palme d'or" (337964)
    "palme_dor": [337964],
    # "emmy nominee" (384626) - nominees incl. winners
    "emmy_nominee": [384626],
}

MONETIZATION_TYPES = ("flatrate", "free", "ads", "rent", "buy")

# Cap on Discover pages scanned per refresh (20 results each), so a list
# with exclude_watched still fills up even if the owner watched most of
# the first pages, without hammering TMDB. External-rating post-filters
# (IMDb/RT minimums) drop far more candidates, so they scan deeper.
MAX_DISCOVER_PAGES = 25
MAX_DISCOVER_PAGES_EXTERNAL = 50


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
    sort_by: Literal["popularity", "rating", "newest", "oldest", "title", "most_voted", "revenue"] = "popularity"
    limit: int = Field(default=50, ge=1, le=200)
    # --- Full TMDB Discover surface -------------------------------------
    max_votes: Optional[int] = Field(default=None, ge=0, le=10_000_000)
    awards: list[Literal["academy_award_winner", "bafta_nominee", "golden_globe", "palme_dor", "emmy_nominee"]] = Field(default_factory=list)
    keyword_ids: list[int] = Field(default_factory=list)
    exclude_keyword_ids: list[int] = Field(default_factory=list)
    cast_ids: list[int] = Field(default_factory=list)       # movies only
    crew_ids: list[int] = Field(default_factory=list)       # movies only
    people_ids: list[int] = Field(default_factory=list)     # movies only
    company_ids: list[int] = Field(default_factory=list)
    exclude_company_ids: list[int] = Field(default_factory=list)
    network_ids: list[int] = Field(default_factory=list)    # series only
    original_language: Optional[str] = None                 # ISO 639-1, e.g. "de"
    origin_countries: list[str] = Field(default_factory=list)  # ISO 3166-1, e.g. ["DE"]
    watch_provider_ids: list[int] = Field(default_factory=list)
    exclude_watch_provider_ids: list[int] = Field(default_factory=list)
    watch_region: Optional[str] = None                      # ISO 3166-1, required by TMDB for provider filters
    watch_monetization_types: list[Literal["flatrate", "free", "ads", "rent", "buy"]] = Field(default_factory=list)
    runtime_min: Optional[int] = Field(default=None, ge=0, le=10_000)  # minutes
    runtime_max: Optional[int] = Field(default=None, ge=0, le=10_000)
    certification_country: Optional[str] = None             # movies only, e.g. "DE"
    certification: Optional[str] = None                     # exact, e.g. "FSK 12" / "PG-13"
    certification_min: Optional[str] = None
    certification_max: Optional[str] = None
    release_types: list[int] = Field(default_factory=list)  # movies only, TMDB 1-6
    region: Optional[str] = None                            # regional release dates (movies)
    release_date_from: Optional[date] = None                # exact dates; override year bounds
    release_date_to: Optional[date] = None
    include_adult: bool = False
    include_video: bool = False                            # movies only
    tv_status: list[int] = Field(default_factory=list)      # series only, TMDB 0-5
    tv_type: list[int] = Field(default_factory=list)        # series only, TMDB 0-6
    screened_theatrically: bool = False                     # series only
    include_null_first_air_dates: bool = False              # series only
    # --- External-rating post-filters (not TMDB Discover) ---------------
    # Applied locally after Discover against cached MDBList/OMDb ratings;
    # titles without a rating for a set minimum are excluded.
    min_imdb_rating: Optional[float] = Field(default=None, ge=0, le=10)
    min_rt_audience: Optional[float] = Field(default=None, ge=0, le=100)  # Popcornmeter %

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
        if self.max_votes is not None and self.max_votes < self.min_votes:
            raise ValueError("max_votes must not be less than min_votes")
        if self.runtime_min is not None and self.runtime_max is not None and self.runtime_min > self.runtime_max:
            raise ValueError("runtime_min must not be greater than runtime_max")
        if self.release_date_from and self.release_date_to and self.release_date_from > self.release_date_to:
            raise ValueError("release_date_from must not be after release_date_to")
        for name in ("keyword_ids", "exclude_keyword_ids", "cast_ids", "crew_ids",
                     "people_ids", "company_ids", "exclude_company_ids",
                     "network_ids", "watch_provider_ids", "exclude_watch_provider_ids"):
            ids = getattr(self, name)
            if any(not isinstance(i, int) or i <= 0 for i in ids):
                raise ValueError(f"{name} must contain positive TMDB ids")
            setattr(self, name, list(dict.fromkeys(ids)))
        if set(self.keyword_ids) & set(self.exclude_keyword_ids):
            raise ValueError("keyword_ids and exclude_keyword_ids overlap")
        if self.original_language is not None:
            lang = self.original_language.strip().lower()
            if not re.fullmatch(r"[a-z]{2,3}", lang):
                raise ValueError("original_language must be an ISO 639-1 code like 'de'")
            self.original_language = lang
        countries = []
        for code in self.origin_countries:
            code = str(code).strip().upper()
            if not re.fullmatch(r"[A-Z]{2}", code):
                raise ValueError("origin_countries must contain ISO 3166-1 codes like 'DE'")
            if code not in countries:
                countries.append(code)
        self.origin_countries = countries
        for name in ("watch_region", "certification_country", "region"):
            value = getattr(self, name)
            if value is not None:
                value = value.strip().upper()
                if not re.fullmatch(r"[A-Z]{2}", value):
                    raise ValueError(f"{name} must be an ISO 3166-1 code like 'DE'")
                setattr(self, name, value)
        if (self.watch_provider_ids or self.exclude_watch_provider_ids
                or self.watch_monetization_types) and not self.watch_region:
            raise ValueError("watch_region is required for watch provider filters")
        if any(t not in range(1, 7) for t in self.release_types):
            raise ValueError("release_types must contain TMDB release type ids 1-6")
        if any(t not in range(0, 6) for t in self.tv_status):
            raise ValueError("tv_status must contain TMDB status ids 0-5")
        if any(t not in range(0, 7) for t in self.tv_type):
            raise ValueError("tv_type must contain TMDB type ids 0-6")
        if self.media_type == "series":
            movie_only = [n for n in ("cast_ids", "crew_ids", "people_ids", "release_types")
                          if getattr(self, n)]
            if self.certification or self.certification_min or self.certification_max:
                movie_only.append("certification")
            if self.sort_by == "revenue":
                movie_only.append("sort_by=revenue")
            if movie_only:
                raise ValueError(f"Not supported for series (TMDB Discover TV): {', '.join(movie_only)}")
        else:
            tv_only = [n for n in ("network_ids", "tv_status", "tv_type") if getattr(self, n)]
            if tv_only:
                raise ValueError(f"Only supported for series: {', '.join(tv_only)}")
        return self

    @property
    def has_external_rating_filters(self) -> bool:
        return self.min_imdb_rating is not None or self.min_rt_audience is not None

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

    @property
    def award_keyword_ids(self) -> list[int]:
        ids: list[int] = []
        for award in self.awards:
            for kid in AWARD_PRESETS[award]:
                if kid not in ids:
                    ids.append(kid)
        return ids

    def to_discover_params(self) -> dict:
        """TMDB Discover query params for these filters (page excluded).

        Comma = AND, pipe = OR inside one parameter. Genres and award
        keywords are OR'd; people/companies/keywords/watch providers are
        AND'd (all must match), matching MDBList-style expectations.
        """
        movie = self.media_type == "movie"
        params: dict = {
            "sort_by": self.tmdb_sort_by,
            "include_adult": str(self.include_adult).lower(),
            "vote_count.gte": self.min_votes,
        }
        if self.max_votes is not None:
            params["vote_count.lte"] = self.max_votes
        if self.min_rating is not None:
            params["vote_average.gte"] = self.min_rating
        if self.max_rating is not None:
            params["vote_average.lte"] = self.max_rating
        if self.genre_ids:
            params["with_genres"] = "|".join(map(str, self.genre_ids))
        if self.exclude_genre_ids:
            params["without_genres"] = "|".join(map(str, self.exclude_genre_ids))
        # Award presets and explicit keywords share with_keywords; the
        # union is OR'd (TMDB has no grouping for AND-of-ORs here).
        keywords = list(dict.fromkeys([*self.award_keyword_ids, *self.keyword_ids]))
        if keywords:
            params["with_keywords"] = "|".join(map(str, keywords))
        if self.exclude_keyword_ids:
            params["without_keywords"] = "|".join(map(str, self.exclude_keyword_ids))
        if self.cast_ids:
            params["with_cast"] = ",".join(map(str, self.cast_ids))
        if self.crew_ids:
            params["with_crew"] = ",".join(map(str, self.crew_ids))
        if self.people_ids:
            params["with_people"] = ",".join(map(str, self.people_ids))
        if self.company_ids:
            params["with_companies"] = ",".join(map(str, self.company_ids))
        if self.exclude_company_ids:
            params["without_companies"] = "|".join(map(str, self.exclude_company_ids))
        if self.network_ids:
            params["with_networks"] = ",".join(map(str, self.network_ids))
        if self.original_language:
            params["with_original_language"] = self.original_language
        if self.origin_countries:
            params["with_origin_country"] = "|".join(self.origin_countries)
        if self.watch_provider_ids:
            params["with_watch_providers"] = ",".join(map(str, self.watch_provider_ids))
        if self.exclude_watch_provider_ids:
            params["without_watch_providers"] = "|".join(map(str, self.exclude_watch_provider_ids))
        if self.watch_monetization_types:
            params["with_watch_monetization_types"] = "|".join(self.watch_monetization_types)
        if self.watch_region:
            params["watch_region"] = self.watch_region
        if self.runtime_min is not None:
            params["with_runtime.gte"] = self.runtime_min
        if self.runtime_max is not None:
            params["with_runtime.lte"] = self.runtime_max
        date_prefix = "primary_release_date" if movie else "first_air_date"
        date_from = self.release_date_from or (date(self.year_from, 1, 1) if self.year_from else None)
        date_to = self.release_date_to or (date(self.year_to, 12, 31) if self.year_to else None)
        if date_from:
            params[f"{date_prefix}.gte"] = date_from.isoformat()
        if date_to:
            params[f"{date_prefix}.lte"] = date_to.isoformat()
        if movie:
            params["include_video"] = str(self.include_video).lower()
            if self.region:
                params["region"] = self.region
            if self.release_types:
                params["with_release_type"] = "|".join(map(str, self.release_types))
                # with_release_type alone only checks that a release entry
                # of those types exists, even if its date is still in the
                # future (e.g. a digital release announced for next week
                # would already match "watchable at home"). Scoping the
                # release_date window to today makes TMDB count only
                # entries of those types dated today or earlier. Computed
                # at refresh time, never stored in the filters; separate
                # from primary_release_date.lte (year_to/release_date_to),
                # which stays as the user set it.
                params["release_date.lte"] = date.today().isoformat()
            if self.certification_country:
                params["certification_country"] = self.certification_country
            if self.certification:
                params["certification"] = self.certification
            if self.certification_min:
                params["certification.gte"] = self.certification_min
            if self.certification_max:
                params["certification.lte"] = self.certification_max
        else:
            if self.tv_status:
                params["with_status"] = "|".join(map(str, self.tv_status))
            if self.tv_type:
                params["with_type"] = "|".join(map(str, self.tv_type))
            if self.screened_theatrically:
                params["screened_theatrically"] = "true"
            if self.include_null_first_air_dates:
                params["include_null_first_air_dates"] = "true"
        return params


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
    if filters.max_votes is not None and (result.get("vote_count") or 0) > filters.max_votes:
        return False
    if filters.original_language and result.get("original_language") not in (None, filters.original_language):
        return False
    origin = result.get("origin_country") or []
    if filters.origin_countries and origin and not set(origin) & set(filters.origin_countries):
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
    # Scan extra pages when titles will be dropped afterwards: watched
    # titles, and especially external-rating post-filters, which can
    # reject most candidates (unknown rating counts as below minimum).
    if filters.has_external_rating_filters:
        multiplier = 8 if filters.exclude_watched else 5
        max_pages = MAX_DISCOVER_PAGES_EXTERNAL
    elif filters.exclude_watched:
        multiplier, max_pages = 3, MAX_DISCOVER_PAGES
    else:
        multiplier, max_pages = 1, MAX_DISCOVER_PAGES
    wanted = filters.limit * multiplier
    for page in range(1, max_pages + 1):
        data = await discover(
            page=page,
            discover_params=filters.to_discover_params(),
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


def _passes_external_ratings(ratings: dict, filters: DynamicFilters) -> bool:
    """True when every set external-rating minimum is met.

    A title with no value for a set minimum (never fetched, source has
    nothing, or fetch failed/paused) does not pass - "unknown" is treated
    as below the minimum, never as a pass.
    """
    checks = (
        ("imdb", filters.min_imdb_rating),
        ("popcornmeter", filters.min_rt_audience),
    )
    for source, minimum in checks:
        if minimum is None:
            continue
        value = (ratings.get(source) or {}).get("value")
        if value is None or value < minimum:
            return False
    return True


async def _apply_external_rating_filters(
    db: AsyncSession,
    user_id: int,
    candidates: list[dict],
    filters: DynamicFilters,
    tmdb_key: Optional[str],
) -> list[dict]:
    """Keep candidates meeting the IMDb/RT-audience minimums, up to limit.

    Candidates are checked in Discover order in chunks, fetching/caching
    external ratings per chunk and stopping as soon as the list is full,
    so a refresh never burns MDBList/OMDb quota on titles it won't use.
    Note OMDb has no Rotten Tomatoes audience score: with only an OMDb
    key, min_rt_audience can only pass titles already cached from
    MDBList. Rating fetch failures exclude the title for this refresh
    (unknown = below minimum) instead of failing the whole refresh; the
    list fills progressively as the cache warms on later refreshes.
    """
    media_type = "movie" if filters.media_type == "movie" else "show"
    mdblist_key = await external_ratings.resolve_api_key(db, user_id)
    omdb_key = await external_ratings.resolve_omdb_key(db, user_id)
    kept: list[dict] = []
    chunk_size = 40
    for start in range(0, len(candidates), chunk_size):
        if len(kept) >= filters.limit:
            break
        chunk = candidates[start:start + chunk_size]
        try:
            ratings_by_id = await external_ratings.get_ratings_bulk(
                db, mdblist_key, media_type, [c["id"] for c in chunk],
                omdb_key=omdb_key, tmdb_key=tmdb_key,
            )
        except Exception:
            logger.exception("External ratings lookup failed during dynamic list refresh")
            ratings_by_id = {}
        for candidate in chunk:
            if _passes_external_ratings(ratings_by_id.get(candidate["id"]) or {}, filters):
                kept.append(candidate)
                if len(kept) >= filters.limit:
                    break
    return kept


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
        if filters.has_external_rating_filters:
            candidates = await _apply_external_rating_filters(
                db, lst.user_id, candidates, filters, tmdb_key=api_key)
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
