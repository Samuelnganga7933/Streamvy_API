"""Unit tests for the unified Streamvy API's pure helpers.

Covers normalisation, trailer ranking, search-cache roundtrip, similar-seed
mapping and cache expiry. Deterministic, no live upstream, runnable with
`python tests/test_tmdb.py` (no pytest dependency in the Workers venv).
"""

from __future__ import annotations

import asyncio
import os
import time

import tmdb


def _set_key() -> None:
    os.environ["TMDB_API_KEY"] = "test-key"


# ---------------------------------------------------------------------------
# Normalisation.
# ---------------------------------------------------------------------------

def test_norm_strips_punctuation_and_case() -> None:
    assert tmdb._norm("  Black Clover [English]  ") == "black clover english"
    assert tmdb._norm("Boys Over Flowers (2022)") == "boys over flowers 2022"
    assert tmdb._norm("The.Dark.Knight") == "the dark knight"


def test_year_from_date() -> None:
    assert tmdb._year_from_date("1999-10-15") == 1999
    assert tmdb._year_from_date("") is None
    assert tmdb._year_from_date(None) is None


# ---------------------------------------------------------------------------
# Trailer ranking.
# ---------------------------------------------------------------------------

def test_pick_trailer_prefers_official_english_trailer() -> None:
    videos = [
        {"site": "YouTube", "key": "clip", "type": "Clip", "name": "A clip"},
        {"site": "YouTube", "key": "teaser", "type": "Teaser", "iso_639_1": "en"},
        {"site": "YouTube", "key": "official", "type": "Trailer", "official": True, "iso_639_1": "en"},
        {"site": "YouTube", "key": "trailer", "type": "Trailer", "iso_639_1": "en"},
    ]
    picked = tmdb._pick_trailer(videos)
    assert picked["key"] == "official"


def test_pick_trailer_drops_non_playable_sites() -> None:
    videos = [
        {"site": "Vimeo", "key": "v", "type": "Trailer"},
        {"site": "YouTube", "key": "", "type": "Trailer"},
        {"site": "YouTube", "key": "k", "type": "Clip"},
    ]
    assert tmdb._pick_trailer(videos) is None


def test_trailer_payload_shape() -> None:
    payload = tmdb._trailer_payload(
        {"key": "abc", "name": "Official Trailer"}
    )
    assert payload["provider"] == "youtube"
    assert payload["id"] == "abc"
    assert payload["embed_url"] == "https://www.youtube-nocookie.com/embed/abc"
    assert payload["thumb_url"] == "https://i.ytimg.com/vi/abc/hqdefault.jpg"


# ---------------------------------------------------------------------------
# Search cache roundtrip.
# ---------------------------------------------------------------------------

def test_search_cache_roundtrip() -> None:
    _set_key()
    cache = tmdb._Cache()
    cache.put("42", tmdb.SEARCH_TTL_S, "search", "movie", "fight club", "1999")
    assert cache.get("search", "movie", "fight club", "1999") == "42"
    assert cache.get("search", "movie", "fight club", "2000") is None


# ---------------------------------------------------------------------------
# Enrichment mapping.
# ---------------------------------------------------------------------------

def test_similar_seeds_map_and_skip_invalid() -> None:
    seeds = tmdb._similar_seeds(
        [
            {"id": 1, "title": "A", "poster_path": "/p.jpg", "backdrop_path": "/b.jpg",
             "vote_average": 8.1, "release_date": "2000-01-01"},
            {"id": 2, "name": "B", "poster_path": None, "backdrop_path": None,
             "first_air_date": "2005-01-01"},
            {"id": "not-a-number", "title": "C"},
        ]
    )
    assert [seed["tmdb_id"] for seed in seeds] == ["1", "2"]
    assert seeds[0]["media_type"] == "movie"
    assert seeds[0]["year"] == 2000
    assert seeds[0]["poster_url"].startswith("https://image.tmdb.org/t/p/w500/")
    assert seeds[0]["vote_average"] == 8.1


# ---------------------------------------------------------------------------
# Cache TTL semantics.
# ---------------------------------------------------------------------------

def test_cache_expires() -> None:
    cache = tmdb._Cache()
    cache.put("x", 0.001, "n")  # 1ms TTL
    time.sleep(0.01)
    assert cache.get("n") is None


# ---------------------------------------------------------------------------
# Async helpers (offline, no live upstream).
# ---------------------------------------------------------------------------

async def test_trailer_by_id_no_key_returns_none() -> None:
    os.environ.pop("TMDB_API_KEY", None)
    assert await tmdb.trailer_by_id("550", "movie") is None


async def test_trailer_by_title_no_key_returns_none() -> None:
    os.environ.pop("TMDB_API_KEY", None)
    assert await tmdb.trailer_by_title("Fight Club", "1999", "movie") is None


def _main() -> None:
    tests = [
        (name, fn)
        for name, fn in sorted(globals().items())
        if name.startswith("test_") and callable(fn)
    ]
    failed = 0
    for name, fn in tests:
        try:
            if asyncio.iscoroutinefunction(fn):
                asyncio.run(fn())
            else:
                fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001 - test runner
            failed += 1
            print(f"FAIL {name}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    _main()
