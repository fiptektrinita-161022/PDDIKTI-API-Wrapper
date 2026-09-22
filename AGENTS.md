# pddiktiaw — Agent Instructions

`pddiktiaw` is a single-file FastAPI wrapper over the PDDIKTI web console's own
JSON API (`pddikti.kemdiktisaintek.go.id`) — Indonesia's national
higher-education database. One Python file (`pddiktiaw.py`), no build step.
This file tells an AI agent (or any new developer) how to get it running and
what to watch out for.

> The full engineering reference is [`CLAUDE.md`](./CLAUDE.md). This file is the
> short version.

## Quick start (local)

```bash
cd PDDIKTI-API-Wrapper

# 1. Create venv & install
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 2. Run
uvicorn pddiktiaw:app --port 8000
# → http://localhost:8000/docs
```

That's it. **No API key, no account, no database, no migrations, no env var
required.** The default cache is in-memory.

## Verify it works

```bash
# health + one data endpoint
curl http://localhost:8000/api/v1/health
curl "http://localhost:8000/api/v1/pt?q=universitas&limit=5"

# offline self-check (no network, no server needed)
python3 pddiktiaw.py self

# full test suite (offline)
python3 -m pytest tests/ -q      # expect: 52 passed, 1 skipped
```

## Project layout

```
pddiktiaw.py            # the entire API (config, client, cache, routes, CLI)
tests/test_pddiktiaw.py # 52 offline checks (no network)
scripts/
  doc_examples.py       # live probe: re-run every documented example
  pencarian_probe.py    # live probe: re-verify the enc-route behaviour
  transport_bench.py    # live probe: compare the four HTTP transports
  scenarios.py          # real-life scenario audit (offline; --live for upstream)
api/index.py            # Vercel serverless entrypoint
vercel.json             # Vercel config
Dockerfile              # python:3.12-slim, non-root
fly.toml                # Fly.io config
requirements.txt        # pinned for deploys (pyproject has >= bounds)
.env.example            # all env vars documented
pytest.ini              # pythonpath = .
CLAUDE.md               # full agent/dev reference
```

## Environment variables

| Var | Purpose | Required | Default |
|---|---|---|---|
| `PDDIKTIAW_TRANSPORT` | `httpx` (default) · `curl_cffi` · `wreq` | no | `httpx` |
| `PDDIKTIAW_WREQ_EMULATION` | wreq emulation target | no | `Chrome136` |
| `PDDIKTIAW_CACHE_BACKEND` | `memory` \| `sqlite` \| `mysql` \| `postgres` | no | `memory` |
| `PDDIKTIAW_CACHE_DB_URL` | DSN for SQL backends | only if backend ≠ memory | — |
| `PDDIKTIAW_CACHE_MAX_ENTRIES` | Memory-backend entry cap | no | `2048` |
| `PDDIKTIAW_API_KEY` | **does nothing** — historical marker only | no | — |

## How it works (the 30-second version)

- **Upstream**: the PDDIKTI React console's own JSON API on the same host.
  `default_headers()` reproduces the console's header scheme. The `Origin`
  header is load-bearing on the detail POST (403 without it).
- **Auth: there is none.** `POST /api/detail/mhs` 403s without `Origin` and
  200s with it; the `x-recaptcha-token` the console sends is **not enforced**
  (missing, forged and empty tokens return byte-identical bytes). Never send it.
- **Transport**: default `httpx`. The upstream serves **no Cloudflare
  challenge** — plain httpx, curl_cffi, primp and wreq all returned 4/4 HTTP 200
  with no `cf-mitigated` (`scripts/transport_bench.py`). Impersonation buys
  nothing today; the others stay selectable for when it does.
- **Throttle**: 1 req/s, 2 concurrent — exactly the upstream's own
  `ratelimit-limit: 60` per 60 s. Never remove this.
- **Cache**: `TTLCache` (memory) or `SQLCache` (sqlite/mysql/postgres). Stored
  responses carry a sha256 hash; on TTL expiry the upstream is re-fetched and
  the hash compared → `changed=1` when the payload really changed.
- **Search**: `pages=N` repeats the call and unions samples by id. That is the
  *only* way past ~100 records — see below.

