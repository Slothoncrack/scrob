import os
import unittest
from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test")

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import models  # noqa: F401  (registers every table)
from core import dynamic_lists as dl
from core.timeutil import utcnow
from models.base import Base, MediaType
from models.dynamic_list import DynamicListConfig
from models.events import WatchEvent
from models.lists import List as ListModel, ListItem
from models.media import Media
from models.users import User


class DynamicFiltersTests(unittest.TestCase):
    def test_example_from_feature_request(self) -> None:
        f = dl.DynamicFilters(genres=["thriller"], min_rating=8.0, year_from=2010, exclude_watched=True)
        self.assertEqual(f.genres, ["Thriller"])  # canonicalized
        self.assertEqual(f.genre_ids, [53])
        self.assertEqual(f.tmdb_sort_by, "popularity.desc")

    def test_external_rating_minimums_validated(self) -> None:
        f = dl.DynamicFilters(min_imdb_rating=7.0, min_rt_audience=75)
        self.assertTrue(f.has_external_rating_filters)
        self.assertFalse(dl.DynamicFilters().has_external_rating_filters)
        # Post-filters are not Discover params.
        params = f.to_discover_params()
        self.assertNotIn("min_imdb_rating", params)
        with self.assertRaises(ValidationError):
            dl.DynamicFilters(min_imdb_rating=10.5)
        with self.assertRaises(ValidationError):
            dl.DynamicFilters(min_rt_audience=101)

    def test_passes_external_ratings(self) -> None:
        f = dl.DynamicFilters(min_imdb_rating=7.0, min_rt_audience=75)
        good = {"imdb": {"value": 7.5}, "popcornmeter": {"value": 80}}
        self.assertTrue(dl._passes_external_ratings(good, f))
        self.assertFalse(dl._passes_external_ratings(
            {"imdb": {"value": 6.9}, "popcornmeter": {"value": 80}}, f))
        self.assertFalse(dl._passes_external_ratings(
            {"imdb": {"value": 7.5}, "popcornmeter": {"value": 74}}, f))
        # Unknown rating = below minimum, never a pass.
        self.assertFalse(dl._passes_external_ratings({"imdb": {"value": 9.0}}, f))
        self.assertFalse(dl._passes_external_ratings({}, f))

    def test_unknown_genre_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            dl.DynamicFilters(genres=["Cyberpunk"])

    def test_movie_genre_rejected_for_series(self) -> None:
        with self.assertRaises(ValidationError):
            dl.DynamicFilters(media_type="series", genres=["Thriller"])

    def test_include_exclude_overlap_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            dl.DynamicFilters(genres=["Drama"], exclude_genres=["drama"])

    def test_inverted_ranges_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            dl.DynamicFilters(year_from=2020, year_to=2010)
        with self.assertRaises(ValidationError):
            dl.DynamicFilters(min_rating=9, max_rating=5)

    def test_matches_locally(self) -> None:
        f = dl.DynamicFilters(genres=["Thriller"], min_rating=8.0, year_from=2010, min_votes=100)
        good = {"vote_average": 8.4, "vote_count": 500, "release_date": "2015-05-01", "genre_ids": [53, 18]}
        self.assertTrue(dl._matches_locally(good, f))
        self.assertFalse(dl._matches_locally({**good, "vote_average": 7.9}, f))
        self.assertFalse(dl._matches_locally({**good, "release_date": "2009-05-01"}, f))
        self.assertFalse(dl._matches_locally({**good, "genre_ids": [35]}, f))
        self.assertFalse(dl._matches_locally({**good, "vote_count": 10}, f))


