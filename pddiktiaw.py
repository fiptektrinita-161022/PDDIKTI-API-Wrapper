#!/usr/bin/env python3
"""
pddiktiaw — unofficial PDDIKTI (Pangkalan Data Pendidikan Tinggi) API wrapper.

Wraps the public PDDIKTI web API at pddikti.kemdiktisaintek.go.id — the official
Indonesian higher-education database (students, lecturers, institutions,
study programmes). Reconstructed by observing the web console's own requests.

    Run:         uvicorn pddiktiaw:app --port 8000   ->  http://localhost:8000/docs
    Library:     from pddiktiaw import PDDIKTI
    Self-check:  python pddiktiaw.py self           (offline, no network)
    CLI:         python pddiktiaw.py search "universitas"

NO CREDENTIALS AND NO API KEY: both upstream routes are unauthenticated. The only
gate the server applies on the detail route is an `Origin` header, which this
module always sets. See AUTH MODEL below.

AUTH MODEL (measured, 2026-09)
  GET  /api/pencarian/<kind>/<term>      -> open, no headers beyond User-Agent
  POST /api/detail/mhs  {"id": "<tok>"}   -> 403 without `Origin`, 200 WITH it
  `x-recaptcha-token` (which the web console sends) is NOT enforced: a missing,
  forged, or empty token returns byte-identical results. So nothing to configure.

UPSTREAM BEHAVIOUR YOU MUST KNOW (measured, not assumed)
  * Pagination is IGNORED. `?page=`, `?limit=`, `?offset=`, `?size=` are all
    accepted and all return the same shape: 100 records (`ratelimit-limit: 60`).
  * The 100 records are a RANDOM SAMPLE of the match set, re-drawn per request.
    Repeating an identical URL yields a different 100 ids every time. So a single
    call is a sample, not a page. `search(pages=N)` repeats the call and unions the
    results by id to expand coverage — that is the only way to see past ~100.
  * `/api/pencarian/all/<term>` -> 404. Use the `enc` routes instead.
  * `/api/pencarian/enc/<segment>/<term>`: the segment only matters for `dosen`
    (a flat list of lecturers). Every other value — `all`, `mhs`, `pt`, `prodi`,
    and nonsense — returns the SAME 4-category envelope ({mahasiswa, dosen, pt,
    prodi}), i.e. the "search everything" payload. A no-match term returns that
    envelope with all four categories null. `route_for()` exploits this.
  * Only `POST /api/detail/mhs` exists; there is no detail route for dosen/pt/prodi.

Ethics: this is a public government database. Search endpoints are aggregate;
`detail()` resolves one person's full academic record. Keep volumes low, use the
throttle, and do not use it to build profiles of individuals.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
API_BASE = "https://pddikti.kemdiktisaintek.go.id"

# Retained for parity with the API's own docs/paths; the endpoint is gone.
LEGACY_APP_API_BASE = "https://api.satudikti.id"  # NXDOMAIN since 2026

# Public data only — no key, no credentials.
API_KEY = os.environ.get("PDDIKTIAW_API_KEY", "").strip()

# Transport. Default httpx. MEASURED, not assumed: the upstream sits behind
# Cloudflare but serves NO bot challenge — plain httpx, curl_cffi, primp and wreq
# all returned 4/4 HTTP 200 with `cf-cache-status: DYNAMIC` and no `cf-mitigated`
# (see scripts/transport_bench.py). So TLS impersonation buys nothing here today.
# It stays selectable because that is the one thing that would change if
# Cloudflare ever starts challenging:
#   PDDIKTIAW_TRANSPORT=httpx       plain TLS, no extra dependency (default)
#   PDDIKTIAW_TRANSPORT=curl_cffi   libcurl impersonation (chrome/safari/…)
#   PDDIKTIAW_TRANSPORT=wreq        BoringSSL + full JA3/JA4/HTTP2 emulation
# primp (also measured 4/4) is deliberately NOT wired in: it is sync-only, so it
# would need a thread hop per request for zero gain over these three.
TRANSPORT = os.environ.get("PDDIKTIAW_TRANSPORT", "httpx").strip().lower()
TRANSPORTS = ("httpx", "curl_cffi", "wreq")

__version__ = "1.1.0"

# Process start, for the dashboard uptime field.
_START = time.time()

# Upstream enforces `ratelimit-limit: 60` per 60 s. One request per second keeps
# us at exactly that ceiling with no burst. DO NOT lower this.
MIN_INTERVAL = 1.0
MAX_CONCURRENCY = 2

KINDS = ("all", "mhs", "dosen", "pt", "prodi")
# Per-kind routes validated live. `enc/all` is the only route that returns the
# 4-category envelope; every other kind has a flat per-kind list.
BARE_ROUTE_KINDS = ("mhs", "dosen", "pt", "prodi")


def default_headers() -> dict[str, str]:
    """Headers the web console sends that actually matter.

    `Origin` is load-bearing on POST /api/detail/mhs (403 without it).
    `Referer` and a browser User-Agent keep us indistinguishable from the SPA.
    No token header is included because none is enforced.
    """
    return {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "id-ID,id;q=0.9,en;q=0.8",
        "Origin": API_BASE,
        "Referer": API_BASE + "/",
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"),
    }


# ---------------------------------------------------------------------------
# Cache — in-memory TTL (default) or SQL (sqlite/mysql/postgres)
# ---------------------------------------------------------------------------
#   PDDIKTIAW_CACHE_BACKEND=memory|sqlite|mysql|postgres   (default: memory)
#   PDDIKTIAW_CACHE_DB_URL=sqlite:///pddiktiaw_cache.db | mysql://u:p@h/db |
#                       postgresql://u:p@h/db
# Stored responses carry a sha256 of their JSON; on TTL expiry the upstream is
# re-fetched and the hash compared -> changed=1 when the payload really changed.
class CacheBackend:
    hits = 0
    misses = 0

    def get(self, key: str) -> object | None:  # pragma: no cover
        raise NotImplementedError

    def put(self, key: str, value: object, ttl: float) -> None:  # pragma: no cover
        raise NotImplementedError

    def entries(self) -> int:  # pragma: no cover
        raise NotImplementedError

    def stats(self) -> dict:
        total = self.hits + self.misses
        return {
            "backend": type(self).__name__,
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": round(self.hits / total, 4) if total else None,
            "entries": self.entries(),
        }


class TTLCache(CacheBackend):
    """In-memory TTL cache with a hard size bound.

    Two things a naive dict-of-tuples gets wrong, both measured:

    * Expired entries are never reclaimed unless someone re-reads that exact
      key, so a long-running process that sees many distinct search terms grows
      without bound. `sweep()` is called on every `put()` (cheap and amortised)
      to drop expired rows.
    * There is no upper bound, so any client can OOM the process by varying `q`
      on a public deployment. Past `max_entries` the nearest-to-expiry quarter
      is evicted — FIFO by TTL, not a true LRU, which is plenty here: a search
      response has no re-access locality worth modelling.
    """

    _DEFAULT_MAX = 2048

    def __init__(self, max_entries: int | None = None) -> None:
        self._d: dict[str, tuple[float, object]] = {}
        self.max_entries = int(os.environ.get("PDDIKTIAW_CACHE_MAX_ENTRIES", 0)
                               or (max_entries or self._DEFAULT_MAX))
        self.evictions = 0

    def get(self, key: str) -> object | None:
        item = self._d.get(key)
        if item is None:
            self.misses += 1
            return None
        expires, value = item
        if time.monotonic() > expires:
            self._d.pop(key, None)
            self.misses += 1
            return None
        self.hits += 1
        return value

    def put(self, key: str, value: object, ttl: float) -> None:
        if ttl <= 0:
            # A non-positive TTL means "do not cache". Storing it would make the
            # entry a hit for the rest of this monotonic tick.
            return
        self._d[key] = (time.monotonic() + ttl, value)
        self.sweep()

    def sweep(self) -> int:
        """Drop expired entries; evict the nearest-to-expiry if still over cap."""
        if len(self._d) > self.max_entries or len(self._d) % 128 == 0:
            now = time.monotonic()
            for k in [k for k, (exp, _) in self._d.items() if exp <= now]:
                self._d.pop(k, None)
        if len(self._d) > self.max_entries:
            drop = max(1, len(self._d) // 4)
            for k, _ in sorted(self._d.items(), key=lambda kv: kv[1][0])[:drop]:
                self._d.pop(k, None)
                self.evictions += 1
        return len(self._d)

    def entries(self) -> int:
        return self.sweep()


def _json_hash(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


class SQLCache(CacheBackend):
    """Persistent cache: sqlite (stdlib) / mysql (pymysql) / postgres (psycopg)."""

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS pddiktiaw_cache (
        key        TEXT PRIMARY KEY,
        value      TEXT NOT NULL,
        hash       TEXT NOT NULL,
        changed    INTEGER NOT NULL DEFAULT 0,
        expires    REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self.kind = url.split("://", 1)[0]
        self._init()

    def _connect(self):
        if self.kind == "sqlite":
            import sqlite3
            path = self.url.split("://", 1)[1]
            if path in (":memory:", "/:memory:"):
                # ponytail: one shared conn so :memory: survives across calls;
                # switch to a pool if you ever run threads.
                if not hasattr(self, "_mem"):
                    self._mem = sqlite3.connect(":memory:")
                return self._mem
            return sqlite3.connect(path)
        if self.kind == "mysql":
            import pymysql
            from urllib.parse import urlparse
            u = urlparse(self.url)
            return pymysql.connect(host=u.hostname, port=u.port or 3306, user=u.username,
                                   password=u.password, database=u.path.lstrip("/"),
                                   autocommit=True)
        if self.kind in ("postgres", "postgresql"):
            import psycopg
            return psycopg.connect(self.url, autocommit=True)
        raise ValueError(f"unsupported cache backend: {self.kind}")

    def _init(self) -> None:
        conn = self._connect()
        cur = conn.cursor()
        cur.execute(self._SCHEMA)
        try:
            conn.commit()
        except Exception:
            pass
        cur.close()
        self._conn = conn

    def _cursor(self):
        # sqlite connections are cheap; reconnect if the shared one died.
        try:
            self._conn.cursor()
            return self._conn.cursor()
        except Exception:
            self._conn = self._connect()
            return self._conn.cursor()

    def get(self, key: str) -> object | None:
        cur = self._cursor()
        cur.execute(
            "SELECT value, expires FROM pddiktiaw_cache WHERE key = %s"
            if self.kind != "sqlite" else
            "SELECT value, expires FROM pddiktiaw_cache WHERE key = ?", (key,))
        row = cur.fetchone()
        cur.close()
        if row is None or time.time() > row[1]:
            self.misses += 1
            return None
        self.hits += 1
        return json.loads(row[0])

    def put(self, key: str, value: object, ttl: float) -> None:
        h = _json_hash(value)
        cur = self._cursor()
        ph = "?" if self.kind == "sqlite" else "%s"
        cur.execute(
            f"SELECT hash FROM pddiktiaw_cache WHERE key = {ph}", (key,))
        row = cur.fetchone()
        changed = 0 if (row and row[0] == h) else 1
        if self.kind == "sqlite":
            cur.execute(
                """INSERT INTO pddiktiaw_cache (key, value, hash, changed, expires, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET
                     value=excluded.value, hash=excluded.hash, changed=excluded.changed,
                     expires=excluded.expires, updated_at=excluded.updated_at""",
                (key, json.dumps(value, default=str), h, changed, time.time() + ttl, time.time()))
        else:
            cur.execute(
                f"""INSERT INTO pddiktiaw_cache (key, value, hash, changed, expires, updated_at)
                    VALUES ({ph},{ph},{ph},{ph},{ph},{ph})
                    ON CONFLICT (key) DO UPDATE SET
                      value=EXCLUDED.value, hash=EXCLUDED.hash, changed=EXCLUDED.changed,
                      expires=EXCLUDED.expires, updated_at=EXCLUDED.updated_at""",
                (key, json.dumps(value, default=str), h, changed, time.time() + ttl, time.time()))
            self._conn.commit()
        cur.close()

    def entries(self) -> int:
        cur = self._cursor()
        cur.execute("SELECT COUNT(*) FROM pddiktiaw_cache")
        n = cur.fetchone()[0]
        cur.close()
        return int(n)


def _make_cache_backend() -> CacheBackend:
    backend = os.environ.get("PDDIKTIAW_CACHE_BACKEND", "memory").strip().lower()
    url = os.environ.get("PDDIKTIAW_CACHE_DB_URL", "").strip()
    if backend == "memory":
        return TTLCache()
    if not url:
        raise RuntimeError(f"PDDIKTIAW_CACHE_BACKEND={backend} requires PDDIKTIAW_CACHE_DB_URL")
    return SQLCache(url)


cache: CacheBackend = _make_cache_backend()


# ---------------------------------------------------------------------------
# Upstream client
# ---------------------------------------------------------------------------
# Upstream limit is 60 req/min. One request per second is exactly at the ceiling
# and is the whole reason this wrapper is safe to run against a government API.
_SEM = asyncio.Semaphore(MAX_CONCURRENCY)
_last_out = 0.0
_out_lock = asyncio.Lock()


async def _throttle() -> None:
    global _last_out
    async with _out_lock:
        wait = MIN_INTERVAL - (time.monotonic() - _last_out)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_out = time.monotonic()


_client: httpx.AsyncClient | None = None
_cffi: Any | None = None
_wreq: Any | None = None

# wreq pulls in its own header set per emulation; keep the picked browser current
# here. Emulation members are version-suffixed (Chrome136, Safari18, …).
WREQ_EMULATION = os.environ.get("PDDIKTIAW_WREQ_EMULATION", "Chrome136").strip()


def _url(path: str) -> str:
    return API_BASE + path


def get_client() -> Any:
    """Shared upstream client for the selected PDDIKTIAW_TRANSPORT.

    Each transport returns an object with an async `.request(method, url, json=…)`
    or `.get/.post`; `_request()` below normalises the response shape, because
    wreq's Response is NOT httpx-shaped (`.status` is a StatusCode, `.text()` and
    `.json()` are async methods, `.headers` is a HeaderMap returning bytes).
    """
    global _client, _cffi, _wreq
    if TRANSPORT == "curl_cffi":
        if _cffi is None:
            try:
                from curl_cffi.requests import AsyncSession
            except ImportError:
                raise RuntimeError(
                    "PDDIKTIAW_TRANSPORT=curl_cffi requires the curl_cffi package: "
                    "pip install curl_cffi  (or set PDDIKTIAW_TRANSPORT=httpx)"
                ) from None
            _cffi = AsyncSession(impersonate="chrome", headers=default_headers())
        return _cffi
    if TRANSPORT == "wreq":
        if _wreq is None:
            try:
                import wreq
            except ImportError:
                raise RuntimeError(
                    "PDDIKTIAW_TRANSPORT=wreq requires the wreq package: "
                    "pip install wreq  (or set PDDIKTIAW_TRANSPORT=httpx)"
                ) from None
            emu = getattr(wreq.Emulation, WREQ_EMULATION, None)
            _wreq = wreq.Client(emulation=emu) if emu is not None else wreq.Client()
        return _wreq
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            base_url=API_BASE,
            headers=default_headers(),
            timeout=25.0,
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=10),
        )
    return _client


def _hv(v: Any) -> str | None:
    """A header value → str. wreq's HeaderMap yields bytes; httpx/curl_cffi yield str."""
    if v is None:
        return None
    return v.decode("latin-1", "replace") if isinstance(v, bytes) else v


