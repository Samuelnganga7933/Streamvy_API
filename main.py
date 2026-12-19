from __future__ import annotations
import os
import re
import json
import time
import httpx
import asyncio
from typing import Any, Dict, Optional
from urllib.parse import quote, urlsplit
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse

import tmdb as tmdb_resolver


def _load_dotenv() -> None:
    """Populate os.environ from the repo's `.env` when a key is missing, so
    `uvicorn main:app` finds TMDB_API_KEY without a shell export."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key, value = key.strip(), value.strip().strip('"').strip("'")
                if key and value and not os.environ.get(key):
                    os.environ[key] = value
    except OSError:
        pass


_load_dotenv()

# The media CDN fingerprints the TLS client, not just the headers: from a data
# centre IP a plain `httpx` request with a browser User-Agent is answered 426,
# while the same headers through curl_cffi's Chrome impersonation get the file.
# `curl_cffi` is a dependency of the docker deployment; fall back to httpx so a
# Worker/local install without it still serves.
try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession
except Exception:  # pragma: no cover - exercised only when the wheel is absent
    CurlAsyncSession = None

# Python Workers ship a fetch() bridge; the HTTP clients' data-centre egress
# gets 429 from MovieBox, while the Worker fetch gets through.
try:
    from workers import fetch as _worker_fetch
except Exception:  # local uvicorn / docker: no Workers runtime
    _worker_fetch = None

app = FastAPI(
    title="MovieBox API Pro",
    description="Full Pure REST API for moviebox.ph — Zero Scraping",
    version="3.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_URL = "https://moviebox.ph"
API_BASE = os.environ.get(
    "MOVIEBOX_API_BASE", "https://h5-api.aoneroom.com/wefeed-h5api-bff"
).rstrip("/")

# The primary API host answers HTTP 429 to some data-centre egress, notably
# Cloudflare Workers. The mirrors serve the same paths, so retry there.
API_BASE_FALLBACKS = [
    base.strip().rstrip("/")
    for base in os.environ.get(
        "MOVIEBOX_API_BASE_FALLBACKS",
        "https://moviebox.ph/wefeed-h5api-bff,https://mzfi.me/wefeed-h5api-bff",
    ).split(",")
    if base.strip()
]

_bearer_token = None


def _api_base_candidates() -> list[str]:
    candidates: list[str] = []
    for base in [API_BASE, *API_BASE_FALLBACKS]:
        if base and base not in candidates:
            candidates.append(base)
    return candidates


def _with_api_base(url: str, base: str) -> str:
    for candidate in _api_base_candidates():
        if url.startswith(candidate):
            return base + url[len(candidate):]
    return url

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
    "Referer": "https://moviebox.ph/",
    "Origin": "https://moviebox.ph",
    "X-Client-Info": '{"timezone":"Asia/Dhaka"}',
    "X-Request-Lang": "en",
    "Accept": "application/json",
    "Content-Type": "application/json",
    "sec-ch-ua": '"Chromium";v="148", "Google Chrome";v="148", "Not/A)Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "cross-site",
}

# Player-side headers for the stream domain (netfilm.world)
PLAYER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "X-Client-Info": '{"timezone":"Asia/Dhaka"}',
    "X-Source": "",
    "sec-ch-ua": '"Chromium";v="148", "Google Chrome";v="148", "Not/A)Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
}

# The media CDN (hakunaymatata.com) answers 429 without a player Referer and
# 428 without a browser User-Agent, so the player needs both on every request.
PLAYBACK_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)

# ---------------------------------------------------------------------------
# A tiny TTL cache for upstream answers that are expensive to recompute.
# Catalog/stream answers stay short; enrichment answers are large.
# ---------------------------------------------------------------------------

_cache_entries: Dict[tuple, tuple[float, Any]] = {}

# Per-namespace TTLs, in seconds. The first element of a cache key is the
# namespace; unknown namespaces default to 300s.
_CACHE_TTL = {
    "stream": 60,
    "captions": 300,
    "domain": 600,
    "detail": 300,
    "home": 120,
    "android_version": 60,
    "playable": 1800,
}


def _cache_get(*key: str) -> Any:
    entry = _cache_entries.get(key)
    if entry is None:
        return None
    at, value = entry
    ttl = _CACHE_TTL.get(key[0], 300)
    return value if time.monotonic() - at < ttl else None


def _cache_put(value: Any, *key: str) -> None:
    _cache_entries[key] = (time.monotonic(), value)


# ---------------------------------------------------------------------------
# MovieBox guest-token bootstrap and request helpers (unchanged from the
# original main.py, which measured this exact handshake).
# ---------------------------------------------------------------------------

async def _do_http(client, url, method, headers, payload=None):
    """One upstream call: Workers fetch() when hosted, httpx otherwise."""
    if _worker_fetch is not None:
        kwargs = {"method": method, "headers": headers}
        if payload is not None:
            kwargs["body"] = json.dumps(payload)
        resp = await _worker_fetch(url, **kwargs)
        status = resp.status_code
        hdrs = resp.headers
        data = json.loads(await resp.text()) if status == 200 else None
        return status, hdrs, data

    if method == "POST":
        resp = await client.post(url, headers=headers, json=payload)
    else:
        resp = await client.get(url, headers=headers)
    status = resp.status_code
    data = resp.json() if status == 200 else None
    return status, resp.headers, data


async def _get_bearer_token() -> str:
    """Auto-acquire a guest JWT from the x-user response header."""
    global _bearer_token
    if _bearer_token:
        return _bearer_token
    async with httpx.AsyncClient(follow_redirects=True, timeout=25) as client:
        for base in _api_base_candidates():
            status, hdrs, _ = await _do_http(
                client,
                f"{base}/home?host=moviebox.ph",
                "GET",
                DEFAULT_HEADERS,
            )
            if status != 200:
                continue
            x_user = hdrs.get("x-user")
            if x_user:
                try:
                    _bearer_token = json.loads(x_user).get("token")
                except ValueError:
                    _bearer_token = None
            if not _bearer_token:
                # fallback: read from set-cookie
                cookie = hdrs.get("set-cookie", "")
                m = re.search(r"token=([^;]+)", cookie)
                if m:
                    _bearer_token = m.group(1)
            if _bearer_token:
                break
    return _bearer_token or ""


async def _make_request(url: str, method: str = "GET", payload: dict = None, custom_headers: dict = None) -> dict:
    global _bearer_token
    token = await _get_bearer_token()
    headers = {
        **DEFAULT_HEADERS,
        "Authorization": f"Bearer {token}" if token else "",
        **(custom_headers or {})
    }
    last_status = None
    attempts: list[str] = []
    async with httpx.AsyncClient(follow_redirects=True, timeout=25) as client:
        try:
            for base in _api_base_candidates():
                target = _with_api_base(url, base)
                status, hdrs, data = await _do_http(
                    client, target, method, headers, payload
                )

                # Refresh token if server sends a new one
                x_user = hdrs.get("x-user")
                if x_user:
                    new_token = json.loads(x_user).get("token")
                    if new_token:
                        _bearer_token = new_token

                last_status = status
                attempts.append(f"{base.split('/')[2]}={status}")
                if status == 200:
                    return data

            raise HTTPException(
                status_code=502,
                detail=f"Upstream API error: {last_status} ({', '.join(attempts)})",
            )
        except Exception as e:
            if isinstance(e, HTTPException): raise e
            raise HTTPException(status_code=502, detail=f"Request failed: {str(e)}")


# ---------------------------------------------------------------------------
# Root dashboard and health.
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def dashboard():
    html_content = """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>MovieBox Pure API | Pro Dashboard</title>
        <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;600;800&family=JetBrains+Mono:wght@400;700&display=swap" rel="stylesheet">
        <style>
            :root {
                --primary: #ff3d71;
                --secondary: #3366ff;
                --accent: #00f2ff;
                --bg: #07080c;
                --card-bg: rgba(255, 255, 255, 0.03);
                --glass: rgba(255, 255, 255, 0.06);
                --text: #ffffff;
            }
            * { margin: 0; padding: 0; box-sizing: border-box; }
            body {
                font-family: 'Outfit', sans-serif;
                background: var(--bg);
                color: var(--text);
                overflow-x: hidden;
                min-height: 100vh;
                background-image:
                    radial-gradient(circle at 10% 10%, rgba(255, 61, 113, 0.12) 0%, transparent 40%),
                    radial-gradient(circle at 90% 90%, rgba(51, 102, 255, 0.12) 0%, transparent 40%);
            }
            .container { max-width: 1200px; margin: 0 auto; padding: 60px 24px; position: relative; }
            header { text-align: center; margin-bottom: 80px; animation: fadeInDown 1s ease-out; }
            @keyframes fadeInDown { from { opacity: 0; transform: translateY(-30px); } to { opacity: 1; transform: translateY(0); } }
            h1 { font-size: clamp(2.5rem, 8vw, 4rem); font-weight: 800; background: linear-gradient(135deg, #fff 0%, #aaa 100%); -webkit-background-clip: text; -webkit-text-fill-color: transparent; margin-bottom: 15px; letter-spacing: -2px; }
            .badge { background: linear-gradient(90deg, var(--primary), var(--secondary)); padding: 8px 18px; border-radius: 40px; font-size: 0.85rem; font-weight: 700; display: inline-block; margin-bottom: 25px; text-transform: uppercase; letter-spacing: 1px; box-shadow: 0 10px 30px rgba(255, 61, 113, 0.3); }
            .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 30px; margin-top: 20px; }
            .card { background: var(--card-bg); border: 1px solid var(--glass); border-radius: 28px; padding: 35px; transition: all 0.4s cubic-bezier(0.175, 0.885, 0.32, 1.275); backdrop-filter: blur(12px); position: relative; overflow: hidden; display: flex; flex-direction: column; }
            @media (hover: hover) { .card:hover { transform: translateY(-12px) scale(1.02); border-color: rgba(255,255,255,0.2); box-shadow: 0 30px 60px rgba(0,0,0,0.5); } }
            .card-title { font-size: 1.5rem; font-weight: 700; margin-bottom: 18px; display: flex; align-items: center; gap: 12px; }
            .card-title i { width: 32px; height: 32px; background: rgba(255,255,255,0.05); border-radius: 8px; display: flex; align-items: center; justify-content: center; font-size: 1rem; color: var(--accent); font-style: normal; }
            .card-desc { color: #9ea3ac; font-size: 1rem; line-height: 1.6; margin-bottom: 25px; flex-grow: 1; }
            .endpoint { font-family: 'JetBrains Mono', monospace; background: rgba(0,0,0,0.4); padding: 14px; border-radius: 14px; font-size: 0.85rem; color: var(--accent); border: 1px solid rgba(0,242,255,0.15); margin-bottom: 25px; word-break: break-all; position: relative; }
            .endpoint::after { content: 'GET'; position: absolute; right: 14px; top: 14px; font-size: 0.65rem; font-weight: 800; color: rgba(255,255,255,0.3); }
            .btn { display: flex; align-items: center; justify-content: center; padding: 16px; background: #ffffff; color: #000000; text-decoration: none; border-radius: 16px; font-weight: 700; font-size: 0.95rem; transition: all 0.3s; }
            .btn:hover { background: var(--primary); color: #fff; transform: translateY(-2px); box-shadow: 0 10px 25px rgba(255, 61, 113, 0.4); }
            footer { text-align: center; padding: 80px 0 40px; animation: fadeIn 2s ease; }
            @keyframes fadeIn { from { opacity: 0; } to { opacity: 1; } }
            .dev-tag { font-weight: 800; color: #666; letter-spacing: 3px; text-transform: uppercase; font-size: 0.75rem; border: 1px solid #222; padding: 12px 30px; border-radius: 50px; display: inline-block; background: rgba(255,255,255,0.01); transition: all 0.3s; }
            .dev-tag:hover { color: var(--text); border-color: var(--primary); letter-spacing: 5px; }
            @media (max-width: 480px) { .container { padding: 40px 16px; } .card { padding: 25px; } h1 { margin-bottom: 10px; } }
        </style>
    </head>
    <body>
        <div class="container">
            <header>
                <div class="badge">Enterprise API Solution</div>
                <h1>MovieBox Pro</h1>
                <p style="color: #667; font-size: 1.25rem; font-weight: 300;">State-of-the-Art Pure API Architecture</p>
            </header>
            <div class="grid">
                <div class="card">
                    <div class="card-title"><i>🏠</i> Discover Home</div>
                    <p class="card-desc">The ultimate window into MovieBox. Headlines, recommended content, and trending blocks updated in real-time.</p>
                    <div class="endpoint">/home</div>
                    <a href="/home" target="_blank" class="btn">Launch API</a>
                </div>
                <div class="card">
                    <div class="card-title"><i>🔍</i> Smart Search</div>
                    <p class="card-desc">High-precision search engine results. Returns titles, posters, and slugs for lightning-fast matching.</p>
                    <div class="endpoint">/search?q=Attack on Titan</div>
                    <a href="/search?q=Attack on Titan" target="_blank" class="btn">Test Search</a>
                </div>
                <div class="card">
                    <div class="card-title"><i>🆔</i> Metadata A-Z</div>
                    <p class="card-desc">Deep-dive into any subject. Episodes, seasons, languages, and full high-resolution metadata trees.</p>
                    <div class="endpoint">/detail/{slug}</div>
                    <a href="/detail/attack-on-titan-hindi-kGWQOIx0d4" target="_blank" class="btn">Fetch Specs</a>
                </div>
                <div class="card">
                    <div class="card-title"><i>🎬</i> Stream Engine</div>
                    <p class="card-desc">Dynamic domain discovery and direct MP4 extraction. Supports multiple resolutions and qualities.</p>
                    <div class="endpoint">/api/stream/{subject_id}</div>
                    <a href="/api/stream/56988683026712168?detail_path=attack-on-titan-hindi-kGWQOIx0d4" target="_blank" class="btn">Get Player Link</a>
                </div>
                <div class="card">
                    <div class="card-title"><i>📦</i> Catalog Filters</div>
                    <p class="card-desc">Paginated collections for all genres. Movies, TV shows, and Animations filtered by professional criteria. Pagination Supported.</p>
                    <div class="endpoint">/tv-series?page=2</div>
                    <a href="/tv-series?page=2" target="_blank" class="btn">Test Page 2</a>
                </div>
                <div class="card">
                    <div class="card-title"><i>💬</i> Subtitle Suite</div>
                    <p class="card-desc">Access to the complete SRT/VTT global database for all streaming subjects.</p>
                    <div class="endpoint">/api/stream/{id}/captions</div>
                    <a href="/api/stream/6207982430134357800/captions?detail_path=breaking-bad-ej6Bp0MCAo7" target="_blank" class="btn">Retrive Subs</a>
                </div>
            </div>
            <footer>
                <div class="dev-tag">Developer: Walter</div>
            </footer>
        </div>
    </body>
    </html>
    """
    return HTMLResponse(content=html_content)


@app.get("/api/_diag")
async def _diag(url: str = ""):
    from js import fetch as _js_fetch, Object
    from pyodide.ffi import to_js

    targets = {
        "example": "https://example.com/",
        "primary": f"{API_BASE}/home?host=moviebox.ph",
        "moviebox.ng": "https://moviebox.ng/wefeed-h5api-bff/home?host=moviebox.ph",
        "moviebox.com": "https://moviebox.com/wefeed-h5api-bff/home?host=moviebox.ph",
        "netfilm.world": "https://netfilm.world/wefeed-h5api-bff/home?host=moviebox.ph",
        "h5-api.hakunaymatata": "https://h5-api.hakunaymatata.com/wefeed-h5api-bff/home?host=moviebox.ph",
        "api.hakunaymatata": "https://api.hakunaymatata.com/wefeed-h5api-bff/home?host=moviebox.ph",
        "h5-api.netfilm": "https://h5-api.netfilm.world/wefeed-h5api-bff/home?host=moviebox.ph",
        "api.moviebox.ph": "https://api.moviebox.ph/wefeed-h5api-bff/home?host=moviebox.ph",
        "h5-api.moviebox.ph": "https://h5-api.moviebox.ph/wefeed-h5api-bff/home?host=moviebox.ph",
        "moviebox.co": "https://moviebox.co/wefeed-h5api-bff/home?host=moviebox.ph",
        "api.aoneroom": "https://api.aoneroom.com/wefeed-h5api-bff/home?host=moviebox.ph",
        "h5-api.aoneroom.nohost": "https://h5-api.aoneroom.com/wefeed-h5api-bff/home",
    }
    if url:
        from urllib.parse import urlparse

        host = urlparse(url).hostname or ""
        if not (host.endswith("moviebox.ph") or host.endswith("moviebox.ng") or host.endswith("moviebox.com") or host.endswith("moviebox.co") or host.endswith("aoneroom.com") or host.endswith("netfilm.world") or host.endswith("hakunaymatata.com")):
            return {"error": "host not allowed"}
        targets = {"custom": url}

    out = {}
    for label, target in targets.items():
        opts = {"method": "GET"}
        if label != "example":
            opts["headers"] = DEFAULT_HEADERS
        try:
            resp = await asyncio.wait_for(
                _js_fetch(target, to_js(opts, dict_converter=Object.fromEntries)),
                timeout=12,
            )
            txt = await asyncio.wait_for(resp.text(), timeout=12)
            out[label] = {
                "status": resp.status,
                "len": len(txt),
                "xuser": bool(resp.headers.get("x-user")),
                "head": txt[:140],
            }
        except Exception as exc:
            out[label] = {"err": f"{type(exc).__name__}: {exc}"}
    return out


@app.get("/health")
async def health():
    """Report which transport the media relay will use.

    The CDN rejects a plain httpx/TLS client from a data-centre IP with 426, so
    this makes the deployed choice visible instead of inferring it from a 502.
    """
    return {
        "ok": True,
        "service": "moviebox-api",
        "version": "3.0.0",
        "proxy_transport": "curl_cffi" if CurlAsyncSession is not None else "httpx",
        "tmdb_configured": bool(tmdb_resolver._key()),
        "python": os.sys.version.split()[0],
    }


# ---------------------------------------------------------------------------
# MovieBox catalogue.
#
# Artwork: the catalogue's own posters sit on a slow media CDN, so each card's
# `poster_url` is swapped for TMDB's (fast image CDN) when a confident match is
# cached. Playback is untouched -- `/api/stream/{id}` still resolves through the
# scraper.
# ---------------------------------------------------------------------------

async def _tmdb_poster(
    title: Optional[str], year: Optional[str], media_types: list[str]
) -> Optional[str]:
    if not title:
        return None
    for media_type in media_types:
        try:
            url = await tmdb_resolver.poster_by_title(title, year, media_type)
        except Exception:
            url = None
        if url:
            return url
    return None


def _subject_media_types(subject_type: Any, fallback: list[str]) -> list[str]:
    """The upstream `/home` marks every section SUBJECTS_MOVIE, series
    included; `subjectType` on the subject (1 movie, 2 series, 7 short drama)
    is the reliable signal for which TMDB search to try."""
    if subject_type == 1:
        return ["movie"]
    if subject_type == 2:
        return ["tv"]
    if subject_type == 7:
        return ["tv", "movie"]
    return fallback


async def _apply_tmdb_posters(
    items: list, media_types: list[str], limit: int = 32
) -> None:
    """Replace each item's `poster_url` with a TMDB poster when one resolves.
    Bounded concurrency keeps a cold shelf from bursting TMDB; the per-title
    lookup caches, so the next build skips the network."""
    if not items:
        return
    sem = asyncio.Semaphore(limit)

    async def one(item: dict) -> None:
        async with sem:
            types = _subject_media_types(item.get("subject_type"), media_types)
            url = await _tmdb_poster(item.get("name"), item.get("year"), types)
        if url:
            item["poster_url"] = url
        item.pop("subject_type", None)

    await asyncio.gather(*(one(item) for item in items if isinstance(item, dict)))


_home_lock = asyncio.Lock()


@app.get("/home")
async def get_home():
    cached = _cache_get("home")
    if cached is not None:
        return cached
    async with _home_lock:
        cached = _cache_get("home")
        if cached is not None:
            return cached
        return await _build_home()


async def _build_home():
    url = f"{API_BASE}/home?host=moviebox.ph"
    data = await _make_request(url)
    sections = []
    for op in data.get("data", {}).get("operatingList", []) or []:
        op_type = op.get("type")
        title = op.get("title", "Featured")
        if op_type == "BANNER":
            items = [{
                "name": item.get("title") or (item.get("subject") or {}).get("title"),
                "poster_url": item.get("image", {}).get("url") or (item.get("subject") or {}).get("cover", {}).get("url"),
                "slug": item.get("detailPath") or (item.get("subject") or {}).get("detailPath"),
                "subject_id": (item.get("subject") or {}).get("subjectId"),
                "badge": (item.get("subject") or {}).get("corner"),
                "year": ((item.get("subject") or {}).get("releaseDate") or "")[:4] or None,
                "subject_type": (item.get("subject") or {}).get("subjectType"),
            } for item in op.get("banner", {}).get("items", []) if item.get("title") and "Communities" not in item.get("title")]
            await _apply_tmdb_posters(items, ["movie", "tv"])
            sections.append({"section": "Banner", "count": len(items), "items": items})
        elif op_type in ["SUBJECTS_MOVIE", "SUBJECTS_TV", "SUBJECTS_ANIMATION"]:
            items = [{
                "name": sub.get("title"),
                "poster_url": sub.get("cover", {}).get("url"),
                "slug": sub.get("detailPath"),
                "subject_id": sub.get("subjectId"),
                "badge": sub.get("corner"),
                "rating": sub.get("imdbRatingValue"),
                "year": (sub.get("releaseDate") or "")[:4] or None,
                "subject_type": sub.get("subjectType"),
            } for sub in op.get("subjects", [])]
            media_types = (
                ["movie"] if op_type == "SUBJECTS_MOVIE"
                else ["tv"] if op_type == "SUBJECTS_TV"
                else ["movie", "tv"]
            )
            await _apply_tmdb_posters(items, media_types)
            sections.append({"section": title, "count": len(items), "items": items})
    payload = {"status": "success", "sections": sections}
    _cache_put(payload, "home")
    return payload


async def _get_category_data(tab_id: int, page: int = 1, per_page: int = 24, sort: str = "RECOMMEND", media_types: Optional[list[str]] = None) -> dict:
    url = f"{API_BASE}/subject/filter"
    payload = {"tabId": tab_id, "filter": {"sort": sort, "genre": "ALL", "country": "ALL", "year": "ALL", "language": "ALL"}, "page": page, "perPage": per_page}
    data = await _make_request(url, method="POST", payload=payload)
    inner = data.get("data", {})
    raw_items = inner.get("items", inner.get("subjects", []))
    items = [{
        "name": sub.get("title"),
        "poster_url": sub.get("cover", {}).get("url"),
        "slug": sub.get("detailPath"),
        "subject_id": sub.get("subjectId"),
        "badge": sub.get("corner"),
        "rating": sub.get("imdbRatingValue"),
        "year": sub.get("releaseDate", "")[:4] if sub.get("releaseDate") else None,
        "subject_type": sub.get("subjectType"),
    } for sub in raw_items]
    await _apply_tmdb_posters(items, media_types or ["movie"])
    pager = inner.get("pager", {})
    total = pager.get("totalCount") or inner.get("total") or len(items)
    return {"page": page, "per_page": per_page, "total": total, "items": items}


@app.get("/movies")
async def get_movies(page: int = 1, sort: str = "RECOMMEND"):
    return await _get_category_data(tab_id=2, page=page, sort=sort, media_types=["movie"])


@app.get("/tv-series")
async def get_tv_series(page: int = 1, sort: str = "RECOMMEND"):
    return await _get_category_data(tab_id=5, page=page, sort=sort, media_types=["tv"])


@app.get("/animation")
async def get_animation(page: int = 1, sort: str = "RECOMMEND"):
    return await _get_category_data(tab_id=8, page=page, sort=sort, media_types=["movie", "tv"])


@app.get("/search/suggest")
async def get_search_suggestions(q: str = Query(..., min_length=1)):
    url = f"{API_BASE}/subject/search-suggest"
    data = await _make_request(url, method="POST", payload={"keyword": q, "perPage": 10})
    inner = data.get("data", {})
    raw = inner.get("items", inner.get("list", []))
    suggestions = []
    for item in raw:
        sub = item.get("subject") or {}
        suggestions.append({
            "title": sub.get("title") or item.get("word") or item.get("title"),
            "slug": sub.get("detailPath") or item.get("detailPath"),
            "subject_id": sub.get("subjectId") or item.get("subjectId")
        })
    return {"suggestions": suggestions}


@app.get("/search")
async def search(q: str = Query(..., min_length=1), page: int = 1):
    url = f"{API_BASE}/subject/search"
    data = await _make_request(url, method="POST", payload={"keyword": q, "page": page, "perPage": 20})
    inner = data.get("data", {})
    raw = inner.get("items", inner.get("list", []))
    items = [{
        "name": sub.get("title"),
        "poster_url": sub.get("cover", {}).get("url"),
        "slug": sub.get("detailPath"),
        "subject_id": sub.get("subjectId"),
        "year": (sub.get("releaseDate") or "")[:4] or None,
        "subject_type": sub.get("subjectType"),
    } for sub in raw]
    await _apply_tmdb_posters(items, ["movie", "tv"])
    pager = inner.get("pager", {})
    total = pager.get("totalCount") or inner.get("total") or len(items)
    return {"query": q, "page": page, "total": total, "items": items}


@app.get("/detail/{slug}")
async def get_movie_detail(slug: str):
    cache_key = ("detail", slug)
    cached = _cache_get(*cache_key)
    if cached is not None:
        return cached
    url = f"{API_BASE}/detail?detailPath={slug}"
    payload = await _make_request(url)
    _cache_put(payload, *cache_key)
    return payload


@app.get("/detail")
async def get_movie_detail_by_query(detailPath: str = Query(...)):
    cache_key = ("detail", detailPath)
    cached = _cache_get(*cache_key)
    if cached is not None:
        return cached
    url = f"{API_BASE}/detail?detailPath={detailPath}"
    payload = await _make_request(url)
    _cache_put(payload, *cache_key)
    return payload


# ---------------------------------------------------------------------------
# TMDB trailer + enrichment.
# ---------------------------------------------------------------------------

@app.get("/api/trailer")
async def trailer(
    title: Optional[str] = None,
    id: Optional[str] = None,
    year: Optional[str] = None,
    type: str = "movie",
):
    media_type = "tv" if type == "tv" else "movie"

    clean_id = (id or "").strip()
    if re.fullmatch(r"\d+", clean_id):
        result = await tmdb_resolver.trailer_by_id(clean_id, media_type)
        return {"trailer": result}

    clean_title = (title or "").strip()
    if not clean_title:
        return {"trailer": None}

    clean_year = (year or "").strip()
    result = await tmdb_resolver.trailer_by_title(clean_title, clean_year, media_type)
    return {"trailer": result}


@app.get("/api/v1/media/trailer")
async def trailer_v1(title: Optional[str] = None, id: Optional[str] = None, year: Optional[str] = None, type: str = "movie"):
    return await trailer(title, id, year, type)


@app.get("/api/enrich")
async def enrich(
    title: Optional[str] = None,
    id: Optional[str] = None,
    year: Optional[str] = None,
    type: str = "movie",
):
    media_type = "tv" if type == "tv" else "movie"

    clean_id = (id or "").strip()
    if re.fullmatch(r"\d+", clean_id):
        result = await tmdb_resolver.enrich_by_id(clean_id, media_type)
        return {"enrichment": result}

    clean_title = (title or "").strip()
    if not clean_title:
        return {"enrichment": None}

    clean_year = (year or "").strip()
    result = await tmdb_resolver.enrich_by_title(clean_title, clean_year, media_type)
    return {"enrichment": result}


@app.get("/api/v1/media/enrich")
async def enrich_v1(title: Optional[str] = None, id: Optional[str] = None, year: Optional[str] = None, type: str = "movie"):
    return await enrich(title, id, year, type)


# ---------------------------------------------------------------------------
# TMDB-powered discovery + MovieBox playable resolution.
# ---------------------------------------------------------------------------

def _norm_title(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


async def _resolve_playable(
    title: str, year: Optional[str], media_type: str
) -> Optional[Dict[str, Any]]:
    """Map a TMDB title to the MovieBox subject `/api/stream` can play.

    Searches MovieBox by title, preferring an exact normalised title, the
    matching subjectType (1 movie, 2 series) and the same release year. A miss
    is cached too so repeating the detail call never re-searches."""
    clean = _norm_title(title)
    if not clean:
        return None
    year_s = str(year) if year else ""
    cache_key = ("playable", media_type, clean, year_s)
    cached = _cache_get(*cache_key)
    if cached is not None:
        return cached or None

    variants = tmdb_resolver._title_variants(title) if hasattr(tmdb_resolver, "_title_variants") else [title]
    wanted_type = 2 if media_type == "tv" else 1
    best = None
    best_score = -1

    for variant in variants[:2]:
        try:
            data = await _make_request(
                f"{API_BASE}/subject/search",
                method="POST",
                payload={"keyword": variant, "page": 1, "perPage": 20},
            )
        except HTTPException:
            continue
        inner = data.get("data", {}) or {}
        raw = inner.get("items") or inner.get("list") or []
        for sub in raw:
            if not isinstance(sub, dict):
                continue
            sid = sub.get("subjectId")
            dpath = sub.get("detailPath")
            stitle = (sub.get("title") or "").strip()
            if not sid or not dpath or not stitle:
                continue
            cand_norm = _norm_title(stitle)
            if cand_norm == clean:
                score = 4
            elif clean and (clean in cand_norm or cand_norm in clean):
                score = 1
            else:
                continue
            if sub.get("subjectType") == wanted_type:
                score += 2
            elif sub.get("subjectType") in (1, 2, 7):
                score -= 1
            if year_s:
                sub_year = (sub.get("releaseDate") or "")[:4]
                if sub_year == year_s:
                    score += 2
                elif sub_year.isdigit() and abs(int(sub_year) - int(year_s)) <= 1:
                    score += 1
            if score > best_score:
                best_score = score
                best = sub
        if best_score >= 6:
            break

    if best is None or best_score < 2:
        _cache_put("", *cache_key)
        return None

    playable = {
        "subject_id": str(best.get("subjectId")),
        "detail_path": best.get("detailPath"),
        "title": best.get("title"),
        "media_type": media_type,
        "season": 1 if media_type == "tv" else 0,
        "episode": 1 if media_type == "tv" else 0,
        "year": (best.get("releaseDate") or "")[:4] or None,
    }
    _cache_put(playable, *cache_key)
    return playable


@app.get("/api/discover/home")
async def discover_home():
    payload = await tmdb_resolver.discover_home()
    if payload is None:
        raise HTTPException(status_code=503, detail="TMDB is not configured")
    return payload


@app.get("/api/discover/catalog")
async def discover_catalog(
    type: str = "movie",
    sort: str = "trending",
    genre: str = "",
    year: str = "",
    page: int = 1,
):
    media_type = "tv" if type == "tv" else "movie"
    payload = await tmdb_resolver.discover_catalog(
        media_type, sort, genre.strip(), year.strip(), page
    )
    if payload is None:
        raise HTTPException(status_code=503, detail="TMDB is not configured")
    return payload


@app.get("/api/discover/search")
async def discover_search(q: str = Query(..., min_length=1), page: int = 1):
    payload = await tmdb_resolver.discover_search(q, page)
    if payload is None:
        raise HTTPException(status_code=503, detail="TMDB is not configured")
    return payload


@app.get("/api/discover/genres")
async def discover_genres(type: str = "movie"):
    media_type = "tv" if type == "tv" else "movie"
    return {"items": tmdb_resolver.discover_genres(media_type)}


@app.get("/api/discover/detail/{media_type}/{tmdb_id}")
async def discover_detail(media_type: str, tmdb_id: str):
    mt = "tv" if media_type == "tv" else "movie"
    record = await tmdb_resolver.enrich_by_id(tmdb_id, mt)
    if record is None:
        raise HTTPException(status_code=404, detail="Title not found on TMDB")
    record["playable"] = await _resolve_playable(
        record.get("title") or "", record.get("year"), mt
    )
    record.setdefault("trailer", None)
    return record


# ---------------------------------------------------------------------------
# Streams + captions (original contract: se/ep default 1/1 for TV, 0/0 movie).
# ---------------------------------------------------------------------------

async def _get_player_domain() -> str:
    cached = _cache_get("domain")
    if cached is not None:
        return cached
    dom_data = await _make_request(f"{API_BASE}/media-player/get-domain")
    domain = (dom_data.get("data") or "https://netfilm.world").rstrip("/")
    _cache_put(domain, "domain")
    return domain


async def _play_payload(subject_id: str, detail_path: str, se: int, ep: int) -> Dict[str, Any]:
    domain = await _get_player_domain()
    player_referer = (
        f"{domain}/spa/videoPlayPage/movies/{detail_path}"
        f"?id={subject_id}&type=/movie/detail&detailSe={se}&detailEp={ep}&lang=en"
    )
    play_url = f"{domain}/wefeed-h5api-bff/subject/play?subjectId={subject_id}&se={se}&ep={ep}&detailPath={detail_path}"

    async with httpx.AsyncClient(follow_redirects=True, timeout=25) as client:
        resp = await client.get(play_url, headers={**PLAYER_HEADERS, "Referer": player_referer})
        data = resp.json().get("data", {})
    return data


@app.get("/api/stream/{subject_id}")
async def get_stream_sources(subject_id: str, detail_path: str, se: int = 1, ep: int = 1):
    cache_key = ("stream", subject_id, detail_path, str(se), str(ep))
    cached = _cache_get(*cache_key)
    if cached is not None:
        return cached

    data = await _play_payload(subject_id, detail_path, se, ep)

    has_resource = data.get("hasResource", False)
    streams = [
        {
            "resolution": f"{s.get('resolutions')}p",
            "format": s.get("format"),
            "url": s.get("url"),
            "size": s.get("size"),
            "duration": s.get("duration"),
            "codec": s.get("codecName")
        }
        for s in data.get("streams", [])
    ]
    domain = await _get_player_domain()
    playback_headers = {
        "Referer": f"{domain}/",
        "User-Agent": PLAYBACK_USER_AGENT,
    }
    payload = {
        "subject_id": subject_id,
        "se": se,
        "ep": ep,
        "has_resource": has_resource,
        "sources": streams,
        "hls": data.get("hls", []),
        "dash": data.get("dash", []),
        "free_episodes": data.get("freeNum"),
        "limited": data.get("limited", False),
        "note": None if has_resource else "No stream found for this episode.",
        "playback": {
            "referer": f"{domain}/",
            "user_agent": PLAYBACK_USER_AGENT,
            "headers": playback_headers,
        },
    }
    _cache_put(payload, *cache_key)
    return payload


@app.get("/api/stream/{subject_id}/captions")
async def get_captions(subject_id: str, detail_path: str, se: int = 1, ep: int = 1):
    cache_key = ("captions", subject_id, detail_path, str(se), str(ep))
    cached = _cache_get(*cache_key)
    if cached is not None:
        return cached

    play_data = await _play_payload(subject_id, detail_path, se, ep)
    streams = play_data.get("streams", [])
    dash = play_data.get("dash", [])

    stream_id = None
    stream_format = None
    if streams:
        stream_id = streams[0].get("id")
        stream_format = streams[0].get("format", "MP4")
    elif dash:
        stream_id = dash[0].get("id")
        stream_format = dash[0].get("format", "DASH")

    if not stream_id:
        payload = {"subject_id": subject_id, "se": se, "ep": ep, "count": 0, "captions": []}
        _cache_put(payload, *cache_key)
        return payload

    cap_url = (
        f"{API_BASE}/subject/caption"
        f"?format={stream_format}&id={stream_id}&subjectId={subject_id}&detailPath={detail_path}"
    )
    data = await _make_request(cap_url)
    inner = data.get("data", {})
    captions = inner.get("captions", []) if isinstance(inner, dict) else inner
    payload = {"subject_id": subject_id, "se": se, "ep": ep, "count": len(captions), "captions": captions}
    _cache_put(payload, *cache_key)
    return payload


# ---------------------------------------------------------------------------
# Media relay (unchanged contract from the original main.py).
# ---------------------------------------------------------------------------

PROXY_REQUEST_HEADERS = ("range", "if-range", "if-none-match", "if-modified-since")
PROXY_RESPONSE_HEADERS = (
    "content-type",
    "content-length",
    "content-range",
    "content-encoding",
    "accept-ranges",
    "etag",
    "last-modified",
    "cache-control",
)


def _download_filename(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    cleaned = re.sub(r'[\x00-\x1f\x7f"\\/]', "", value).strip()
    if not cleaned:
        return None
    return cleaned[:180]


async def _relay_media(request: Request, url: str, download_name: Optional[str] = None):
    if not re.match(r"^https?://", url, re.I):
        raise HTTPException(status_code=400, detail="Only http(s) URLs can be proxied")

    upstream_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
        "Referer": "https://moviebox.ph/",
        "Origin": "https://moviebox.ph",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    # Video CDN files (hakunaymatata.com) only answer when the request carries
    # the player page Referer plus a browser User-Agent; the generic MovieBox
    # headers above get 429/428 from it.
    upstream_host = (urlsplit(url).hostname or "").lower()
    if upstream_host.endswith("hakunaymatata.com"):
        player_domain = await _get_player_domain()
        upstream_headers["Referer"] = f"{player_domain}/"
        upstream_headers["User-Agent"] = PLAYBACK_USER_AGENT
    for name in PROXY_REQUEST_HEADERS:
        value = request.headers.get(name)
        if value:
            upstream_headers[name] = value

    method = "HEAD" if request.method == "HEAD" else "GET"

    if CurlAsyncSession is not None:
        session = CurlAsyncSession()
        try:
            upstream = await session.get(
                url,
                headers=upstream_headers,
                stream=True,
                impersonate="chrome",
                timeout=30,
            )
        except Exception as exc:
            await session.close()
            raise HTTPException(status_code=502, detail=f"Upstream fetch failed: {exc}")

        async def close_upstream():
            upstream.close()
            await session.close()

        async def read_error() -> bytes:
            return await upstream.acontent()

        def response_headers_from_upstream() -> dict:
            return {name: upstream.headers[name] for name in PROXY_RESPONSE_HEADERS if name in upstream.headers}

        def chunks():
            return upstream.aiter_content()
    else:
        client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(30.0, connect=15.0, read=120.0),
        )
        try:
            upstream = await client.send(
                client.build_request(method, url, headers=upstream_headers),
                stream=True,
            )
        except Exception as exc:
            await client.aclose()
            raise HTTPException(status_code=502, detail=f"Upstream fetch failed: {exc}")

        async def close_upstream():
            await upstream.aclose()
            await client.aclose()

        async def read_error() -> bytes:
            return await upstream.aread()

        def response_headers_from_upstream() -> dict:
            return {name: upstream.headers[name] for name in PROXY_RESPONSE_HEADERS if name in upstream.headers}

        def chunks():
            return upstream.aiter_raw(64 * 1024)

    if upstream.status_code >= 400:
        body = await read_error()
        await close_upstream()
        raise HTTPException(
            status_code=502,
            detail=f"Upstream error {upstream.status_code}: {body[:200].decode('utf-8', 'replace')}",
        )

    response_headers = response_headers_from_upstream()
    response_headers["accept-ranges"] = "bytes"
    response_headers["access-control-expose-headers"] = (
        "Content-Length, Content-Range, Accept-Ranges, Content-Disposition"
    )
    filename = _download_filename(download_name)
    if filename:
        quoted = quote(filename)
        response_headers["content-disposition"] = (
            f"attachment; filename=\"{quoted}\"; filename*=UTF-8''{quoted}"
        )
    media_type = upstream.headers.get("content-type", "video/mp4")

    if request.method == "HEAD":
        await close_upstream()
        return Response(
            status_code=upstream.status_code,
            headers=response_headers,
            media_type=media_type,
        )

    async def body():
        try:
            async for chunk in chunks():
                yield chunk
        finally:
            await close_upstream()

    return StreamingResponse(
        body(),
        status_code=upstream.status_code,
        headers=response_headers,
        media_type=media_type,
    )


@app.api_route("/proxy/stream", methods=["GET", "HEAD"])
async def proxy_stream(request: Request, url: str):
    return await _relay_media(request, url)


@app.api_route("/proxy/download", methods=["GET", "HEAD"])
async def proxy_download(request: Request, url: str, filename: Optional[str] = None):
    return await _relay_media(request, url, download_name=filename)


@app.api_route("/api/proxy/stream", methods=["GET", "HEAD"])
async def proxy_stream_api(request: Request, url: str):
    return await _relay_media(request, url)


@app.api_route("/api/proxy/download", methods=["GET", "HEAD"])
async def proxy_download_api(request: Request, url: str, filename: Optional[str] = None):
    return await _relay_media(request, url, download_name=filename)


# ---------------------------------------------------------------------------
# Image relay.
# ---------------------------------------------------------------------------

TMDB_IMAGE_HOST = "image.tmdb.org"
TMDB_SIZES = [92, 154, 185, 342, 500, 780, 1280]
ALLOWED_IMAGE_HOST = re.compile(r"(^|\.)aoneroom\.com$", re.I)


def _tmdb_size(width: int) -> int:
    return next((size for size in TMDB_SIZES if size >= width), TMDB_SIZES[-1])


@app.api_route("/image", methods=["GET", "HEAD", "OPTIONS"])
@app.api_route("/api/image", methods=["GET", "HEAD", "OPTIONS"])
async def image_relay(request: Request):
    if request.method == "OPTIONS":
        return Response(status_code=204, headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
        })

    raw = request.query_params.get("url")
    if not raw:
        return Response("Missing image url", status_code=400)

    try:
        target = httpx.URL(raw)
    except Exception:
        return Response("Invalid image url", status_code=400)

    hostname = (target.host or "").lower()
    is_allowed = bool(ALLOWED_IMAGE_HOST.search(hostname)) or hostname == TMDB_IMAGE_HOST
    if target.scheme != "https" or not is_allowed:
        return Response("Image host not allowed", status_code=403)

    if hostname == TMDB_IMAGE_HOST:
        try:
            width = int(request.query_params.get("w") or "500")
        except (TypeError, ValueError):
            width = 500
        size = _tmdb_size(max(64, min(2048, width)))
        redirected = re.sub(
            r"/t/p/[a-z0-9_]+", f"/t/p/w{size}", str(target)
        )
        return Response(
            status_code=307,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                "Location": redirected,
                "Cache-Control": "public, max-age=31536000, immutable",
            },
        )

    cache_control = "public, max-age=31536000, s-maxage=31536000, stale-while-revalidate=86400, immutable"

    async with httpx.AsyncClient(follow_redirects=True, timeout=15) as client:
        try:
            upstream = await client.get(
                str(target),
                headers={
                    "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
                    "User-Agent": "StreamVy/1.0 (+https://streamvy.me)",
                },
            )
        except Exception:
            return Response("Image fetch failed", status_code=502, headers={"Cache-Control": "no-store"})

        content_type = upstream.headers.get("content-type", "")
        if upstream.status_code != 200 or not content_type.startswith("image/"):
            return Response("Image not found", status_code=404, headers={"Cache-Control": "no-store"})

        headers = {
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
            "Content-Type": content_type,
            "Cache-Control": cache_control,
            "Vary": "Accept",
        }
        if upstream.headers.get("content-length"):
            headers["Content-Length"] = upstream.headers["content-length"]

        return Response(content=upstream.content, status_code=200, headers=headers)


# ---------------------------------------------------------------------------
# Android self-update manifest.
# ---------------------------------------------------------------------------

ANDROID_VERSION_MANIFEST_URL = (
    "https://github.com/Lenium-Inc/lenium-movies/releases/download/android-latest/android-version.json"
)


@app.get("/api/android-version")
async def android_version():
    cached = _cache_get("android_version")
    if cached is not None:
        return cached
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=10) as client:
            resp = await client.get(ANDROID_VERSION_MANIFEST_URL, headers={"Accept": "application/json"})
        if resp.status_code != 200:
            raise HTTPException(status_code=404, detail="manifest unavailable")
        payload = resp.json()
        _cache_put(payload, "android_version")
        return payload
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"manifest fetch failed: {exc}")


@app.on_event("startup")
async def _warm_catalog():
    """Warm the TMDB poster cache in the background so the first `/home` hit
    is served from cache instead of blocking on hundreds of TMDB searches."""
    async def warm():
        try:
            await get_home()
        except Exception:
            pass
    try:
        asyncio.create_task(warm())
    except Exception:
        pass


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
