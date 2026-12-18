from __future__ import annotations

"""TMDB trailer and enrichment resolver for the unified MovieBox API.

The catalogue (MovieBox) is headless: `/detail` answers fifteen keys and no
landscape artwork, and its trailer is a native MP4 on `macdn.aoneroom.com` with
no synopsis-level metadata. TMDB is the half that fills in the title page --
trailer, backdrop, cast, director, runtime, similar titles. This module owns
every TMDB call so the API has one place that knows how a MovieBox subject
becomes a TMDB record, and it caches answers by TMDB id so a shelf that opens a
dozen titles makes a dozen upstream calls, not a dozen-per-title.
"""

import asyncio
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

TMDB_BASE = "https://api.themoviedb.org/3"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p"
TMDB_TIMEOUT_S = 8.0

# Cache TTLs. Trailer lookups are cheap to re-run; enrichment answers are large
# (cast lists, similar walls) and worth holding for an hour.
TRAILER_TTL_S = 300
ENRICH_TTL_S = 3600
SEARCH_TTL_S = 600
# Posters rarely change, so hold a resolved poster for six hours.
POSTER_TTL_S = 21600

_client: Optional[httpx.AsyncClient] = None


def _key() -> str:
    """The TMDB v3 API key, read lazily so tests can set the environment."""
    return os.environ.get("TMDB_API_KEY", "").strip()


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(follow_redirects=True, timeout=TMDB_TIMEOUT_S)
    return _client


# ---------------------------------------------------------------------------
# Caches. Keyed by TMDB id where possible; trailer searches are keyed by the
# canonicalised (title, year, type) triple. Entries store `{at, value}` and are
# dropped when they age out, never mutated in place.
# ---------------------------------------------------------------------------

def _expired(at: float, ttl: float) -> bool:
    return time.monotonic() - at > ttl


class _Cache:
    def __init__(self) -> None:
        self._entries: Dict[Tuple[str, ...], Tuple[float, float, Any]] = {}

    def get(self, *key: str) -> Any:
        entry = self._entries.get(key)
        if entry is None:
            return None
        at, ttl, value = entry
        return value if not _expired(at, ttl) else None

    def put(self, value: Any, ttl: float, *key: str) -> None:
        self._entries[key] = (time.monotonic(), ttl, value)


# A short TTL here keeps a re-searched title fresh without hammering TMDB.
search_cache = _Cache()
# Trailer and enrichment caches live per TMDB id.
trailer_cache = _Cache()
enrich_cache = _Cache()
# Posters are keyed by (type, normalised title, year); a miss is cached as "" so
# a shelf of 60 cards makes 60 upstream searches once, not on every request.
poster_cache = _Cache()


# ---------------------------------------------------------------------------
# Normalisation and genre helpers (mirrored from the client's tmdb.ts so the
# two sides agree on what "the same title" means).
# ---------------------------------------------------------------------------

def _norm(value: Optional[str]) -> str:
    text = (value or "").lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return text.strip()


MOVIE_GENRES: Dict[int, str] = {
    28: "Action",
    12: "Adventure",
    16: "Animation",
    35: "Comedy",
    80: "Crime",
    99: "Documentary",
    18: "Drama",
    10751: "Family",
    14: "Fantasy",
    36: "History",
    27: "Horror",
    10402: "Music",
    9648: "Mystery",
    10749: "Romance",
    878: "Sci-Fi",
    10770: "TV Movie",
    53: "Thriller",
    10752: "War",
    37: "Western",
}

TV_GENRES: Dict[int, str] = {
    10759: "Action & Adventure",
    16: "Animation",
    35: "Comedy",
    80: "Crime",
    99: "Documentary",
    18: "Drama",
    10751: "Family",
    10762: "Kids",
    9648: "Mystery",
    10763: "News",
    10764: "Reality",
    10765: "Sci-Fi",
    10766: "Soap",
    10767: "Talk",
    10768: "War",
    37: "Western",
}