def _wreq_header(resp: Any, name: str) -> str | None:
    """Read one header from a wreq response."""
    return _hv(resp.headers.get(name))


async def _request(method: str, path: str, body: dict | None = None) -> tuple[int, str, dict, str | None]:
    """Perform one upstream request, normalised across transports.

    Returns (status, body_text, headers_as_str, cf_cache_status).
    Raises nothing for HTTP status — the caller decides what a status means.
    """
    url = _url(path)
    c = get_client()
    if TRANSPORT == "httpx":
        r = await c.request(method, url, json=body)
        return r.status_code, r.text, dict(r.headers), r.headers.get("cf-cache-status")
    if TRANSPORT == "curl_cffi":
        r = await c.request(method, url, json=body)
        return int(r.status_code), r.text, dict(r.headers), r.headers.get("cf-cache-status")
    # wreq
    if body is None:
        r = await c.get(url, headers=default_headers())
    else:
        r = await c.post(url, headers=default_headers(), json=body)
    text = await r.text()
    return r.status.as_int(), text, {}, _wreq_header(r, "cf-cache-status")


async def close_client() -> None:
    global _client, _cffi, _wreq
    if _cffi is not None:
        try:
            await _cffi.close()
        except Exception:
            pass
        _cffi = None
    if _wreq is not None:
        try:
            await _wreq.close()
        except Exception:
            try:
                await _wreq.__aexit__(None, None, None)
            except Exception:
                pass
        _wreq = None
    if _client is not None and not _client.is_closed:
        await _client.aclose()


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    await close_client()


