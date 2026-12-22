import asyncio
import os
import unittest
from datetime import timedelta
from core.timeutil import utcnow
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core import external_ratings as er

MDBLIST_ITEM = {
    "ratings": [
        {"source": "imdb", "value": 8.3, "votes": 1052000},
        {"source": "tomatoes", "value": 97, "votes": 89, "url": "/m/good_will_hunting"},
        {"source": "popcorn", "value": 94, "votes": 15833, "url": "/m/good_will_hunting"},
        {"source": "metacritic", "value": None},
        {"source": "letterboxd", "value": 4.1},
    ]
}


class ParseTests(unittest.TestCase):
    def test_maps_sources_and_skips_missing_values(self) -> None:
        out = er.parse(MDBLIST_ITEM)
        self.assertEqual(out["imdb"], {"value": 8.3, "votes": 1052000, "url": None})
        self.assertEqual(out["popcornmeter"]["value"], 94.0)
        self.assertEqual(out["tomatometer"]["url"], "https://www.rottentomatoes.com/m/good_will_hunting")
        self.assertEqual(out["letterboxd"]["votes"], None)
        self.assertNotIn("metacritic", out)
        self.assertNotIn("trakt", out)

    def test_popcornmeter_accepts_legacy_source_name(self) -> None:
        out = er.parse({"ratings": [{"source": "tomatoesaudience", "value": "71"}]})
        self.assertEqual(out["popcornmeter"]["value"], 71.0)

    def test_garbage_is_empty(self) -> None:
        self.assertEqual(er.parse(None), {})
        self.assertEqual(er.parse({"ratings": [{"source": "imdb", "value": "n/a"}]}), {})


def _row(age: timedelta, ratings: dict) -> SimpleNamespace:
    return SimpleNamespace(ratings=ratings, fetched_at=utcnow() - age)


class GetRatingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        er._paused_until = 0.0
        er._inflight.clear()

    async def test_fresh_row_is_served_without_fetching(self) -> None:
        fetch = AsyncMock()
        with patch.object(er, "_load", AsyncMock(return_value=_row(timedelta(hours=1), {"imdb": {"value": 7.0}}))), \
             patch.object(er, "_fetch_and_store", fetch):
            out = await er.get_ratings(None, "key", "movie", 1)
        self.assertEqual(out["imdb"]["value"], 7.0)
        fetch.assert_not_called()

    async def test_stale_row_is_refreshed(self) -> None:
        with patch.object(er, "_load", AsyncMock(return_value=_row(timedelta(days=2), {"imdb": {"value": 7.0}}))), \
             patch.object(er, "_fetch_and_store", AsyncMock(return_value={"imdb": {"value": 7.4}})):
            out = await er.get_ratings(None, "key", "movie", 1)
        self.assertEqual(out["imdb"]["value"], 7.4)

    async def test_slow_mdblist_returns_old_values_after_timeout(self) -> None:
        async def slow(*_args, **_kwargs):
            await asyncio.sleep(1)
            return {"imdb": {"value": 9.9}}
        with patch.object(er, "FETCH_WAIT_SECONDS", 0.05), \
             patch.object(er, "_load", AsyncMock(return_value=_row(timedelta(days=2), {"imdb": {"value": 7.0}}))), \
             patch.object(er, "_fetch_and_store", side_effect=slow):
            out = await er.get_ratings(None, "key", "movie", 1)
            self.assertEqual(out["imdb"]["value"], 7.0)
            await asyncio.sleep(1.1)  # background fetch finishes and is dropped from _inflight
        self.assertEqual(er._inflight, {})

    async def test_concurrent_requests_share_one_fetch(self) -> None:
        calls = 0

        async def fetch(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return {"popcornmeter": {"value": 94.0}}
        with patch.object(er, "_load", AsyncMock(return_value=None)), \
             patch.object(er, "_fetch_and_store", side_effect=fetch):
            results = await asyncio.gather(*[er.get_ratings(None, "key", "show", 5) for _ in range(5)])
        self.assertEqual(calls, 1)
        self.assertTrue(all(r["popcornmeter"]["value"] == 94.0 for r in results))

    async def test_no_key_or_paused_never_fetches(self) -> None:
        fetch = AsyncMock()
        with patch.object(er, "_load", AsyncMock(return_value=None)), patch.object(er, "_fetch_and_store", fetch):
            self.assertEqual(await er.get_ratings(None, None, "movie", 1), {})
            er._paused_until = float("inf")
            self.assertEqual(await er.get_ratings(None, "key", "movie", 1), {})
        fetch.assert_not_called()


class CachedMapTests(unittest.IsolatedAsyncioTestCase):
    async def test_splits_values_stale_and_missing(self) -> None:
        now = utcnow()
        rows = [
            ("movie", 1, {"popcornmeter": {"value": 94.0}}, now),
            ("show", 2, {"imdb": {"value": 8.0}}, now),            # no popcornmeter -> missing
            ("movie", 3, {"popcornmeter": {"value": 50.0}}, now - timedelta(days=2)),  # stale
        ]
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: rows)))
        values, stale, missing = await er.cached_map(db, "popcornmeter")
        self.assertEqual(values, {"m1": 94.0, "m3": 50.0})
        self.assertEqual(stale, ["m3"])
        self.assertEqual(missing, ["s2"])