def _year_from_date(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    match = re.match(r"\d{4}", value)
    if not match:
        return None
    year = int(match.group(0))
    return year if year else None


def _media_type(item: Dict[str, Any], fallback: str) -> str:
    media = item.get("media_type")
    if media in ("tv", "movie"):
        return media
    return fallback


# ---------------------------------------------------------------------------
# Low-level TMDB requests.
# ---------------------------------------------------------------------------

async def _tmdb_get(
    path: str,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """One GET against TMDB. Raises on transport or non-2xx so callers can
    decide how a failing upstream reads (trailer -> "no trailer", enrich ->
    "no record")."""
    key = _key()
    if not key:
        raise RuntimeError("TMDB_API_KEY is not configured")

    url = f"{TMDB_BASE}{path}"
    query = dict(params or {})
    query["api_key"] = key
    if "language" not in query:
        query["language"] = "en-US"

    try:
        resp = await client().get(url, params=query)
    except Exception as exc:
        raise RuntimeError(f"TMDB request failed: {exc}") from exc

    if resp.status_code != 200:
        raise RuntimeError(f"TMDB answered {resp.status_code} for {path}")
    payload = resp.json()
    if not isinstance(payload, dict):
        raise RuntimeError(f"TMDB answered a non-object body for {path}")
    return payload


# ---------------------------------------------------------------------------
# Trailer resolution.
# ---------------------------------------------------------------------------

def _pick_trailer(videos: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Best official trailer, not merely the first video.

    TMDB lists clips, featurettes, teasers and trailers in arbitrary order. An
    official trailer in English is what a viewer expects; a teaser is an
    acceptable fallback; anything else (a clip, a bloopers reel) is not what a
    trailer button promises."""
    playable = [
        video
        for video in videos
        if video.get("site") == "YouTube"
        and isinstance(video.get("key"), str)
        and video.get("key")
        and video.get("type") in ("Trailer", "Teaser")
    ]
    if not playable:
        return None

    def rank(video: Dict[str, Any], index: int) -> float:
        score = 0.0
        if video.get("type") == "Trailer":
            score -= 4
        if video.get("official"):
            score -= 2
        if video.get("iso_639_1") == "en":
            score -= 1
        return score + index / 100

    ranked = sorted(
        playable,
        key=lambda video: rank(video, playable.index(video)),
    )
    return ranked[0]


async def _fetch_videos(tmdb_id: str, media_type: str) -> List[Dict[str, Any]]:
    payload = await _tmdb_get(
        f"/{media_type}/{tmdb_id}/videos", {"language": "en-US"}
    )
    results = payload.get("results")
    return results if isinstance(results, list) else []


def _best_result(
    results: Any, title: str, year: Optional[str]
) -> Optional[Dict[str, Any]]:
    """The most plausible search result: exact normalised name + year first,
    then any exact name, then the first well-formed result."""
    if not isinstance(results, list) or not results:
        return None

    wanted = _norm(title)
    exact = None
    same_name = None
    for result in results:
        if not isinstance(result, dict) or not isinstance(result.get("id"), int):
            continue
        candidate = _norm(result.get("title") or result.get("name"))
        if candidate == wanted:
            if same_name is None:
                same_name = result
            if not year or _year_from_date(
                result.get("release_date") or result.get("first_air_date")
            ) == int(year):
                exact = result
                break

    if exact is not None:
        return exact
    if same_name is not None:
        return same_name
    for result in results:
        if isinstance(result, dict) and isinstance(result.get("id"), int):
            return result
    return None


async def _search_id(
    title: str, year: Optional[str], media_type: str
) -> Optional[str]:
    """Resolve a title/year/type to a TMDB id, preferring an exact match.

    The catalogue decorates titles freely -- `"Black Clover [English]"`,
    `"Boys Over Flowers (2022)"` -- so the search term is normalised before
    matching. Returns None when TMDB has nothing plausible."""
    key = _norm(title)
    if not key:
        return None

    cached = search_cache.get("search", media_type, key, year or "")
    if cached is not None:
        return cached

    query = {"query": title, "language": "en-US"}
    if year:
        query["year" if media_type == "movie" else "first_air_date_year"] = year

    try:
        payload = await _tmdb_get(f"/search/{media_type}", query)
    except RuntimeError:
        return None

    chosen = _best_result(payload.get("results"), title, year)
    if chosen is None:
        return None
    chosen_id = str(chosen["id"])
    search_cache.put(chosen_id, SEARCH_TTL_S, "search", media_type, key, year or "")
    return chosen_id


_BRACKET_TAG = re.compile(r"\s*[\[(][^\])]*[\])]")
_SEASON_SUFFIX = re.compile(r"\s+(?:s\d{1,2}|season\s+\d{1,2})\s*$", re.I)


def _title_variants(title: str) -> List[str]:
    """Search variants for a catalogue title: the raw string, then one with
    bracketed language/quality tags and trailing season markers removed
    (`"Maxton Hall [English]"`, `"Maxton Hall S3"` -> `"Maxton Hall"`)."""
    variants = [title]
    cleaned = _BRACKET_TAG.sub("", title)
    cleaned = _SEASON_SUFFIX.sub("", cleaned).strip()
    if cleaned and cleaned != title:
        variants.append(cleaned)
    return variants


async def poster_by_title(
    title: str, year: Optional[str], media_type: str
) -> Optional[str]:
    """A TMDB poster URL for a title/year/type, resolved with a single search
    call (the search result already carries `poster_path`) and cached.

    Returns None when TMDB has nothing plausible or the match has no poster; a
    miss is cached so a repeated catalogue build does not re-search it."""
    key = _norm(title)
    if not key:
        return None

    cached = poster_cache.get("poster", media_type, key, year or "")
    if cached is not None:
        return cached or None

    url = None
    for candidate in _title_variants(title):
        query = {"query": candidate, "language": "en-US"}
        if year:
            query["year" if media_type == "movie" else "first_air_date_year"] = year

        try:
            payload = await _tmdb_get(f"/search/{media_type}", query)
        except RuntimeError:
            return None

        chosen = _best_result(payload.get("results"), candidate, year)
        path = chosen.get("poster_path") if chosen else None
        if path:
            url = f"{TMDB_IMAGE_BASE}/w500{path}"
            break

    poster_cache.put(url or "", POSTER_TTL_S, "poster", media_type, key, year or "")
    return url


def _trailer_payload(video: Dict[str, Any]) -> Dict[str, Any]:
    key = video.get("key", "")
    return {
        "provider": "youtube",
        "id": key,
        "title": (video.get("name") or "Official trailer").strip(),
        "embed_url": f"https://www.youtube-nocookie.com/embed/{key}",
        "thumb_url": f"https://i.ytimg.com/vi/{key}/hqdefault.jpg",
    }


async def trailer_by_id(
    tmdb_id: str, media_type: str
) -> Optional[Dict[str, Any]]:
    """The official trailer for a known TMDB id, or None when nothing playable
    exists. Cached per (id, type)."""
    cache_key = ("trailer", media_type, tmdb_id)
    cached = trailer_cache.get(*cache_key)
    if cached is not None:
        return cached

    try:
        videos = await _fetch_videos(tmdb_id, media_type)
    except RuntimeError:
        return None

    chosen = _pick_trailer(videos)
    payload = _trailer_payload(chosen) if chosen else None
    trailer_cache.put(payload, TRAILER_TTL_S, *cache_key)
    return payload


async def trailer_by_title(
    title: str, year: Optional[str], media_type: str
) -> Optional[Dict[str, Any]]:
    """The official trailer for a title/year/type, resolved through TMDB search.
    Returns None when the title cannot be found or has no playable trailer."""
    tmdb_id = await _search_id(title, year, media_type)
    if not tmdb_id:
        return None
    return await trailer_by_id(tmdb_id, media_type)


# ---------------------------------------------------------------------------
# Enrichment resolution.
# ---------------------------------------------------------------------------

def _similar_seeds(similar: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seeds: List[Dict[str, Any]] = []
    for item in similar[:12]:
        if not isinstance(item, dict) or not isinstance(item.get("id"), int):
            continue
        media_type = _media_type(item, "movie")
        seeds.append(
            {
                "tmdb_id": str(item["id"]),
                "title": (item.get("title") or item.get("name") or "").strip(),
                "year": _year_from_date(
                    item.get("release_date") or item.get("first_air_date")
                ),
                "media_type": media_type,
                "poster_url": (
                    f"{TMDB_IMAGE_BASE}/w500{item['poster_path']}"
                    if item.get("poster_path")
                    else None
                ),
                "backdrop_url": (
                    f"{TMDB_IMAGE_BASE}/original{item['backdrop_path']}"
                    if item.get("backdrop_path")
                    else None
                ),
                "vote_average": (
                    float(item["vote_average"])
                    if isinstance(item.get("vote_average"), (int, float))
                    else None
                ),
            }
        )
    return seeds


async def enrich_by_id(
    tmdb_id: str, media_type: str
) -> Optional[Dict[str, Any]]:
    """The full TMDB record for a known id: backdrop, overview, cast, director,
    runtime, similar titles. None when TMDB has no such title.

    The answer is keyed to the frontend's `EnrichmentRecord` so a page can be
    painted entirely from this one call (plus the catalogue's own native
    trailer)."""
    cache_key = ("enrich", media_type, tmdb_id)
    cached = enrich_cache.get(*cache_key)
    if cached is not None:
        return cached

    try:
        payload = await _tmdb_get(
            f"/{media_type}/{tmdb_id}",
            {"append_to_response": "credits,similar"},
        )
    except RuntimeError:
        return None

    title = (payload.get("title") or payload.get("name") or "").strip()
    if not title:
        return None

    credits = payload.get("credits")
    cast_list = credits.get("cast") if isinstance(credits, dict) else None
    crew_list = credits.get("crew") if isinstance(credits, dict) else None

    cast = [
        member.get("name")
        for member in (cast_list or [])
        if isinstance(member, dict) and member.get("name")
    ][:20]

    director = None
    for member in (crew_list or []):
        if isinstance(member, dict) and member.get("job") == "Director":
            director = member.get("name")
            break

    genres = [
        genre.get("name")
        for genre in (payload.get("genres") or [])
        if isinstance(genre, dict) and genre.get("name")
    ]
    if not genres:
        ids = payload.get("genre_ids")
        table = TV_GENRES if media_type == "tv" else MOVIE_GENRES
        genres = [
            table[genre_id]
            for genre_id in (ids or [])
            if genre_id in table
        ]

    similar = payload.get("similar")
    similar_list = similar.get("results") if isinstance(similar, dict) else None
    date = payload.get("release_date") or payload.get("first_air_date")

    record: Dict[str, Any] = {
        "tmdb_id": str(payload.get("id", tmdb_id)),
        "title": title,
        "year": _year_from_date(date),
        "media_type": media_type,
        "poster_url": (
            f"{TMDB_IMAGE_BASE}/w500{payload['poster_path']}"
            if payload.get("poster_path")
            else None
        ),
        "backdrop_url": (
            f"{TMDB_IMAGE_BASE}/original{payload['backdrop_path']}"
            if payload.get("backdrop_path")
            else None
        ),
        "overview": (payload.get("overview") or "").strip() or None,
        "vote_average": (
            float(payload["vote_average"])
            if isinstance(payload.get("vote_average"), (int, float))
            else None
        ),
        "runtime": (
            int(payload["runtime"])
            if isinstance(payload.get("runtime"), (int, float)) and payload["runtime"] > 0
            else None
        ),
        "director": director,
        "cast": cast,
        "country": (payload.get("origin_country") or [None])[0] or None,
        "language": (payload.get("original_language") or "").strip() or None,
        "imdb_id": (payload.get("imdb_id") or "").strip() or None,
        "trailer": None,
        "native_trailer": None,
        "similar": _similar_seeds(similar_list or []),
    }

    # The trailer is cheap to attach here and saves the frontend a second call.
    record["trailer"] = await trailer_by_id(str(payload.get("id", tmdb_id)), media_type)

    enrich_cache.put(record, ENRICH_TTL_S, *cache_key)
    return record


async def enrich_by_title(
    title: str, year: Optional[str], media_type: str
) -> Optional[Dict[str, Any]]:
    tmdb_id = await _search_id(title, year, media_type)
    if not tmdb_id:
        return None
    return await enrich_by_id(tmdb_id, media_type)


# ---------------------------------------------------------------------------
# Discovery: TMDB feeds — trending, discover-with-filters, multi-search.
# These power the mobile app's home hero/shelves and the Explore filters.
# ---------------------------------------------------------------------------

DISCOVER_TTL_S = 1800
discover_cache = _Cache()

_SORTS = ("trending", "popular", "top_rated", "new")


def _card(item: Any, fallback_type: str = "movie") -> Optional[Dict[str, Any]]:
    """One list result as a card: id, type, title, artwork, year, rating."""
    if not isinstance(item, dict) or not isinstance(item.get("id"), int):
        return None
    title = (item.get("title") or item.get("name") or "").strip()
    if not title:
        return None
    media_type = _media_type(item, fallback_type)
    rating = item.get("vote_average")
    return {
        "tmdb_id": str(item["id"]),
        "media_type": media_type,
        "name": title,
        "title": title,
        "poster_url": (
            f"{TMDB_IMAGE_BASE}/w500{item['poster_path']}"
            if item.get("poster_path")
            else None
        ),
        "backdrop_url": (
            f"{TMDB_IMAGE_BASE}/w780{item['backdrop_path']}"
            if item.get("backdrop_path")
            else None
        ),
        "year": _year_from_date(
            item.get("release_date") or item.get("first_air_date")
        ),
        "rating": (
            round(float(rating), 1)
            if isinstance(rating, (int, float)) and rating
            else None
        ),
        "overview": (item.get("overview") or "").strip() or None,
    }


def _page(items: List[Dict[str, Any]], payload: Dict[str, Any], page: int) -> Dict[str, Any]:
    total = payload.get("total_results")
    if not isinstance(total, int) or total < len(items):
        total = len(items)
    return {"items": items, "total": total, "page": page}


async def _list(
    path: str,
    params: Dict[str, Any],
    cache_key: Tuple[str, ...],
    fallback_type: str,
    page: int,
) -> Optional[Dict[str, Any]]:
    cached = discover_cache.get("list", *cache_key)
    if cached is not None:
        return cached
    try:
        payload = await _tmdb_get(path, params)
    except RuntimeError:
        return None
    results = payload.get("results")
    results = results if isinstance(results, list) else []
    items = [card for card in (_card(item, fallback_type) for item in results) if card]
    out = _page(items, payload, page)
    discover_cache.put(out, DISCOVER_TTL_S, "list", *cache_key)
    return out


async def discover_trending(
    media_type: str = "all", page: int = 1
) -> Optional[Dict[str, Any]]:
    mt = media_type if media_type in ("movie", "tv", "all") else "all"
    fallback = "movie" if mt == "all" else mt
    return await _list(
        f"/trending/{mt}/week",
        {"page": page},
        ("trending", mt, str(page)),
        fallback,
        page,
    )


async def discover_catalog(
    media_type: str = "movie",
    sort: str = "trending",
    genre: str = "",
    year: str = "",
    page: int = 1,
) -> Optional[Dict[str, Any]]:
    """A filtered TMDB feed: type (movie/tv), sort (trending/popular/
    top_rated/new), optional genre id and release year."""
    mt = "tv" if media_type == "tv" else "movie"
    sort_key = sort if sort in _SORTS else "trending"
    genre_clean = genre.strip() if genre and genre.strip().isdigit() else ""
    year_clean = (
        year.strip() if year and re.fullmatch(r"(19|20)\d{2}", year.strip()) else ""
    )
    page = max(1, min(int(page or 1), 50))

    if sort_key == "trending" and not genre_clean and not year_clean:
        return await discover_trending(mt, page)

    params: Dict[str, Any] = {"page": page, "include_adult": "false"}
    if genre_clean:
        params["with_genres"] = genre_clean
    if year_clean:
        params[
            "primary_release_year" if mt == "movie" else "first_air_date_year"
        ] = year_clean

    if sort_key in ("trending", "popular"):
        params["sort_by"] = "popularity.desc"
    elif sort_key == "top_rated":
        params["sort_by"] = "vote_average.desc"
        params["vote_count.gte"] = 200
    elif sort_key == "new":
        today = time.strftime("%Y-%m-%d")
        if mt == "movie":
            params["sort_by"] = "primary_release_date.desc"
            params["primary_release_date.lte"] = today
        else:
            params["sort_by"] = "first_air_date.desc"
            params["first_air_date.lte"] = today
        params["vote_count.gte"] = 10

    key = ("catalog", mt, sort_key, genre_clean, year_clean, str(page))
    return await _list(f"/discover/{mt}", params, key, mt, page)


async def discover_search(query: str, page: int = 1) -> Optional[Dict[str, Any]]:
    """Movies and shows matching a free-text query (TMDB multi-search)."""
    q = (query or "").strip()
    if not q:
        return {"items": [], "total": 0, "page": 1}
    page = max(1, min(int(page or 1), 50))
    cache_key = ("search", _norm(q), str(page))
    cached = discover_cache.get("list", *cache_key)
    if cached is not None:
        return cached
    try:
        payload = await _tmdb_get(
            "/search/multi", {"query": q, "page": page, "include_adult": "false"}
        )
    except RuntimeError:
        return None
    results = payload.get("results")
    results = results if isinstance(results, list) else []
    items = [
        card
        for card in (
            _card(item, item.get("media_type") or "movie")
            for item in results
            if isinstance(item, dict) and item.get("media_type") in ("movie", "tv")
        )
        if card
    ]
    out = _page(items, payload, page)
    discover_cache.put(out, DISCOVER_TTL_S, "list", *cache_key)
    return out


def discover_genres(media_type: str = "movie") -> List[Dict[str, Any]]:
    table = TV_GENRES if media_type == "tv" else MOVIE_GENRES
    return [{"id": genre_id, "name": name} for genre_id, name in table.items()]


async def discover_home() -> Optional[Dict[str, Any]]:
    """The home page: a hero wall (trending) plus TMDB-fed shelves."""
    cached = discover_cache.get("home")
    if cached is not None:
        return cached
    results = await asyncio.gather(
        discover_trending("all"),
        discover_trending("movie"),
        discover_trending("tv"),
        discover_catalog("movie", "popular"),
        discover_catalog("movie", "top_rated"),
        discover_catalog("tv", "popular"),
        discover_catalog("tv", "top_rated"),
        discover_catalog("movie", "new"),
        return_exceptions=True,
    )
    trending, trend_m, trend_tv, pop_m, top_m, pop_tv, top_tv, new_m = [
        r if isinstance(r, dict) else None for r in results
    ]
    if not any([trending, trend_m, trend_tv, pop_m, top_m, pop_tv, top_tv, new_m]):
        return None

    hero: List[Dict[str, Any]] = []
    if trending:
        hero = [
            item
            for item in trending.get("items", [])
            if item.get("backdrop_url") and item.get("overview")
        ][:8]
        if not hero:
            hero = trending.get("items", [])[:8]

    shelves = [
        ("Trending Movies", trend_m),
        ("Trending TV Shows", trend_tv),
        ("Popular Movies", pop_m),
        ("Top Rated Movies", top_m),
        ("Popular TV Shows", pop_tv),
        ("Top Rated TV Shows", top_tv),
        ("New Releases", new_m),
    ]
    sections = [
        {
            "section": name,
            "count": len(page.get("items", [])),
            "items": page.get("items", []),
        }
        for name, page in shelves
        if page and page.get("items")
    ]
    payload = {"status": "success", "hero": hero, "sections": sections}
    discover_cache.put(payload, DISCOVER_TTL_S, "home")
    return payload