def _upstream_error(status: int, body: str, path: str = "") -> HTTPException:
    """Map an upstream failure to something a caller can act on."""
    low = body.lower()
    if status == 403:
        return HTTPException(403, {"error": True, "code": 403,
                                   "detail": "upstream refused the request. This endpoint "
                                             "needs the Origin header (set automatically) — "
                                             "if you see this from the wrapper, the upstream "
                                             "changed; try PDDIKTIAW_TRANSPORT=curl_cffi."})
    if status == 404:
        detail: object = "route not found upstream (check the kind: all|mhs|dosen|pt|prodi)"
    elif status == 429:
        detail = "upstream rate limit hit (60/min). The wrapper throttles to 1 req/s."
    elif status == 500 and path.startswith("/api/detail/"):
        # Upstream 500s when the id does not decrypt — i.e. it came from a
        # different kind's search. Only the mahasiswa detail route exists.
        detail = ("upstream could not use that id (500). The detail route resolves "
                  "mahasiswa ids only — an id from a dosen/pt/prodi search will not "
                  "decrypt there. Use an id from a kind='mhs' search.")
    else:
        try:
            detail = json.loads(body)
        except Exception:
            detail = body[:300]
    if "cloudflare" in low or "just a moment" in low:
        detail = ("Cloudflare challenge. Set PDDIKTIAW_TRANSPORT=curl_cffi "
                  "(pip install curl_cffi) to impersonate a browser TLS fingerprint.")
    return HTTPException(status, {"error": True, "code": status, "detail": detail})


