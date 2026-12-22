"""Third-party ratings (IMDb, Rotten Tomatoes, Metacritic, ...) via MDBList or OMDb.

MDBList is the richer source (it is the only one with the Rotten Tomatoes
audience/Popcornmeter score). When no MDBList key is configured but the user
set an OMDb key in Settings, OMDb fills IMDb, Rotten Tomatoes (critics/
Tomatometer) and Metacritic instead - OMDb has no audience score.

MDBList's per-title endpoint (``GET /tmdb/{movie|show}/{id}``) returns every
source in one ``ratings`` array, so one call fills one ``external_ratings``
row for all sources. Rows are shared across users and refreshed at most once
per FRESH_FOR; a failed refresh keeps serving the old values.

Quota: the free MDBList tier allows 1000 requests/day. Titles MDBList doesn't
know are cached as empty (no retry until FRESH_FOR passes), concurrent requests
for the same title share one call, and after a daily-limit 429 every fetch is
skipped for an hour.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import datetime, timedelta
from core.timeutil import utcnow
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from core import mdblist as mdblist_client
from models.external_rating import ExternalRating
from models.global_settings import GlobalSettings
from models.users import UserSettings

logger = logging.getLogger(__name__)

# Scrob source key -> MDBList ``source`` names (first match wins).
SOURCES: dict[str, tuple[str, ...]] = {
    "imdb": ("imdb",),
    "tomatometer": ("tomatoes",),
    "popcornmeter": ("popcorn", "tomatoesaudience"),
    "metacritic": ("metacritic",),
    "letterboxd": ("letterboxd",),
    "trakt": ("trakt",),
}
MEDIA_TYPES = {"movie": "movie", "tv": "show", "series": "show", "show": "show"}

# Canonical display order for the multi-select rating preference.
ALL_SOURCES = ("tmdb", "imdb", "popcornmeter", "tomatometer", "metacritic", "letterboxd", "trakt")


def normalize_sources(sources, legacy_source: str | None = None, legacy_show_tmdb: bool = False) -> list[str]:
    """Ordered, de-duplicated list of sources to show together.

    ``sources`` is the stored multi-select value; when it is None (user never
    touched the new setting) the legacy single-source pair is translated:
    "tmdb" -> ["tmdb"], "imdb" -> ["imdb"], "imdb"+show_tmdb -> ["tmdb","imdb"].
    An explicit empty list stays empty (show no ratings).
    """
    if sources is None:
        if not legacy_source or legacy_source == "tmdb" or legacy_source not in SOURCES:
            return ["tmdb"]
        return (["tmdb"] if legacy_show_tmdb else []) + [legacy_source]
    picked = {s for s in sources if s in ALL_SOURCES}
    return [s for s in ALL_SOURCES if s in picked]

FRESH_FOR = timedelta(hours=24)
KEEP_FOR = timedelta(days=30)        # how far back the page bootstrap map looks
FETCH_WAIT_SECONDS = 4.0             # a page never waits longer than this for MDBList
DAILY_LIMIT_PAUSE_SECONDS = 3600
RATE_LIMIT_PAUSE_SECONDS = 60

_paused_until = 0.0
_inflight: dict[tuple[str, int], asyncio.Task] = {}

# Per-service rate-limit state for the Settings UI (in-memory; resets on
# restart). The global _paused_until still gates every fetch exactly as
# before - this only records *which* service caused the pause and why.
# service -> {"reason", "paused_until" (monotonic), "paused_until_wall",
#             "last_occurrence" (wall, naive UTC)}
_service_status: dict[str, dict[str, Any]] = {}
SERVICES = ("mdblist", "omdb")
SERVICE_LABELS = {"mdblist": "MDBList", "omdb": "OMDb"}


def _pause(service: str, reason: str, seconds: float) -> None:
    """Pause external-rating fetches and record why, for the status endpoint."""
    global _paused_until
    _paused_until = max(_paused_until, time.monotonic() + seconds)
    now = utcnow()
    _service_status[service] = {
        "reason": reason,  # rate_limited | daily_limit | invalid_key
        "paused_until": time.monotonic() + seconds,
        "paused_until_wall": now + timedelta(seconds=seconds),
        "last_occurrence": now,
    }


def service_status() -> list[dict[str, Any]]:
    """Rate-limit state per ratings service, for Settings -> Display.

    ``state`` is "paused" while the pause is still in effect, else "ok".
    Timestamps are ISO-8601 UTC (``Z``); ``paused_until``/``last_occurrence``
    are None when the service was never limited since startup.
    """
    now_mono = time.monotonic()
    out = []
    for service in SERVICES:
        entry = _service_status.get(service)
        active = bool(entry) and entry["paused_until"] > now_mono
        out.append({
            "service": service,
            "label": SERVICE_LABELS[service],
            "state": "paused" if active else "ok",
            "reason": entry["reason"] if entry else None,
            "paused_until": entry["paused_until_wall"].isoformat() + "Z" if entry else None,
            "last_occurrence": entry["last_occurrence"].isoformat() + "Z" if entry else None,
        })
    return out

_URL_BASES = {
    "tomatometer": "https://www.rottentomatoes.com",
    "popcornmeter": "https://www.rottentomatoes.com",
}
# Exact hostnames a source's badge may link to; anything else is dropped.
_URL_HOSTS: dict[str, frozenset[str]] = {
    "imdb": frozenset({"imdb.com", "www.imdb.com"}),
    "tomatometer": frozenset({"rottentomatoes.com", "www.rottentomatoes.com"}),
    "popcornmeter": frozenset({"rottentomatoes.com", "www.rottentomatoes.com"}),
    "metacritic": frozenset({"metacritic.com", "www.metacritic.com"}),
    "letterboxd": frozenset({"letterboxd.com", "www.letterboxd.com", "boxd.it"}),
    "trakt": frozenset({"trakt.tv", "www.trakt.tv"}),
}


def _url(source: str, raw: Any) -> str | None:
    """A safe link for ``source`` or None: https only, exact allowlisted host, no credentials."""
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        return None
    if any(ord(c) < 0x21 or ord(c) == 0x7F or c == "\\" for c in raw):
        return None
    base = _URL_BASES.get(source)
    if raw.startswith("/") and not raw.startswith("//"):
        return base + raw if base else None
    hosts = _URL_HOSTS.get(source)
    if not hosts:
        return None
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username is not None or parts.password is not None:
        return None
    if port not in (None, 443) or (parts.hostname or "") not in hosts or "@" in parts.netloc:
        return None
    return raw


def sanitize(ratings: Any) -> dict[str, dict[str, Any]]:
    """Re-validate the link of every cached entry (rows written before validation may hold anything)."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(ratings, dict):
        return out
    for source, entry in ratings.items():
        if source in SOURCES and isinstance(entry, dict):
            out[source] = {**entry, "url": _url(source, entry.get("url"))}
    return out