class UrlValidationTests(unittest.TestCase):
    def test_valid_links_are_kept(self) -> None:
        self.assertEqual(er._url("imdb", "https://www.imdb.com/title/tt0119217/"), "https://www.imdb.com/title/tt0119217/")
        self.assertEqual(er._url("letterboxd", "https://boxd.it/abc"), "https://boxd.it/abc")
        self.assertEqual(er._url("metacritic", "https://www.metacritic.com/movie/x"), "https://www.metacritic.com/movie/x")
        self.assertEqual(er._url("trakt", "https://trakt.tv/movies/x"), "https://trakt.tv/movies/x")
        self.assertEqual(er._url("tomatometer", "https://www.rottentomatoes.com/m/x"), "https://www.rottentomatoes.com/m/x")
        self.assertEqual(er._url("popcornmeter", "/m/x"), "https://www.rottentomatoes.com/m/x")

    def test_malicious_urls_are_rejected(self) -> None:
        bad = [
            "https://evil.example/phish",
            "https://imdb.com.evil.example/x",
            "https://evilimdb.com/x",
            "https://www.imdb.com@evil.example/x",
            "https://user:pw@www.imdb.com/x",
            "https://www.imdb.com:8443/x",
            "http://www.imdb.com/x",
            "javascript:alert(1)",
            "//evil.example/x",
            "https://www.imdb.com\\@evil.example/x",
            "https://www.imdb.com/x y",
            " https://www.imdb.com/x",
            "https://[::1/x",
            "",
            None,
            42,
        ]
        for raw in bad:
            self.assertIsNone(er._url("imdb", raw), raw)

    def test_cross_source_and_relative_paths_rejected(self) -> None:
        self.assertIsNone(er._url("imdb", "https://www.metacritic.com/x"))
        self.assertIsNone(er._url("imdb", "/title/tt1"))
        self.assertIsNone(er._url("tomatometer", "//evil.example/m/x"))
        self.assertIsNone(er._url("tomatometer", "https://evil.example/m/x"))

    def test_parse_drops_malicious_url_but_keeps_value(self) -> None:
        out = er.parse({"ratings": [{"source": "imdb", "value": 8, "url": "https://evil.example/x"}]})
        self.assertEqual(out["imdb"], {"value": 8.0, "votes": None, "url": None})

    def test_cached_urls_are_revalidated_on_output(self) -> None:
        cached = {
            "imdb": {"value": 8.0, "url": "https://evil.example/x"},
            "metacritic": {"value": 70, "url": "https://www.metacritic.com/movie/x"},
            "bogus": {"value": 1, "url": "https://evil.example"},
        }
        out = er.sanitize(cached)
        self.assertIsNone(out["imdb"]["url"])
        self.assertEqual(out["imdb"]["value"], 8.0)
        self.assertEqual(out["metacritic"]["url"], "https://www.metacritic.com/movie/x")
        self.assertNotIn("bogus", out)
        self.assertEqual(er.sanitize(None), {})


class CachedUrlServedTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_ratings_sanitizes_fresh_cache(self) -> None:
        row = _row(timedelta(hours=1), {"imdb": {"value": 8.0, "url": "https://evil.example/x"}})
        with patch.object(er, "_load", AsyncMock(return_value=row)):
            out = await er.get_ratings(None, "key", "movie", 1)
        self.assertIsNone(out["imdb"]["url"])


if __name__ == "__main__":
    unittest.main()


class NormalizeSourcesTests(unittest.TestCase):
    def test_legacy_single_source(self):
        self.assertEqual(er.normalize_sources(None, "tmdb", False), ["tmdb"])
        self.assertEqual(er.normalize_sources(None, "imdb", False), ["imdb"])
        self.assertEqual(er.normalize_sources(None, "imdb", True), ["tmdb", "imdb"])
        self.assertEqual(er.normalize_sources(None, None, False), ["tmdb"])
        self.assertEqual(er.normalize_sources(None, "bogus", True), ["tmdb"])

    def test_multi_select_ordered_deduped(self):
        self.assertEqual(
            er.normalize_sources(["popcornmeter", "tmdb", "imdb", "imdb", "bogus"]),
            ["tmdb", "imdb", "popcornmeter"],
        )
        self.assertEqual(er.normalize_sources([]), [])