# Depth counter for `pages=N` expansion. While positive, `fetch()` skips the
# cache on reads: serving a cached sample mid-expansion would hand back the same
# 100 ids we already have, so the union would never grow. Writes still happen.
# ponytail: process-global, not per-request or per-task — "even strong" only.
# Make it a contextvar if concurrent searches ever need real isolation.
_CACHE_BYPASS = 0

# Single-flight: one in-flight upstream call per cache key. Measured: 10
# concurrent identical requests used to make 10 upstream calls (10x the
# latency and 10 slots of the 60/min budget for one answer). Now the first
# caller fetches and the rest await the same future.
_INFLIGHT: dict[str, asyncio.Future] = {}


async def _fetch_once(method: str, path: str, ttl: float,
                      body: dict | None) -> object:
    """One real upstream round trip + cache write. Raises on any failure."""
    async with _SEM:
        await _throttle()
        try:
            status, text, _headers, _cf = await _request(method, path, body)
        except httpx.TimeoutException as e:
            raise HTTPException(504, {"error": True, "code": 504,
                                      "detail": "upstream timeout"}) from e
        except Exception as e:
            if isinstance(e, HTTPException):
                raise
            raise HTTPException(502, {"error": True, "code": 502,
                                      "detail": f"upstream error ({TRANSPORT}): {e}"}) from e
        if status >= 400:
            raise _upstream_error(status, text, path)
        try:
            data = json.loads(text)
        except (UnicodeDecodeError, ValueError):
            data = {"status": "success", "data": None, "raw": text[:2000]}
    return data


async def fetch(method: str, path: str, ttl: float,
                body: dict | None = None,
                cache_key: str | None = None) -> object:
    """GET/POST upstream with throttle + cache + single-flight.

    Never caches an error (including a HTTP-200 body whose `status` is
    `"error"`). Concurrent callers asking for the same key share one upstream
    call: the leader writes the cache and every follower reads its result. A
    failed leader propagates the error to all followers and leaves nothing
    cached, so the next caller retries.
    """
    key = cache_key or f"{method} {path}"
    if _CACHE_BYPASS <= 0:
        hit = cache.get(key)
        if hit is not None:
            return hit

    flight = _INFLIGHT.get(key)
    if flight is not None:
        # Someone is already fetching this exact key — wait for their answer.
        return await asyncio.shield(flight)

    loop = asyncio.get_running_loop()
    flight = loop.create_future()
    _INFLIGHT[key] = flight
    try:
        data = await _fetch_once(method, path, ttl, body)
        if not isinstance(data, dict) or data.get("status") == "error":
            # Upstream signalled failure inside a 200 envelope — don't cache it.
            detail = (data or {}).get("message", "upstream returned an error envelope")
            raise HTTPException(502, {"error": True, "code": 502, "detail": detail})
        if _CACHE_BYPASS <= 0:
            cache.put(key, data, ttl)
    except BaseException as e:
        # Tell every follower too, then let the next caller retry.
        if not flight.done():
            flight.set_exception(e)
            flight.exception()          # mark retrieved; nobody may await it
        raise
    else:
        flight.set_result(data)
        return data
    finally:
        _INFLIGHT.pop(key, None)


# ---------------------------------------------------------------------------
# Query layer
# ---------------------------------------------------------------------------
def _records(payload: object, kind: str) -> list[dict]:
    """Flatten an upstream payload into a record list.

    Two shapes in play: a flat list (`enc/dosen`, and the bare per-kind routes)
    and the 4-key envelope ({mahasiswa, dosen, pt, prodi}) that every other
    `enc` segment returns. A no-match term gives the envelope with all four
    categories null. Handle both.
    """
    data = payload.get("data") if isinstance(payload, dict) else payload
    if data is None:
        return []
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        cats = ("mahasiswa", "dosen", "pt", "prodi") if kind == "all" else (
            ENVELOPE_KEY.get(kind),)
        out: list[dict] = []
        for cat in cats:
            for r in data.get(cat) or []:
                if isinstance(r, dict):
                    # Tag origin so a 4-category payload stays traceable.
                    out.append({**r, "_kind": cat} if kind == "all" else r)
        return out
    return []