def parse(data: Any) -> dict[str, dict[str, Any]]:
    """MDBList item response -> {source: {"value", "votes", "url"}}; sources without a value are left out."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(data, dict):
        return out
    by_name = {r.get("source"): r for r in data.get("ratings") or [] if isinstance(r, dict)}
    for key, names in SOURCES.items():
        for name in names:
            entry = by_name.get(name)
            if not entry or entry.get("value") is None:
                continue
            try:
                value = float(entry["value"])
            except (TypeError, ValueError):
                continue
            votes = entry.get("votes")
            out[key] = {
                "value": value,
                "votes": int(votes) if isinstance(votes, (int, float)) else None,
                "url": _url(key, entry.get("url")),
            }
            break
    return out


def parse_omdb(data: Any) -> dict[str, dict[str, Any]]:
    """OMDb item response -> {source: {"value", "votes", "url"}}.

    OMDb provides IMDb (imdbRating), Rotten Tomatoes critics (Ratings array)
    and Metacritic (Metascore). It has NO Rotten Tomatoes audience score, so
    popcornmeter is never filled from OMDb.
    """
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(data, dict) or data.get("Response") == "False":
        return out
    imdb_id = data.get("imdbID")
    imdb_url = f"https://www.imdb.com/title/{imdb_id}/" if isinstance(imdb_id, str) and re.fullmatch(r"tt\d+", imdb_id) else None
    def num(raw):
        try:
            return float(str(raw).replace(",", ""))
        except (TypeError, ValueError):
            return None
    rating = num(data.get("imdbRating"))
    if rating is not None:
        votes = num(data.get("imdbVotes"))
        out["imdb"] = {"value": rating, "votes": int(votes) if votes is not None else None, "url": imdb_url}
    for entry in data.get("Ratings") or []:
        if not isinstance(entry, dict):
            continue
        value = num(str(entry.get("Value", "")).rstrip("%"))
        if value is None:
            continue
        if entry.get("Source") == "Rotten Tomatoes":
            out["tomatometer"] = {"value": value, "votes": None, "url": None}
        elif entry.get("Source") == "Metacritic":
            out.setdefault("metacritic", {"value": value, "votes": None, "url": None})
    meta = num(data.get("Metascore"))
    if meta is not None:
        out.setdefault("metacritic", {"value": meta, "votes": None, "url": None})
    return out


async def resolve_omdb_key(db: AsyncSession, user_id: int) -> str | None:
    """The user's OMDb key from Settings, else the OMDB_API_KEY env fallback."""
    user_key = (await db.execute(
        select(UserSettings.omdb_api_key).where(UserSettings.user_id == user_id)
    )).scalar_one_or_none()
    return user_key or os.environ.get("OMDB_API_KEY") or None


