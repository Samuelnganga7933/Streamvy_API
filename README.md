# Streamvy Unified API

One FastAPI service that serves the whole Streamvy frontend: the MovieBox
catalogue, TMDB trailers and enrichment, the media relay, image relay, and the
Android self-update manifest. It replaces the previous split where catalog came
from one MovieBox proxy and trailers/enrichment came from a separate Worker.

## Why one service

The frontend needs five families of data, and four of them used to live in
different places:

| Data | Was | Now |
| ---- | --- | --- |
| Catalogue (home/search/catalog/detail) | MovieBox BFF proxy | this app |
| Streams + captions | MovieBox BFF proxy | this app |
| Media relay (Range, referer) | MovieBox proxy | this app |
| Trailer | separate `/api/trailer` Worker (TMDB) | this app |
| Enrichment (backdrop/cast/director/runtime/similar) | static `streamvy-catalog.json` snapshot in the SPA | this app (live) |
| Image relay | separate `/api/image` Worker | this app |
| Android self-update manifest | separate `/api/android-version` Worker | this app |

Consolidating means one origin, one cache, one deploy, and the TMDB key stays
server-side everywhere.

## Routes

### Catalogue (MovieBox)

| Route | Notes |
| ----- | ----- |
| `GET /home` | Shelves; TTL 2 min |
| `GET /movies` `GET /tv-series` `GET /animation` | Paginated catalog |
| `GET /search?q=` `GET /search/suggest?q=` | Title search |
| `GET /detail/{slug}` (or `?detailPath=`) | Title record (includes native MP4 trailer) |
| `GET /api/stream/{subject_id}` | Stream sources for a season/episode |
| `GET /api/stream/{subject_id}/captions` | Caption tracks |

### TMDB trailers and enrichment

| Route | Notes |
| ----- | ----- |
| `GET /api/trailer` (`title`, `year`, `type`, or `id`) | Best official trailer |
| `GET /api/v1/media/trailer` | Alias |
| `GET /api/enrich` (`title`, `year`, `type`, or `id`) | Full TMDB record |
| `GET /api/v1/media/enrich` | Alias |

The trailer/enrichment answers are cached per TMDB id (trailer 5 min,
enrichment 1 h) and by a normalised search key (10 min). The MovieBox guest
token is auto-acquired from the `x-user` header, like the original proxy.

### Relay

| Route | Notes |
| ----- | ----- |
| `GET /proxy/stream?url=` `GET /api/proxy/stream?url=` | Playback relay, Range pass-through |
| `GET /proxy/download?url=&filename=` `GET /api/proxy/download` | Same, with `Content-Disposition` |
| `GET /image?url=&w=` `GET /api/image` | TMDB posters redirect to sized rendition; `aoneroom.com` artwork is streamed through |

### Meta

| Route | Notes |
| ----- | ----- |
| `GET /health` | Transport + TMDB config status |
| `GET /api/android-version` | The Android self-update manifest from GitHub |

## Configuration

| Variable | Required | Effect |
| -------- | -------- | ------ |
| `TMDB_API_KEY` | no | Trailer/enrichment return `null` without it; catalogue still works |
| `PORT` | no | Listen port (default 8000) |

## Running

```bash
# local (dev)
uvicorn main:app --reload --port 8000

# Cloudflare Worker (this repo's deployment)
npm run dev       # uv run pywrangler dev
npm run deploy    # uv run pywrangler deploy
```

The Worker build (`cf_entry.py`) wraps `main:app` with the Workers ASGI
connector; `main.py` itself stays a plain FastAPI app so it also runs on
uvicorn/docker unchanged.

## Tests

```bash
PYTHONPATH=. .venv/bin/python tests/test_tmdb.py
```

Covers the deterministic helpers (normalisation, trailer ranking, cache TTL,
similar-seed mapping) with no live upstream. The MovieBox/TMDB wire calls are
integration and are not faked.

## Files

- `main.py` — the FastAPI app (catalogue, stream, relay, trailer, enrich, image, android-version)
- `tmdb.py` — the TMDB resolver (trailer search/rank, enrichment, caches)
- `tests/test_tmdb.py` — deterministic helper tests
- `cf_entry.py` — Cloudflare Workers ASGI wrapper
- `api.py` — the heavier 1080p extraction engine (mobile-signed API), kept for the docker deployment