def route_for(kind: str) -> str:
    """Upstream search route for a kind.

    `dosen` has a real per-kind route. The other kinds don't need one: the
    `enc` routes are all the same search-everything envelope apart from
    `dosen`, so pointing every one of them at `enc/all/{term}` and slicing the
    envelope locally is both simpler and guaranteed consistent. (Bare
    `/api/pencarian/all/` is 404 upstream; `/api/pencarian/mhs/…` works but is
    a *sample* of the whole index rather than a mahasiswa search, so the
    envelope is the better source for those three.)
    """
    if kind == "dosen":
        return "/api/pencarian/enc/dosen/{term}"
    return "/api/pencarian/enc/all/{term}"


# kind -> the envelope key its records live under.
ENVELOPE_KEY = {"mhs": "mahasiswa", "mahasiswa": "mahasiswa", "pt": "pt", "prodi": "prodi"}


async def search_kind(term: str, kind: str = "mhs", pages: int = 1,
                      limit: int | None = None,
                      ttl: float = 300.0) -> dict:
    """Search one kind, repeating the call `pages` times to widen coverage.

    Upstream ignores pagination and returns a fresh random sample of up to 100
    matches per call, so `pages>1` unions those samples by id. Returns
    {query, kind, count, pages, records}.
    """
    if kind not in KINDS:
        raise HTTPException(400, {"error": True, "code": 400,
                                  "detail": f"kind must be one of {', '.join(KINDS)}"})
    term = (term or "").strip()
    if not term:
        raise HTTPException(400, {"error": True, "code": 400,
                                  "detail": "a search term is required"})
    if kind == "all":
        path = "/api/pencarian/enc/all/" + _quote(term)
    elif kind == "dosen":
        path = "/api/pencarian/enc/dosen/" + _quote(term)
    else:
        # mhs / pt / prodi have no real per-kind search route — every enc
        # segment except `dosen` is the same search-everything envelope, so ask
        # for that once and slice it locally.
        path = "/api/pencarian/enc/all/" + _quote(term)

    seen: dict[str, dict] = {}

    def absorb(payload: object) -> None:
        for rec in _records(payload, kind):
            rid = str(rec.get("id") or _json_hash(rec))
            seen.setdefault(rid, rec)

    if kind == "dosen":
        # `enc/dosen` is a real per-kind route returning a flat lecturer list,
        # so it samples *lecturers* directly. Only here does "fewer than 100
        # rows" mean the match set is exhausted.
        for i in range(1, max(1, pages) + 1):
            payload = await fetch("GET", path, ttl=ttl,
                                  cache_key=f"GET {path}" if i == 1 else f"GET {path}#{i}")
            rows = _records(payload, kind)
            absorb(payload)
            if len(rows) < 100:
                break
        records = list(seen.values())
        if limit:
            records = records[:limit]
        return {"query": term, "kind": kind, "count": len(records),
                "pages": pages, "records": records}

    # mhs / pt / prodi / all all read the same 4-category envelope, which is
    # capped at 100 per category and re-drawn per request. One upstream call per
    # page therefore widens *all four* categories at once, so a page can only be
    # declared useless when every one of them contributed nothing new. (Breaking
    # on the first page because `pt` was full would starve `all`, while breaking
    # for `all` would cap a pt search at 100 forever — so the check is on the
    # union, not on one category.)
    # ponytail: needs a per-search cache bypass, hence the global below.
    global _CACHE_BYPASS
    total_pages = max(1, pages)
    if total_pages > 1:
        _CACHE_BYPASS += 1
    try:
        for i in range(total_pages):
            # A single-page search may be served from cache; expanding may not,
            # because the same URL returns a different draw each time. `#i` in
            # the key keeps pages from overwriting each other.
            payload = await fetch("GET", path, ttl=ttl,
                                  cache_key=f"GET {path}" if i == 0 else f"GET {path}#{i}")
            before = len(seen)
            absorb(payload)
            if len(seen) == before:
                break  # whole envelope was already-known ids: an empty draw
    finally:
        if total_pages > 1:
            _CACHE_BYPASS -= 1
    records = list(seen.values())
    if limit:
        records = records[:limit]
    return {"query": term, "kind": kind, "count": len(records),
            "pages": pages, "records": records}


def _quote(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="")


# ---------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------
app = FastAPI(
    title="pddiktiaw",
    version=__version__,
    description=__doc__.split("Ethics:")[0].strip(),
    lifespan=lifespan,
)


def _resp(data: object, ttl: float) -> JSONResponse:
    return JSONResponse(content=data, headers={"Cache-Control": f"public, max-age={int(ttl)}"})


@app.get("/", include_in_schema=False)
async def root():
    return {"name": "pddiktiaw", "version": __version__, "docs": "/docs",
            "upstream": API_BASE}


@app.get("/api/v1/health")
async def health() -> dict:
    """Liveness plus a live check of the upstream search route."""
    upstream = "unknown"
    try:
        await fetch("GET", "/api/pencarian/pt/univ", ttl=120, cache_key="GET health-probe")
        upstream = "ok"
    except HTTPException as e:
        upstream = f"error: {e.detail}"
    return {"status": "ok", "version": __version__, "upstream": upstream,
            "transport": TRANSPORT}


@app.get("/api/v1/cache/stats")
async def cache_stats() -> dict:
    return cache.stats()