async def resolve_tmdb_key(db: AsyncSession, user_id: int) -> str | None:
    """User TMDB key, else admin global (env fallback lives in core.tmdb)."""
    user_key = (await db.execute(
        select(UserSettings.tmdb_api_key).where(UserSettings.user_id == user_id)
    )).scalar_one_or_none()
    if user_key:
        return user_key
    return (await db.execute(
        select(GlobalSettings.tmdb_api_key).where(GlobalSettings.id == 1)
    )).scalar_one_or_none()


async def resolve_api_key(db: AsyncSession, user_id: int) -> str | None:
    """The user's own MDBList key, else the admin's global one."""
    user_key = (await db.execute(
        select(UserSettings.mdblist_api_key).where(UserSettings.user_id == user_id)
    )).scalar_one_or_none()
    if user_key:
        return user_key
    return (await db.execute(
        select(GlobalSettings.mdblist_api_key).where(GlobalSettings.id == 1)
    )).scalar_one_or_none()


async def _load(db: AsyncSession, media_type: str, tmdb_id: int) -> ExternalRating | None:
    return (await db.execute(
        select(ExternalRating).where(ExternalRating.media_type == media_type, ExternalRating.tmdb_id == tmdb_id)
    )).scalar_one_or_none()


async def _store(media_type: str, tmdb_id: int, ratings: dict) -> None:
    from db import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        stmt = insert(ExternalRating).values(
            media_type=media_type, tmdb_id=tmdb_id, ratings=ratings, fetched_at=utcnow(),
        ).on_conflict_do_update(
            constraint="uq_external_ratings_title",
            set_={"ratings": ratings, "fetched_at": utcnow()},
        )
        await session.execute(stmt)
        await session.commit()


async def _fetch_omdb(omdb_key: str, tmdb_key: str | None, media_type: str, tmdb_id: int) -> dict | None:
    """OMDb ratings for a title, via its IMDb id from TMDB external_ids."""
    import httpx
    from core import tmdb as tmdb_client
    try:
        ids = await tmdb_client.get_external_ids(tmdb_id, media_type, api_key=tmdb_key)
    except Exception as exc:
        logger.debug("TMDB external_ids failed for %s/%s: %s", media_type, tmdb_id, exc)
        return None
    imdb_id = (ids or {}).get("imdb_id")
    if not imdb_id:
        return {}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get("https://www.omdbapi.com/", params={"apikey": omdb_key, "i": imdb_id})
        if resp.status_code == 401:
            logger.info("OMDb rejected the API key; external ratings paused for an hour")
            _pause("omdb", "invalid_key", DAILY_LIMIT_PAUSE_SECONDS)
            return None
        if resp.status_code == 429:
            _pause("omdb", "daily_limit", DAILY_LIMIT_PAUSE_SECONDS)
            return None
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.debug("OMDb fetch failed for %s/%s: %s", media_type, tmdb_id, exc)
        return None
    if isinstance(data, dict) and "limit" in str(data.get("Error", "")).lower():
        _pause("omdb", "daily_limit", DAILY_LIMIT_PAUSE_SECONDS)
        return None
    return parse_omdb(data)