def _movie(tmdb_id: int, title: str, rating: float = 8.5, year: int = 2020) -> dict:
    return {
        "id": tmdb_id, "title": title, "original_title": title,
        "overview": "", "poster_path": f"/{tmdb_id}.jpg", "backdrop_path": None,
        "release_date": f"{year}-01-01", "vote_average": rating,
        "vote_count": 1000, "genre_ids": [53],
    }


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        # Only the tables this feature touches; JSONB columns get a plain
        # JSON variant so SQLite can render them (production is Postgres).
        from sqlalchemy import JSON
        from sqlalchemy.dialects.postgresql import JSONB
        tables = [Base.metadata.tables[name] for name in (
            "users", "shows", "media", "lists", "list_items",
            "dynamic_list_configs", "watch_events", "user_settings",
        )]
        for table in tables:
            for column in table.columns:
                if isinstance(column.type, JSONB):
                    column.type = JSON()
        async with self.engine.begin() as conn:
            await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
        self.session = async_sessionmaker(self.engine, expire_on_commit=False, class_=AsyncSession)
        async with self.session() as db:
            user = User(username="jonas", email="j@example.com", password_hash="x", api_key="test-key")
            db.add(user)
            await db.flush()
            self.user_id = user.id
            watched = Media(tmdb_id=1, media_type=MediaType.movie, title="Already Seen")
            db.add(watched)
            await db.flush()
            db.add(WatchEvent(user_id=user.id, media_id=watched.id, completed=True))
            lst = ListModel(user_id=user.id, name="Top Thrillers")
            db.add(lst)
            await db.flush()
            self.list_id = lst.id
            config = DynamicListConfig(
                list_id=lst.id,
                filters=dl.DynamicFilters(
                    genres=["Thriller"], min_rating=8.0, year_from=2010, limit=2
                ).model_dump(),
                refresh_interval_hours=24,
            )
            db.add(config)
            await db.commit()

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    async def _load(self, db):
        lst = (await db.execute(select(ListModel).where(ListModel.id == self.list_id))).scalar_one()
        config = (await db.execute(select(DynamicListConfig))).scalar_one()
        return lst, config

    async def test_refresh_materializes_filtered_unwatched_items(self) -> None:
        page = {"results": [
            _movie(1, "Already Seen"),               # watched -> excluded
            _movie(2, "Great Thriller"),
            _movie(3, "Meh Thriller", rating=6.0),   # below min_rating
            _movie(4, "Old Thriller", year=1999),    # before year_from
            _movie(5, "Another Great One"),
            _movie(6, "Third Great One"),            # beyond limit=2
        ], "total_pages": 1}
        async with self.session() as db:
            lst, config = await self._load(db)
            with patch.object(dl.tmdb, "discover_movies", new=AsyncMock(return_value=page)) as discover:
                result = await dl.refresh_dynamic_list(db, lst, config, api_key="k")
            discover.assert_awaited()
            params = discover.await_args.kwargs["discover_params"]
            self.assertEqual(params["with_genres"], "53")
            self.assertEqual(params["vote_average.gte"], 8.0)
            self.assertEqual(params["primary_release_date.gte"], "2010-01-01")
            self.assertEqual(result["item_count"], 2)
            items = (await db.execute(
                select(ListItem).order_by(ListItem.sort_order)
            )).scalars().all()
            titles = []
            for item in items:
                media = (await db.execute(select(Media).where(Media.id == item.media_id))).scalar_one()
                titles.append(media.title)
            self.assertEqual(titles, ["Great Thriller", "Another Great One"])
            self.assertIsNotNone(config.last_refreshed_at)
            self.assertIsNone(config.last_error)

    async def test_refresh_applies_external_rating_post_filter(self) -> None:
        page = {"results": [
            _movie(2, "Passes Both"),
            _movie(3, "IMDb Too Low"),
            _movie(4, "No Ratings Known"),
            _movie(5, "Also Passes"),
            _movie(6, "Beyond Limit"),
        ], "total_pages": 1}
        ratings = {
            2: {"imdb": {"value": 8.1}, "popcornmeter": {"value": 90}},
            3: {"imdb": {"value": 6.0}, "popcornmeter": {"value": 95}},
            4: {},
            5: {"imdb": {"value": 7.0}, "popcornmeter": {"value": 75}},
            6: {"imdb": {"value": 9.0}, "popcornmeter": {"value": 99}},
        }
        async with self.session() as db:
            lst, config = await self._load(db)
            config.filters = dl.DynamicFilters(
                genres=["Thriller"], limit=2,
                min_imdb_rating=7.0, min_rt_audience=75,
            ).model_dump()
            await db.commit()
            with patch.object(dl.tmdb, "discover_movies", new=AsyncMock(return_value=page)), \
                 patch.object(dl.external_ratings, "resolve_api_key", new=AsyncMock(return_value="mdb")), \
                 patch.object(dl.external_ratings, "resolve_omdb_key", new=AsyncMock(return_value="omdb")), \
                 patch.object(dl.external_ratings, "get_ratings_bulk",
                              new=AsyncMock(return_value=ratings)) as bulk:
                result = await dl.refresh_dynamic_list(db, lst, config, api_key="k")
            self.assertEqual(result["item_count"], 2)
            bulk.assert_awaited()
            items = (await db.execute(
                select(ListItem).order_by(ListItem.sort_order)
            )).scalars().all()
            titles = []
            for item in items:
                media = (await db.execute(select(Media).where(Media.id == item.media_id))).scalar_one()
                titles.append(media.title)
            self.assertEqual(titles, ["Passes Both", "Also Passes"])

    async def test_refresh_external_filter_failure_excludes_not_crashes(self) -> None:
        page = {"results": [_movie(2, "Great Thriller")], "total_pages": 1}
        async with self.session() as db:
            lst, config = await self._load(db)
            config.filters = dl.DynamicFilters(
                genres=["Thriller"], limit=2, min_imdb_rating=7.0,
            ).model_dump()
            await db.commit()
            with patch.object(dl.tmdb, "discover_movies", new=AsyncMock(return_value=page)), \
                 patch.object(dl.external_ratings, "resolve_api_key", new=AsyncMock(return_value=None)), \
                 patch.object(dl.external_ratings, "resolve_omdb_key", new=AsyncMock(return_value=None)), \
                 patch.object(dl.external_ratings, "get_ratings_bulk",
                              new=AsyncMock(side_effect=RuntimeError("MDBList down"))):
                result = await dl.refresh_dynamic_list(db, lst, config, api_key="k")
            # Unknown rating -> excluded, but the refresh itself succeeds.
            self.assertEqual(result["item_count"], 0)
            self.assertIsNone(config.last_error)

    async def test_refresh_replaces_stale_items_and_records_error(self) -> None:
        async with self.session() as db:
            lst, config = await self._load(db)
            stale = Media(tmdb_id=99, media_type=MediaType.movie, title="Stale")
            db.add(stale)
            await db.flush()
            db.add(ListItem(list_id=lst.id, media_id=stale.id, sort_order=0))
            await db.commit()
            with patch.object(dl.tmdb, "discover_movies", new=AsyncMock(side_effect=RuntimeError("TMDB down"))):
                with self.assertRaises(RuntimeError):
                    await dl.refresh_dynamic_list(db, lst, config)
            # Previous items survive a failed refresh; error is recorded.
            items = (await db.execute(select(ListItem))).scalars().all()
            self.assertEqual(len(items), 1)
            self.assertIn("TMDB down", config.last_error or "")

    async def test_refresh_due_respects_interval(self) -> None:
        page = {"results": [_movie(2, "Great Thriller")], "total_pages": 1}
        async with self.session() as db:
            _lst, config = await self._load(db)
            config.last_refreshed_at = utcnow() - timedelta(hours=1)  # not due (24h)
            await db.commit()
            with patch.object(dl.tmdb, "discover_movies", new=AsyncMock(return_value=page)) as discover:
                self.assertEqual(await dl.refresh_due_dynamic_lists(db), 0)
                discover.assert_not_awaited()
                config.last_refreshed_at = utcnow() - timedelta(hours=25)  # due
                await db.commit()
                self.assertEqual(await dl.refresh_due_dynamic_lists(db), 1)
                discover.assert_awaited()