@app.get("/api/v1/status")
async def status() -> dict:
    """Wrapper + upstream posture, including the caveats that matter."""
    return {
        "version": __version__,
        "upstream": API_BASE,
        "legacy_app_api": {"base": LEGACY_APP_API_BASE, "state": "decommissioned (NXDOMAIN)"},
        "transport": TRANSPORT,
        "auth": {"required": False,
                 "note": "no token or key; the detail route only checks the Origin header"},
        "throttle": {"min_interval_s": MIN_INTERVAL, "max_concurrency": MAX_CONCURRENCY,
                     "upstream_limit": "60 req/min"},
        "upstream_behaviour": {
            "pagination": "ignored — page/limit/offset/size all return up to 100 records",
            "sampling": "the returned 100 records are a random sample, re-drawn per request",
            "coverage": "use the `pages` parameter to union repeated samples by id",
            "detail_routes": ["POST /api/detail/mhs (only route that exists)"],
        },
        "kinds": list(KINDS),
    }


@app.get("/api/v1/dashboard")
async def dashboard() -> dict:
    """Wrapper + cache + upstream posture, and the route registry.

    One lightweight call (the health probe) — this is a status page, not a
    crawler. Use `/api/v1/search?pages=N` when you actually want coverage.
    """
    try:
        await fetch("GET", "/api/pencarian/pt/univ", ttl=120, cache_key="GET health-probe")
        upstream = "ok"
    except HTTPException as e:
        upstream = f"error: {e.detail}"

    total = cache.hits + cache.misses
    return {
        "status": "ok",
        "service": "pddiktiaw",
        "version": __version__,
        "uptime_seconds": int(time.time() - _START),
        "cache": {**cache.stats(), "hit_rate": round(cache.hits / total, 4) if total else None},
        "upstream": {"base": API_BASE, "state": upstream, "transport": TRANSPORT,
                     "throttle": {"min_interval_s": MIN_INTERVAL,
                                  "max_concurrency": MAX_CONCURRENCY}},
        "routes": [{"path": r.path, "methods": sorted(r.methods or [])}
                   for r in app.routes if getattr(r, "path", "").startswith("/api/v1")],
    }


@app.get("/api/v1/search")
async def api_search(
    q: str = Query(..., min_length=1, description="search term (name, institution, programme)"),
    kind: str = Query("mhs", description="all | mhs | dosen | pt | prodi"),
    pages: int = Query(1, ge=1, le=20,
                       description="repeat the call N times and union by id (upstream ignores pagination)"),
    limit: int | None = Query(None, ge=1, le=1000),
) -> JSONResponse:
    """Search students / lecturers / institutions / study programmes."""
    return _resp(await search_kind(q, kind, pages=pages, limit=limit), 300)


@app.get("/api/v1/mahasiswa")
async def api_mahasiswa(q: str = Query(..., min_length=1), pages: int = Query(1, ge=1, le=20),
                        limit: int | None = None) -> JSONResponse:
    return _resp(await search_kind(q, "mhs", pages=pages, limit=limit), 300)


@app.get("/api/v1/dosen")
async def api_dosen(q: str = Query(..., min_length=1), pages: int = Query(1, ge=1, le=20),
                    limit: int | None = None) -> JSONResponse:
    return _resp(await search_kind(q, "dosen", pages=pages, limit=limit), 300)


@app.get("/api/v1/pt")
async def api_pt(q: str = Query(..., min_length=1), pages: int = Query(1, ge=1, le=20),
                 limit: int | None = None) -> JSONResponse:
    """Higher-education institutions (perguruan tinggi)."""
    return _resp(await search_kind(q, "pt", pages=pages, limit=limit), 300)


@app.get("/api/v1/prodi")
async def api_prodi(q: str = Query(..., min_length=1), pages: int = Query(1, ge=1, le=20),
                    limit: int | None = None) -> JSONResponse:
    """Study programmes."""
    return _resp(await search_kind(q, "prodi", pages=pages, limit=limit), 300)


@app.get("/api/v1/detail/{person_id}")
async def api_detail(person_id: str) -> JSONResponse:
    """Full academic record for one **mahasiswa** id (from a search result).

    Only the mahasiswa detail route exists upstream. The id is the opaque
    72-character token returned as `id` by a search.
    """
    if len(person_id) < 20:
        raise HTTPException(400, {"error": True, "code": 400,
                                  "detail": "that does not look like a search id "
                                            "(expected an opaque ~72-char token)"})
    path = "/api/detail/mhs"
    payload = await fetch("POST", path, ttl=900, body={"id": person_id},
                          cache_key=f"POST {path} {person_id[:12]}…")
    return _resp(payload.get("data") or {}, 900)