async def _fetch_and_store(api_key: str | None, media_type: str, tmdb_id: int,
                           omdb_key: str | None = None, tmdb_key: str | None = None) -> dict[str, dict[str, Any]] | None:
    """One MDBList (or OMDb) call + upsert. Runs in its own session so it can outlive the request."""
    if not api_key:
        ratings = await _fetch_omdb(omdb_key, tmdb_key, media_type, tmdb_id) if omdb_key else None
        if ratings is None:
            return None
        await _store(media_type, tmdb_id, ratings)
        return ratings
    try:
        data = await mdblist_client._request_json(
            "GET", f"/tmdb/{media_type}/{tmdb_id}", api_key,
            ignore_statuses={404}, rate_limit_retries=0,
        )
    except mdblist_client.MDBListDailyLimitError:
        _pause("mdblist", "daily_limit", DAILY_LIMIT_PAUSE_SECONDS)
        logger.info("MDBList daily limit reached; external ratings paused for an hour")
        return None
    except mdblist_client.MDBListAPIError as exc:
        if "(429)" in str(exc):
            _pause("mdblist", "rate_limited", RATE_LIMIT_PAUSE_SECONDS)
        logger.debug("External ratings fetch failed for %s/%s: %s", media_type, tmdb_id, exc)
        return None

    ratings = parse(data)
    await _store(media_type, tmdb_id, ratings)
    return ratings


async def get_ratings(
    db: AsyncSession, api_key: str | None, media_type: str, tmdb_id: int,
    omdb_key: str | None = None, tmdb_key: str | None = None,
) -> dict[str, dict[str, Any]]:
    """All cached sources for a title, refreshing from MDBList when stale.

    Never waits more than FETCH_WAIT_SECONDS for MDBList: on timeout the old
    values (or {}) are returned and the fetch finishes in the background.
    """
    row = await _load(db, media_type, tmdb_id)
    cached = sanitize(row.ratings) if row else {}
    if row and utcnow() - row.fetched_at < FRESH_FOR:
        return cached
    if (not api_key and not omdb_key) or time.monotonic() < _paused_until:
        return cached

    key = (media_type, tmdb_id)
    task = _inflight.get(key)
    if task is None:
        task = asyncio.get_running_loop().create_task(
            _fetch_and_store(api_key, media_type, tmdb_id, omdb_key=omdb_key, tmdb_key=tmdb_key))
        _inflight[key] = task
        task.add_done_callback(lambda _t, k=key: _inflight.pop(k, None))
    try:
        fresh = await asyncio.wait_for(asyncio.shield(task), FETCH_WAIT_SECONDS)
    except asyncio.TimeoutError:
        return cached
    return cached if fresh is None else sanitize(fresh)


