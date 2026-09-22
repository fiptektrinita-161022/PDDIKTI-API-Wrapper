# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.1.0] - 2026-09-22

### Performance

- **Single-flight de-duplication.** Concurrent callers asking for the same thing
  now share one upstream call. Measured before: 10 concurrent identical searches
  made **10** upstream calls — 10× the latency and 10 slots of the 60/min budget
  for one answer. Now: **1**. Different keys still run in parallel, and a failed
  flight propagates its error to every follower without caching anything.
- **Bounded memory cache.** `TTLCache` had no maximum, so a public deployment
  could be pushed to OOM by varying `q` (measured: 50 000 distinct terms → 50 000
  live entries). It now sweeps expired rows on write and evicts the
  nearest-to-expiry quarter past `PDDIKTIAW_CACHE_MAX_ENTRIES` (default 2048).
  Measured after: 20 000 distinct terms → ~1 800 entries.
- **`entries()` reports live rows.** It previously counted expired entries, so
  `/api/v1/cache/stats` over-reported how much was actually cached.
- **`ttl=0` no longer caches.** A non-positive TTL now means "don't cache";
  previously the value was a hit for the rest of the monotonic tick.

### Fixed

- **`pages=N` did not actually widen the result set.** Two independent causes,
  both found by auditing the README's own examples against live behaviour:
  1. the loop broke out after one page whenever a category returned a full 100
     rows, so `pages=N` was indistinguishable from `pages=1`;
  2. even with distinct cache keys, page 0's response was a cache *hit*, so
     `pages=N` replayed one sample N times. Expanding a search now sets
     `_CACHE_BYPASS`, making `fetch()` skip cache reads (writes still happen).
  Measured after the fix: `kind=pt&pages=3` → 300 records; `kind=all&pages=2`
  → 800.
- **`kind=mhs` returned the wrong records.** The bare route was
  `/api/pencarian/mhs/<term>`, which upstream serves as a *sample of the entire
  index* (21 of 100 hits for `univ` were actually institutions), not a
  mahasiswa search. `kind=mhs|pt|prodi` now all read the `enc/all` envelope and
  slice their own category, so `mhs` returns only students, `pt` only
  institutions, `prodi` only programmes.
- **`search_kind` stopped early with no results.** The `len(seen) <= 100 → break`
  guard fired on the first iteration when a sample deduped below 100. The
  "exhausted" signal is now per-branch: `dosen` (a real flat per-kind route)
  stops on a short page, while the envelope kinds stop only when a draw adds no
  new ids at all.
- **CLI hid the first line of help output** under the Windows console's default
  cp1252 codec. Stdout/stderr are now reconfigured to UTF-8 on startup.

### Added

- **Measured the `enc` route quirk** and pinned it: the middle path segment
  only matters for `dosen`. `enc/all`, `enc/mhs`, `enc/pt`, `enc/prodi` and even
  `enc/bogus` all return the identical 4-category envelope. `route_for()`
  exploits this; `scripts/pencarian_probe.py` re-verifies it live.
- **CLI per-kind commands**: `mhs` / `mahasiswa` / `dosen` / `pt` / `prodi` /
  `all` as first-class one-shot commands, plus `stats` and a reworked
  `dashboard` (version, uptime, cache, route registry).
- **Raw passthrough** on the library client: `await api.get(path, ttl=)` and
  `await api.post(path, body, ttl=)` for routes that aren't wrapped yet.
- **Addressable lookups** — there is no upstream detail route for pt/prodi/dosen,
  so these resolve a query to one record instead: `pt_by_code()`,
  `prodi_by_name()`, `dosen_by_nidn()`. Plus `api.stats()`.
- **`scripts/pencarian_probe.py`** — live regression probe for the route
  behaviour, alongside the existing `scripts/transport_bench.py`.
- **`AGENTS.md`** — agent/dev quick-start; **`CLAUDE.md`** — full engineering
  reference.
- **Six `pages`-behaviour regression tests** plus **5 cache-bound / 5
  single-flight tests** (52 offline checks total): union grows across kinds, a
  full page does not end the loop, an all-duplicate draw does, `dosen` stops on
  a short flat page, the cache bypass is actually used and balanced; the cache
  stays near its cap, reclaims expired rows, honours `ttl<=0` and the env cap;
  concurrent identical requests make one call, distinct keys don't coalesce, and
  a failed flight neither poisons the cache nor hangs its followers.
- **`scripts/scenarios.py`** — real-life scenario audit (bursts, repeated
  queries, concurrency, upstream outage, hostile terms, wrong-kind ids, HTTP
  validation, cache growth). Offline by default, `--live` for upstream runs.
- README rebuilt: why, benchmark, search semantics, endpoint table with live
  example responses, deploy options.

### Changed

- `_records()` no longer injects `_kind` into single-kind results (only `all`
  merges categories, so only `all` needs the tag).
- `/api/v1/dashboard` no longer makes four upstream calls per request; it now
  reports wrapper/cache/route state and one health probe.
- `pytest.ini` sets `asyncio_default_fixture_loop_scope` to silence the
  pytest-asyncio deprecation warning.
- Fixed `ruff` E741 in `scripts/transport_bench.py`; the tree is lint-clean.

## [1.0.0] - 2026-09

Initial release.

- Search students (`mhs`), lecturers (`dosen`), institutions (`pt`) and study
  programmes (`prodi`) over the public PDDIKTI web API.
- `POST /api/detail/mhs` for a full mahasiswa record.
- FastAPI server (Swagger at `/docs`), async library (`PDDIKTI`), one-shot CLI.
- Three selectable transports (`httpx`, `curl_cffi`, `wreq`), all measured
  working against the live upstream; `httpx` is the default because the
  upstream serves no Cloudflare challenge (`scripts/transport_bench.py`).
- TTL cache (memory) or SQL cache (sqlite/mysql/postgres) with sha256 change
  detection.
- Offline test suite and `pddiktiaw self` sanity check.

### Notes on upstream limits (measured, not assumed)

- Pagination is ignored server-side: `page`/`limit`/`offset`/`size` all return
  up to 100 records per call.
- Those 100 records are a **random sample**, re-drawn per request. The `pages`
  parameter repeats the call and unions by id to widen coverage.
- Rate limit is `60/min`, so the wrapper throttles to 1 request/second.