# ---------------------------------------------------------------------------
# Python package layer — use pddiktiaw as a library, no server.
#   from pddiktiaw import PDDIKTI
#   api = PDDIKTI()
#   hit = await api.search("universitas", kind="pt")
#   rec = await api.detail(hit["records"][0]["id"])
# ---------------------------------------------------------------------------
class PDDIKTI:
    """Pythonic client for the PDDIKTI web API (no server needed).

    All methods are async and share the module-level cache, throttle and
    transport. Construct once, call many, `await api.close()` at exit.
    """

    def __init__(self, transport: str | None = None):
        if transport:
            global TRANSPORT
            TRANSPORT = transport

    async def close(self) -> None:
        await close_client()

    def stats(self) -> dict:
        """Cache hit/miss counters for this process."""
        return cache.stats()

    # --- raw passthrough ---
    async def get(self, path: str, ttl: float = 3600) -> object:
        """GET any upstream path, throttled + cached. `path` starts with /api/."""
        return await fetch("GET", path, ttl=ttl)

    async def post(self, path: str, body: dict, ttl: float = 900) -> object:
        """POST any upstream path with a JSON body, throttled + cached."""
        return await fetch("POST", path, ttl=ttl, body=body)

    # --- search ---
    async def search(self, q: str, kind: str = "mhs", pages: int = 1,
                     limit: int | None = None) -> dict:
        return await search_kind(q, kind, pages=pages, limit=limit)

    async def mahasiswa(self, q: str, pages: int = 1, limit: int | None = None) -> dict:
        return await search_kind(q, "mhs", pages=pages, limit=limit)

    async def dosen(self, q: str, pages: int = 1, limit: int | None = None) -> dict:
        return await search_kind(q, "dosen", pages=pages, limit=limit)

    async def pt(self, q: str, pages: int = 1, limit: int | None = None) -> dict:
        return await search_kind(q, "pt", pages=pages, limit=limit)

    async def prodi(self, q: str, pages: int = 1, limit: int | None = None) -> dict:
        return await search_kind(q, "prodi", pages=pages, limit=limit)

    async def search_all_kinds(self, q: str, pages: int = 1) -> dict:
        """Every kind for one term. One request per kind (4 total)."""
        out: dict[str, Any] = {"query": q, "kinds": {}}
        for kind in ("mhs", "dosen", "pt", "prodi"):
            res = await search_kind(q, kind, pages=pages)
            out["kinds"][kind] = res["records"]
        return out

    # --- detail ---
    async def detail(self, person_id: str) -> dict:
        """Full record for one mahasiswa id (opaque token from a search)."""
        path = "/api/detail/mhs"
        payload = await fetch("POST", path, ttl=900, body={"id": person_id},
                              cache_key=f"POST {path} {person_id[:12]}…")
        return payload.get("data") or {}

    # --- addressable building blocks ---
    # Upstream has no detail route for pt/prodi/dosen (only POST /api/detail/mhs),
    # so these resolve the query to ONE institution/lecturer/programme record
    # instead. `pt()` above stays the full, paginatable list.
    def _first(self, q: str, kind: str, exact: dict[str, Any]) -> Any:
        """Next-tick coroutine returning the first record matching `exact`."""
        async def go() -> dict | None:
            res = await search_kind(q, kind, pages=1)
            for rec in res["records"]:
                if all(str(rec.get(k, "")).strip().upper() == str(v).strip().upper()
                       for k, v in exact.items()):
                    return rec
            return res["records"][0] if res["records"] else None
        return go()

    async def pt_by_code(self, kode: str) -> dict | None:
        """Institution by its PDDIKTI code (e.g. "031067")."""
        return await self._first(kode, "pt", {"kode": kode})

    async def prodi_by_name(self, nama: str, pt: str | None = None) -> dict | None:
        """Study programme by name, optionally constrained to an institution."""
        exact = {"nama": nama}
        if pt:
            exact["pt"] = pt
        return await self._first(nama, "prodi", exact)

    async def dosen_by_nidn(self, nidn: str) -> dict | None:
        """Lecturer by NIDN (their national lecturer id)."""
        return await self._first(nidn, "dosen", {"nidn": nidn})


# ---------------------------------------------------------------------------
# Offline self-check
# ---------------------------------------------------------------------------
def self_check() -> int:
    assert TRANSPORT in TRANSPORTS, f"unknown PDDIKTIAW_TRANSPORT={TRANSPORT} (want {TRANSPORTS})"
    h = default_headers()
    # The Origin header is the only gate upstream applies — losing it 403s.
    assert h["Origin"] == API_BASE and h["Referer"] == API_BASE + "/", "origin/referer"
    assert "Mozilla" in h["User-Agent"]
    assert "x-recaptcha-token" not in {k.lower() for k in h}, \
        "no token header: it is not enforced upstream, so never send one"
    assert MIN_INTERVAL >= 1.0, "upstream allows 60/min — keep >= 1.0s"

    # Route mapping: `all`/`mhs`/`pt`/`prodi` all use the enc envelope (the only
    # route that returns mahasiswa records); `dosen` has a real per-kind list.
    assert route_for("all") == "/api/pencarian/enc/all/{term}"
    assert route_for("mhs") == "/api/pencarian/enc/all/{term}"
    assert route_for("dosen") == "/api/pencarian/enc/dosen/{term}"

    # Envelope flattening: enc/all returns 4 categories.
    env = {"status": "success", "data": {
        "mahasiswa": [{"id": "a", "nama": "x"}],
        "dosen": [{"id": "b"}], "pt": [{"id": "c"}], "prodi": [{"id": "d"}]}}
    rows = _records(env, "all")
    assert len(rows) == 4, f"envelope flattening: got {len(rows)}"
    assert {r["_kind"] for r in rows} == {"mahasiswa", "dosen", "pt", "prodi"}

    # Per-kind flat route.
    flat = {"status": "success", "data": [{"id": "1"}, {"id": "2"}]}
    assert len(_records(flat, "pt")) == 2

    # Envelope asked for a single kind picks that category (mhs -> mahasiswa).
    assert len(_records(env, "mhs")) == 1, "mhs must map to the mahasiswa key"

    # Empty result set is null upstream, not a list.
    assert _records({"status": "success", "data": None}, "mhs") == []

    # Detail response shape: `data` is the record dict.
    det = {"status": "success", "data": {"nama": "x", "nim": "1", "id_pt": "2"}}
    assert det.get("data") and "nim" in det["data"]

    # Cache.
    c = TTLCache()
    c.put("k", {"a": 1}, 100)
    assert c.get("k") == {"a": 1}
    c.put("e", 1, -1)
    assert c.get("e") is None
    assert cache.get("never-requested") is None

    # SQL cache (sqlite in-memory) + change detection.
    s = SQLCache("sqlite:///:memory:")
    s.put("k", {"a": 1}, 100)
    assert s.get("k") == {"a": 1}
    s.put("k", {"a": 2}, 100)                     # changed
    cur = s._cursor()
    cur.execute("SELECT changed FROM pddiktiaw_cache WHERE key = 'k'")
    assert cur.fetchone()[0] == 1, "change detection must flag a changed value"
    cur.close()
    s.put("k", {"a": 2}, 100)                     # same
    cur = s._cursor()
    cur.execute("SELECT changed FROM pddiktiaw_cache WHERE key = 'k'")
    assert cur.fetchone()[0] == 0, "same value must not flag changed"
    cur.close()

    # Error mapping.
    assert _upstream_error(403, "{}").status_code == 403
    assert _upstream_error(429, "{}").status_code == 429
    assert _upstream_error(404, "Not Found").status_code == 404

    # Routes registered.
    paths = {r.path for r in app.routes}
    for p in ("/api/v1/health", "/api/v1/search", "/api/v1/detail/{person_id}",
              "/api/v1/mahasiswa", "/api/v1/dosen", "/api/v1/pt", "/api/v1/prodi"):
        assert p in paths, f"missing route {p}"

    print(f"PASS: offline checks (transport={TRANSPORT}, origin+referer, no token header, "
          f"throttle={MIN_INTERVAL}s, route map, envelope flatten, cache, sqlcache, "
          f"error map, {len(paths)} routes)")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