## Upstream facts you must not "fix"

Measured, pinned in tests. Code that looks wrong against this list is not wrong.

- **Pagination is ignored.** `page`/`limit`/`offset`/`size` all return up to 100
  records. There is no real paging.
- **The result set is a random sample, re-drawn per request.** Repeating an
  identical URL returns a *different* 100 ids. A single call is a sample, not a
  page one. `pages=N` is the workaround — do not replace it with `?page=`.
- **`/api/pencarian/all/<term>` is 404.** Use the `enc` routes.
- **The `enc` middle segment only matters for `dosen`.** `enc/all`, `enc/mhs`,
  `enc/pt`, `enc/prodi` and even `enc/bogus` all return the identical 4-category
  envelope (`{mahasiswa, dosen, pt, prodi}`). `enc/dosen` returns a flat lecturer
  list. A no-match term returns the envelope with all four categories `null`.
  `route_for()` exploits this — re-verify with `scripts/pencarian_probe.py`.
- **Only `POST /api/detail/mhs` exists.** No detail route for dosen/pt/prodi;
  those ids `500` there. Use `pt_by_code()` / `dosen_by_nidn()` /
  `prodi_by_name()` to resolve a query to a single record instead.
- **No aggregate statistics API.** "Statistik Pendidikan Tinggi" is published as
  PDFs on external hosts, not as an API resource. Don't hunt for it.

## Conventions & pitfalls

- **Don't remove the throttle or the cache.** 1 req/s is the upstream's own
  ceiling.
- **Don't change the header scheme** unless the console changes. If endpoints
  start 403ing, `default_headers()` at the top of `pddiktiaw.py` is the single
  place to update.
- **No API key in source** — there is no key to embed. `API_KEY` exists only as a
  dead marker for the decommissioned `api.satudikti.id` host.
- **Cache keys must not replay a sampling endpoint.** `search_kind()` uses
  `GET {path}` for page 0 and `GET {path}#{i}` for the rest — a naive shared key
  would make `pages=N` return N copies of one sample. Distinct keys alone are not
  enough either: expanding a search sets `_CACHE_BYPASS`, which makes `fetch()`
  skip cache *reads* so pages are genuinely fresh draws. Don't remove the
  `try/finally` around it — it is a global, and leaking it disables the cache
  process-wide.
- **Run `python3 pddiktiaw.py self` and `python3 -m pytest tests/ -q`** before
  committing. Both are offline and fast.
- **Keep tests offline.** `tests/` must never hit the network. Live checks go in
  `scripts/`.
- **CI does not run on commits.** `.github/workflows/docker.yml` fires only on a
  `v*` tag or manual dispatch — pushing to `main` starts nothing. Don't push a
  `v*` tag unless you mean to publish a container image. See
  [`.github/CI-NOTES.md`](.github/CI-NOTES.md).
- **Single-file rule** — new endpoints go in `pddiktiaw.py` unless there's a real
  reason to split. Avoid adding dependencies; `fastapi` + `httpx` + stdlib cover
  99% of needs. Optional transports / DB drivers stay optional.
- **Adding a route** means updating the path assertion in **both**
  `self_check()` and `test_routes_registered`. Adding a transport means
  `TRANSPORTS`, `get_client()`, `_request()` and `close_client()`.
- **Comments carry the measurement** (`# measured: …`, `# ponytail: …`). Keep
  that convention — a claim without a measurement is how this kind of wrapper
  goes wrong.

## Ethics (not optional)

This is a public government database holding personal academic records.
`detail()` resolves **one person's** full record. Keep volumes low, keep the
throttle, and don't use it to build profiles of individuals.

## Deploy

- **Fly.io**: `fly.toml` included → `fly launch --no-deploy && fly deploy`.
- **Vercel**: `api/index.py` + `vercel.json` included. Cold starts (~2–5 s) and a
  per-instance ephemeral cache — fine for demos, not latency-critical use.
- **Docker**: `docker build -t pddiktiaw . && docker run -p 8000:8000 pddiktiaw`
- **GHCR**: `.github/workflows/docker.yml` builds on `v*` tags or manual dispatch.