async def get_ratings_bulk(
    db: AsyncSession, api_key: str | None, media_type: str, tmdb_ids: list[int],
    omdb_key: str | None = None, tmdb_key: str | None = None,
) -> dict[int, dict[str, dict[str, Any]]]:
    """Ratings for many titles at once, for batch consumers (dynamic lists).

    Fresh cached rows are returned as-is; missing/stale titles are fetched
    (MDBList, or OMDb when no MDBList key) with bounded concurrency and
    cached. Unlike get_ratings there is no page-wait timeout - a refresh
    job can wait - but quota pauses are honored: once a 429/daily-limit
    pause kicks in, remaining titles fall back to whatever is cached.
    Fetch failures never raise; the title just keeps its cached values
    (possibly {}), so callers decide what "unknown" means.
    """
    if not tmdb_ids:
        return {}
    rows = (await db.execute(
        select(ExternalRating).where(
            ExternalRating.media_type == media_type,
            ExternalRating.tmdb_id.in_(tmdb_ids),
        )
    )).scalars().all()
    now = utcnow()
    result: dict[int, dict[str, dict[str, Any]]] = {}
    to_fetch: list[int] = []
    for tmdb_id in tmdb_ids:
        row = next((r for r in rows if r.tmdb_id == tmdb_id), None)
        result[tmdb_id] = sanitize(row.ratings) if row else {}
        if row is None or now - row.fetched_at >= FRESH_FOR:
            to_fetch.append(tmdb_id)
    if not to_fetch or (not api_key and not omdb_key):
        return result

    semaphore = asyncio.Semaphore(8)

    async def fetch_one(tmdb_id: int) -> None:
        async with semaphore:
            if time.monotonic() < _paused_until:
                return
            try:
                fresh = await _fetch_and_store(
                    api_key, media_type, tmdb_id, omdb_key=omdb_key, tmdb_key=tmdb_key)
            except Exception as exc:  # _store can fail; never sink the batch
                logger.debug("Bulk ratings fetch failed for %s/%s: %s", media_type, tmdb_id, exc)
                return
            if fresh is not None:
                result[tmdb_id] = sanitize(fresh)

    await asyncio.gather(*(fetch_one(tmdb_id) for tmdb_id in to_fetch))
    return result


async def cached_map(db: AsyncSession, source: str) -> tuple[dict[str, float], list[str], list[str]]:
    """Every cached value of one source from the last KEEP_FOR, for the page bootstrap.

    Returns (values, stale, missing) with keys like "m123" (movie) / "s45" (show):
    values  - {"m123": 94.0}
    stale   - older than FRESH_FOR: shown, but refreshed by the browser when visible
    missing - fetched, but MDBList has no value for this source (badge falls back to TMDB)
    """
    now = utcnow()
    rows = (await db.execute(
        select(ExternalRating.media_type, ExternalRating.tmdb_id, ExternalRating.ratings, ExternalRating.fetched_at)
        .where(ExternalRating.fetched_at >= now - KEEP_FOR)
    )).all()
    values: dict[str, float] = {}
    stale: list[str] = []
    missing: list[str] = []
    for media_type, tmdb_id, ratings, fetched_at in rows:
        short = ("m" if media_type == "movie" else "s") + str(tmdb_id)
        entry = (ratings or {}).get(source)
        if entry and entry.get("value") is not None:
            values[short] = entry["value"]
        else:
            missing.append(short)
        if now - fetched_at >= FRESH_FOR:
            stale.append(short)
    return values, stale, missing


async def cached_map_multi(db: AsyncSession, sources: list[str]) -> tuple[dict, dict, list[str]]:
    """cached_map for several sources at once: (values, missing, stale).

    values/missing are keyed by source, then by "m123"/"s45" title key.
    """
    ext = [s for s in sources if s in SOURCES]
    values: dict[str, dict[str, float]] = {s: {} for s in ext}
    missing: dict[str, list[str]] = {s: [] for s in ext}
    stale: list[str] = []
    if not ext:
        return values, missing, stale
    now = utcnow()
    rows = (await db.execute(
        select(ExternalRating.media_type, ExternalRating.tmdb_id, ExternalRating.ratings, ExternalRating.fetched_at)
        .where(ExternalRating.fetched_at >= now - KEEP_FOR)
    )).all()
    for media_type, tmdb_id, ratings, fetched_at in rows:
        short = ("m" if media_type == "movie" else "s") + str(tmdb_id)
        for source in ext:
            entry = (ratings or {}).get(source)
            if entry and entry.get("value") is not None:
                values[source][short] = entry["value"]
            else:
                missing[source].append(short)
        if now - fetched_at >= FRESH_FOR:
            stale.append(short)
    return values, missing, stale