_CLI_USAGE = """\
pddiktiaw — PDDIKTI API wrapper CLI

Usage:
  pddiktiaw [command] [args...]

Commands:
  mhs | mahasiswa <term>    Search students.        (default command)
  dosen <term>              Search lecturers.
  pt <term>                 Search institutions.
  prodi <term>              Search study programmes.
  all <term>                Search every kind at once.
  search <term> [--kind mhs|dosen|pt|prodi|all] [--pages N] [--limit N] [--json]
                            Same thing, with the kind as an option.
                            --pages N repeats the call and unions by id, because
                            upstream ignores pagination and samples randomly.
  detail <id> [--json]      Full record for one mahasiswa id (from a search).
  stats                     Cache hit/miss counters for this process.
  status                    Upstream auth model, throttle and known caveats.
  dashboard                 Version, uptime, cache and route registry.
  self                      Offline self-check (no network).
  serve | run               Start the HTTP server (default when no command).

Options:
  -h, --help                Show this help.
  --transport <httpx|curl_cffi|wreq>   Transport override.

Environment:
  PDDIKTIAW_TRANSPORT        httpx (default) | curl_cffi | wreq
  PDDIKTIAW_CACHE_BACKEND    memory (default) | sqlite | mysql | postgres
  PDDIKTIAW_CACHE_DB_URL     DSN when backend != memory

No credentials and no API key exist for this API — nothing to configure.
"""


# One-shot CLI commands that are just `search --kind …` in disguise.
_CLI_KIND_COMMANDS = {"mhs": "mhs", "mahasiswa": "mhs", "dosen": "dosen",
                      "pt": "pt", "prodi": "prodi", "all": "all"}


def _force_utf8_stdio() -> None:
    """Windows consoles default to cp1252, which mangles the em-dashes and box
    drawing in the help text — and can raise on the very first line. Fix once."""
    for stream in (sys.stdout, sys.stderr):
        try:
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure is not None:
                reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):  # not a TextIOWrapper (e.g. piped)
            pass


def _run_cli(args: list[str]) -> int:
    import argparse
    _force_utf8_stdio()
    if not args or args[0] in ("-h", "--help"):
        print(_CLI_USAGE)
        return 0

    global TRANSPORT
    if args and args[0] == "--transport":
        if len(args) < 2:
            print(f"error: --transport requires one of {', '.join(TRANSPORTS)}",
                  file=sys.stderr)
            return 1
        TRANSPORT = args[1].lower()
        args = args[2:]

    cmd, rest = args[0], args[1:]

    if cmd == "self":
        return self_check()
    if cmd in ("serve", "run"):
        import uvicorn
        uvicorn.run("pddiktiaw:app", host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
        return 0

    p = argparse.ArgumentParser(prog=f"pddiktiaw {cmd}", add_help=True)
    p.add_argument("term", nargs="?")
    p.add_argument("--kind", default="mhs")
    p.add_argument("--pages", type=int, default=1)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--json", action="store_true")
    ns, _ = p.parse_known_args(rest)

    # `mhs|mahasiswa|dosen|pt|prodi|all` are one-shot searches over a kind.
    kinds = _CLI_KIND_COMMANDS

    async def call():
        api = PDDIKTI()
        try:
            if cmd == "search":
                if not ns.term:
                    raise SystemExit("usage: pddiktiaw search <term>")
                return await api.search(ns.term, kind=ns.kind, pages=ns.pages,
                                        limit=ns.limit)
            if cmd in kinds:
                if not ns.term:
                    raise SystemExit(f"usage: pddiktiaw {cmd} <term>")
                return await api.search(ns.term, kind=kinds[cmd], pages=ns.pages,
                                        limit=ns.limit)
            if cmd == "detail":
                if not ns.term:
                    raise SystemExit("usage: pddiktiaw detail <id>")
                return await api.detail(ns.term)
            if cmd == "stats":
                return cache.stats()
            if cmd == "dashboard":
                return await dashboard()
            if cmd == "status":
                return await status()
            raise SystemExit(f"unknown command: {cmd}")
        finally:
            await api.close()

    try:
        data = asyncio.run(call())
    except HTTPException as e:
        print(f"error: {e.detail}", file=sys.stderr)
        return 1

    if ns.json or cmd in ("dashboard", "status", "stats"):
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0

    if cmd == "search" or cmd in kinds:
        print(f"{data['count']} record(s) for {data['query']!r} (kind={data['kind']})")
        for r in data["records"]:
            label = r.get("nama_pt") or r.get("pt") or r.get("nama") or ""
            extra = r.get("nim") or r.get("nidn") or r.get("kode") or r.get("jenjang") or ""
            print(f"  {r.get('nama','?'):<44} {extra:<16} {label}")
        return 0

    print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    return _run_cli(list(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
