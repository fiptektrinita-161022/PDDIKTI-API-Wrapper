# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

> Short version for agents: [`AGENTS.md`](./AGENTS.md). Full user docs: [`README.md`](./README.md).

## What this is

`pddiktiaw` wraps the **live PDDIKTI web console's own API** at
`pddikti.kemdiktisaintek.go.id` — Indonesia's national higher-education database
(students, lecturers, institutions, study programmes). Unofficial, unaffiliated,
MIT.

The whole product — FastAPI server, async library, CLI, cache, throttle, and
offline self-check — lives in **one file, `pddiktiaw.py`**. There is no package
directory. `api/index.py` is a two-line Vercel re-export of `pddiktiaw.app`.

## Commands

```bash
# dev
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
uvicorn pddiktiaw:app --port 8000          # -> http://localhost:8000/docs
python3 pddiktiaw.py serve                 # same thing (honours $PORT)

# test + self-check (both offline, no network)
python3 -m pytest tests/ -q                # 52 passed, 1 skipped
python3 -m pytest tests/test_pddiktiaw.py::test_records_maps_mhs_to_mahasiswa_key -q
python3 pddiktiaw.py self
python3 -m ruff check pddiktiaw.py tests/ scripts/

# live probes (hit the real upstream, respect the 1 req/s throttle)
python3 scripts/doc_examples.py            # re-run every documented example
python3 scripts/pencarian_probe.py         # re-verify the enc-route behaviour
python3 scripts/transport_bench.py         # compare the four HTTP transports
python3 scripts/scenarios.py               # real-life scenario audit (offline)
python3 scripts/scenarios.py --live        # ...including upstream scenarios
```

`pytest.ini` sets `pythonpath = .` plus `asyncio_default_fixture_loop_scope`; the
test file also does an explicit `sys.path.insert`, so it runs from anywhere.

## Architecture

Three layers in one module, in this order — read it top to bottom:

**1. Upstream client.** `get_client()` returns a shared per-transport client
(`httpx` default / `curl_cffi` / `wreq`, selected by `PDDIKTIAW_TRANSPORT`).
`_request()` normalises all three into `(status, body_text, headers, cf_cache_status)`
— needed because **wreq's Response is not httpx-shaped**: `.status` is a
`StatusCode`, `.text()`/`.json()` are async methods, `.headers` is a bytes-yielding
`HeaderMap`. `_hv()` decodes bytes→str. Any new transport work goes through
`_request()`/`_hv()`, never directly against a response object.

`fetch(method, path, ttl, body, cache_key)` is the single funnel for every
upstream call: cache lookup → semaphore (`MAX_CONCURRENCY=2`) → throttle →
`_request()` → map errors → cache put. It **never caches an error**, including a
HTTP-200 body whose `status` field is `"error"`.

**2. Query layer.** `search_kind(term, kind, pages, limit, ttl)`, `route_for()`
and `_records()`. `_records()` is where the two upstream payload shapes are
reconciled: a flat list (`enc/dosen`) vs. the 4-key envelope
(`mahasiswa`/`dosen`/`pt`/`prodi`) that every other `enc` segment returns. Note
the `mhs` → `mahasiswa` key remap; getting it wrong silently returns `[]` for
every student search (there is a test pinning exactly this).

**3. Surface.** FastAPI `app` (`/api/v1/...`) and the `PDDIKTI` async client
class both delegate to layer 2. They intentionally share module-level cache,
throttle and transport state — so **`PDDIKTI(transport=...)` mutates the global
`TRANSPORT`**, it does not create an isolated client.

`self_check()` is both `pddiktiaw self` and a pytest case; it asserts the
invariants below offline.

## Upstream facts that shape the code (all measured, not assumed)

These are pinned as tests + self-check assertions so a future upstream change
fails loudly instead of returning plausible wrong data. **Do not "fix" code that
looks odd against this list; the oddity is the upstream's.**

