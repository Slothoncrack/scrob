import os
import unittest
from datetime import timedelta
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
            kwargs = discover.await_args.kwargs
            self.assertEqual(kwargs["genre_ids"], [53])
            self.assertEqual(kwargs["min_rating"], 8.0)
            self.assertEqual(kwargs["year_from"], 2010)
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


if __name__ == "__main__":
    unittest.main()