class DiscoverParamsTests(unittest.TestCase):
    def test_award_preset_maps_to_verified_keywords(self) -> None:
        f = dl.DynamicFilters(awards=["academy_award_winner"])
        self.assertEqual(f.award_keyword_ids, [353465, 337571])
        self.assertEqual(f.to_discover_params()["with_keywords"], "353465|337571")

    def test_full_movie_params(self) -> None:
        f = dl.DynamicFilters(
            cast_ids=[287, 819], crew_ids=[525], company_ids=[420],
            exclude_keyword_ids=[123], original_language="DE",
            origin_countries=["de", "AT"], watch_provider_ids=[8],
            watch_region="de", watch_monetization_types=["flatrate"],
            runtime_min=60, runtime_max=120, max_votes=5000,
            certification_country="DE", certification_max="FSK 12",
            release_types=[3], sort_by="revenue",
        )
        params = f.to_discover_params()
        self.assertEqual(params["with_cast"], "287,819")
        self.assertEqual(params["with_crew"], "525")
        self.assertEqual(params["with_companies"], "420")
        self.assertEqual(params["without_keywords"], "123")
        self.assertEqual(params["with_original_language"], "de")
        self.assertEqual(params["with_origin_country"], "DE|AT")
        self.assertEqual(params["with_watch_providers"], "8")
        self.assertEqual(params["watch_region"], "DE")
        self.assertEqual(params["with_watch_monetization_types"], "flatrate")
        self.assertEqual(params["with_runtime.gte"], 60)
        self.assertEqual(params["with_runtime.lte"], 120)
        self.assertEqual(params["vote_count.lte"], 5000)
        self.assertEqual(params["certification_country"], "DE")
        self.assertEqual(params["certification.lte"], "FSK 12")
        self.assertEqual(params["with_release_type"], "3")
        self.assertEqual(params["sort_by"], "revenue.desc")

    def test_series_params_and_movie_only_rejection(self) -> None:
        f = dl.DynamicFilters(media_type="series", network_ids=[213],
                              tv_status=[0], tv_type=[4], awards=["emmy_nominee"])
        params = f.to_discover_params()
        self.assertEqual(params["with_networks"], "213")
        self.assertEqual(params["with_status"], "0")
        self.assertEqual(params["with_type"], "4")
        self.assertEqual(params["with_keywords"], "384626")
        with self.assertRaises(ValidationError):
            dl.DynamicFilters(media_type="series", cast_ids=[287])
        with self.assertRaises(ValidationError):
            dl.DynamicFilters(network_ids=[213])

    def test_release_types_scope_release_date_to_today(self) -> None:
        # A future digital release entry must not already match
        # "watchable at home": release_date.lte=today scopes the
        # with_release_type check to entries dated today or earlier.
        f = dl.DynamicFilters(release_types=[4, 5, 6])
        params = f.to_discover_params()
        self.assertEqual(params["with_release_type"], "4|5|6")
        self.assertEqual(params["release_date.lte"], date.today().isoformat())

    def test_release_date_lte_absent_without_release_types(self) -> None:
        params = dl.DynamicFilters().to_discover_params()
        self.assertNotIn("with_release_type", params)
        self.assertNotIn("release_date.lte", params)

    def test_release_date_lte_coexists_with_user_date_bounds(self) -> None:
        f = dl.DynamicFilters(release_types=[4], year_to=2020)
        params = f.to_discover_params()
        self.assertEqual(params["release_date.lte"], date.today().isoformat())
        self.assertEqual(params["primary_release_date.lte"], "2020-12-31")

    def test_watch_providers_require_region(self) -> None:
        with self.assertRaises(ValidationError):
            dl.DynamicFilters(watch_provider_ids=[8])

    def test_invalid_codes_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            dl.DynamicFilters(original_language="german!")
        with self.assertRaises(ValidationError):
            dl.DynamicFilters(origin_countries=["DEU"])


if __name__ == "__main__":
    unittest.main()