- **Pagination is ignored.** `page`/`limit`/`offset`/`size` all return up to 100
  records. There is no real paging.
- **The result set is a random sample, re-drawn per request.** Repeating an
  identical URL returns a *different* 100 ids. A single call is a sample, not a
  page. That is why `pages=N` exists: it repeats the call and unions by id
  (`search_kind`), which is the *only* way to see past ~100.
- **`GET /api/pencarian/all/<term>` is 404.** Use the `enc` routes.
- **The `enc` middle segment only matters for `dosen`.** Measured over 3 runs
  each: `enc/all`, `enc/mhs`, `enc/pt`, `enc/prodi` and even `enc/bogus` all
  return the *identical* 4-category envelope; `enc/dosen` returns a flat lecturer
  list. So `route_for("mhs"|"pt"|"prodi")` deliberately returns the `enc/all`
  path and `_records()` slices the right category. (The bare
  `/api/pencarian/mhs/<term>` route does exist, but it samples the *whole* index
  — only 21 of 100 `univ` hits were mahasiswa — so it is not a student search.)
  Re-verify live with `scripts/pencarian_probe.py`.
- **A no-match term returns the envelope with all four categories `null`** — not
  `data: null`, not `[]`. `_records()` handles all three shapes.
- **Only `POST /api/detail/mhs` exists.** There is no detail route for
  dosen/pt/prodi; an id from one of those searches `500`s there. `_upstream_error()`
  translates that into a message naming the cause, and the client offers
  `pt_by_code()` / `dosen_by_nidn()` / `prodi_by_name()` as query-to-record
  resolvers instead.
- **The only auth gate is the `Origin` header** (403 without it, 200 with it);
  `default_headers()` always sets it plus `Referer`. The `x-recaptcha-token` the
  web console sends is **not enforced** (missing/forged/empty all return identical
  bytes) — so never send one; a stale token could only hurt.
- **Rate limit is `60/min`.** `MIN_INTERVAL = 1.0` + `MAX_CONCURRENCY = 2` puts the
  wrapper exactly at the ceiling. The README's ethics section says do not lower
  it; the same rule is asserted in `self_check()`.
- **There is no aggregate statistics API.** "Statistik Pendidikan Tinggi" is a
  PDF publication on external hosts. Don't go looking for `/api/statistik/*`.

Consequence for tests and CLI: nothing here can correlate "record X was on page 2",
and no test should assume two identical requests return the same ids.

## Cache

`CacheBackend` → `TTLCache` (memory, default) or `SQLCache`
(sqlite/mysql/postgres, chosen via `PDDIKTIAW_CACHE_BACKEND` + `..._DB_URL`).
`SQLCache` stores a sha256 of the JSON and flips a `changed` column when a
re-fetch under the same key yields different content. sqlite uses `?`
placeholders and `ON CONFLICT(key)`; mysql/postgres use `%s` and `ON CONFLICT
(key)` (see the two SQL branches in `put()`).

`TTLCache` is bounded and self-reclaiming — both properties were added after
measuring the failure (see `scripts/scenarios.py`):

- `max_entries` (`PDDIKTIAW_CACHE_MAX_ENTRIES`, default 2048). Past the cap it
  evicts the nearest-to-expiry quarter. Without it, 50 000 distinct `q` values
  meant 50 000 live entries — a public deployment is trivially OOM-able.
- `sweep()` runs on every `put()`, so expired rows are reclaimed even if nobody
  re-reads them. `entries()` also reports live rows only; it used to count
  expired ones and mislead `/api/v1/cache/stats`.
- `put(key, value, ttl<=0)` is a no-op: a zero TTL means "don't cache", not
  "cache until the next monotonic tick".