class ParseOmdbTests(unittest.TestCase):
    def test_imdb_rt_critics_metacritic_no_audience(self):
        out = er.parse_omdb({
            "Response": "True", "imdbID": "tt0111161", "imdbRating": "9.3",
            "imdbVotes": "2,900,000", "Metascore": "82",
            "Ratings": [
                {"Source": "Internet Movie Database", "Value": "9.3/10"},
                {"Source": "Rotten Tomatoes", "Value": "91%"},
                {"Source": "Metacritic", "Value": "82/100"},
            ],
        })
        self.assertEqual(out["imdb"]["value"], 9.3)
        self.assertEqual(out["imdb"]["votes"], 2900000)
        self.assertEqual(out["imdb"]["url"], "https://www.imdb.com/title/tt0111161/")
        self.assertEqual(out["tomatometer"]["value"], 91.0)
        self.assertEqual(out["metacritic"]["value"], 82.0)
        self.assertNotIn("popcornmeter", out)  # OMDb has no audience score

    def test_not_found_and_na(self):
        self.assertEqual(er.parse_omdb({"Response": "False", "Error": "Movie not found!"}), {})
        self.assertEqual(er.parse_omdb({"Response": "True", "imdbRating": "N/A", "Ratings": []}), {})


class ServiceStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        er._paused_until = 0.0
        er._service_status.clear()
        er._inflight.clear()

    def tearDown(self) -> None:
        er._paused_until = 0.0
        er._service_status.clear()

    def test_ok_by_default(self) -> None:
        status = {s["service"]: s for s in er.service_status()}
        self.assertEqual(status["mdblist"]["state"], "ok")
        self.assertEqual(status["omdb"]["state"], "ok")
        self.assertIsNone(status["mdblist"]["reason"])
        self.assertIsNone(status["mdblist"]["paused_until"])

    def test_pause_records_reason_and_wall_clock(self) -> None:
        er._pause("mdblist", "daily_limit", 3600)
        entry = {s["service"]: s for s in er.service_status()}["mdblist"]
        self.assertEqual(entry["state"], "paused")
        self.assertEqual(entry["label"], "MDBList")
        self.assertEqual(entry["reason"], "daily_limit")
        self.assertTrue(entry["paused_until"].endswith("Z"))
        self.assertTrue(entry["last_occurrence"].endswith("Z"))
        # Global gate still applies exactly as before.
        self.assertGreater(er._paused_until, 0)

    def test_expired_pause_reports_ok_but_keeps_last_occurrence(self) -> None:
        er._pause("omdb", "rate_limited", -1)  # already expired
        entry = {s["service"]: s for s in er.service_status()}["omdb"]
        self.assertEqual(entry["state"], "ok")
        self.assertEqual(entry["reason"], "rate_limited")
        self.assertIsNotNone(entry["last_occurrence"])

    async def test_mdblist_daily_limit_sets_status(self) -> None:
        from core import mdblist as mdblist_client
        with patch.object(mdblist_client, "_request_json",
                          AsyncMock(side_effect=mdblist_client.MDBListDailyLimitError("daily"))):
            out = await er._fetch_and_store("key", "movie", 1)
        self.assertIsNone(out)
        entry = {s["service"]: s for s in er.service_status()}["mdblist"]
        self.assertEqual((entry["state"], entry["reason"]), ("paused", "daily_limit"))

    async def test_mdblist_429_sets_rate_limited(self) -> None:
        from core import mdblist as mdblist_client
        with patch.object(mdblist_client, "_request_json",
                          AsyncMock(side_effect=mdblist_client.MDBListAPIError("failed (429)"))):
            out = await er._fetch_and_store("key", "movie", 1)
        self.assertIsNone(out)
        entry = {s["service"]: s for s in er.service_status()}["mdblist"]
        self.assertEqual((entry["state"], entry["reason"]), ("paused", "rate_limited"))

    async def test_omdb_invalid_key_sets_status(self) -> None:
        import httpx
        transport = httpx.MockTransport(lambda request: httpx.Response(401, json={"Error": "Invalid API key!"}))
        real_client = httpx.AsyncClient
        with patch("core.tmdb.get_external_ids", AsyncMock(return_value={"imdb_id": "tt0111161"})), \
             patch.object(httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw)):
            out = await er._fetch_omdb("bad-key", None, "movie", 1)
        self.assertIsNone(out)
        entry = {s["service"]: s for s in er.service_status()}["omdb"]
        self.assertEqual((entry["state"], entry["reason"]), ("paused", "invalid_key"))

    async def test_status_endpoint_shape(self) -> None:
        from routers.external_ratings import get_ratings_status
        er._pause("omdb", "daily_limit", 3600)
        out = await get_ratings_status(current_user=SimpleNamespace(id=1))
        services = {s["service"]: s for s in out["services"]}
        self.assertEqual(services["omdb"]["state"], "paused")
        self.assertEqual(services["mdblist"]["state"], "ok")