`_INFLIGHT` gives `fetch()` **single-flight**: one upstream call per cache key,
with followers awaiting the leader's future. Measured: 10 concurrent identical
searches went from 10 upstream calls to 1. A failed leader sets the exception on
the future (and immediately retrieves it, so no "never retrieved" warning) and
caches nothing, so the next caller retries. `fetch()` is split into
`_fetch_once()` (the real round trip) + `fetch()` (cache, single-flight, bypass)
for exactly this reason.

Cache keys that must not be confused with a *fresh* request include an index
suffix: `search_kind` uses `GET {path}` for `pages` iteration 0 and
`GET {path}#{i}` for the rest.

**But distinct keys alone are not enough** — page 0's response is still a cache
*hit* for the next identical search, so `pages=N` would replay one sample N
times. While expanding, `search_kind` raises the module-global `_CACHE_BYPASS`,
which makes `fetch()` skip cache *reads* (writes still happen). Two rules follow:

- It is a global, not a contextvar — "even strong", not isolated. Keep the
  `try/finally` that decrements it; a leak silently disables the cache
  process-wide (`test_cache_bypass_counter_is_balanced` pins this).
- Only the first page of a single-page search may come from cache.

Both halves of this shipped broken once. `tests/test_pddiktiaw.py` now has six
`pages`-behaviour tests, five cache-bound tests and five single-flight tests.

## Measured failure modes (what `scripts/scenarios.py` guards)

Run it before claiming a change is safe: `python3 scripts/scenarios.py` (offline)
or `--live`. It covers the paths a happy-path test never touches, and each
finding it reports has a matching test above it.

Deliberately **not** fixed, with the reasoning, so nobody "fixes" them twice:

- `fetch()` is the only `cache.put()` caller and it stores only a dict whose
  `status != "error"`, so a `None` payload is unreachable. (`put(None, …)` would
  read back as a miss — real, but dead code.)
- Long search terms are percent-encoded into a single path segment by `_quote()`
  with `safe=""`, so `a/b`, `..%2f..%2f`, `?`, `#` and newlines cannot escape the
  segment. A raw-separator check in the harness flags nothing.

## Adding things

- **New endpoint** → add the route, then add its path to the `paths` assertion in
  both `self_check()` and `tests/test_pddiktiaw.py::test_routes_registered`. Same
  for a new env var documented in `.env.example` / README config table.
- **New transport** → add to `TRANSPORTS`, `get_client()`, `_request()`'s branch
  chain, and `close_client()`. The allowlist tuple is asserted in tests.
- **New CLI command** → `_CLI_USAGE` is the contract; a test asserts the
  documented commands exist. Per-kind commands live in `_CLI_KIND_COMMANDS`.
- Comments in this repo carry the *measurement* that justifies the code
  (`# measured: …`, `# ponytail: …`). Keep that convention — a claim without a
  measurement or a source is how this kind of wrapper goes wrong.

## Deploy

Docker (`Dockerfile` + `docker-compose.yml`, non-root uid 10001, healthcheck on
`/api/v1/health`), Fly.io (`fly.toml`, `sin` region), Vercel (`vercel.json` +
`api/index.py`; cold starts, per-instance cache), GHCR image built by
`.github/workflows/docker.yml`.

**CI is tag-only.** That workflow triggers on `v*` tags and manual dispatch —
there is no `on: push` for branches and no `on: pull_request`, so committing to
`main` starts nothing. Pushing a `v*` tag *is* the publish step, and moving a tag
flips its Release back to draft. Read [`.github/CI-NOTES.md`](.github/CI-NOTES.md)
before adding any workflow.

## Boundaries

The repo deliberately does **not** call `api.satudikti.id` — that host (the
Satudikti Android app's backend) is NXDOMAIN. `LEGACY_APP_API_BASE` and
`PDDIKTIAW_API_KEY` are kept only as historical markers so nobody re-derives the
dead path; neither is used.

Ethics, as stated in the README: search routes are aggregate; `detail()` resolves
one person's full academic record. Keep volumes low, keep the throttle, don't
build profiles of individuals.
