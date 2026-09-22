#!/usr/bin/env python3
"""Offline test suite for pddiktiaw — no network, no server.

    python3 -m pytest tests/ -q

Everything asserted here is a fact measured against the live upstream (see
README "Upstream behaviour") pinned as a regression guard, so a future upstream
change fails loudly here instead of silently returning wrong data.
"""
import asyncio
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pddiktiaw  # noqa: E402
from pddiktiaw import (API_BASE, PDDIKTI, SQLCache, TTLCache, _hv, _records,  # noqa: E402
                      _upstream_error, default_headers, route_for)


# --- headers: the Origin header is the only upstream gate ------------------
def test_headers_carry_origin_and_referer():
    h = default_headers()
    assert h["Origin"] == API_BASE
    assert h["Referer"] == API_BASE + "/"


def test_headers_send_no_recaptcha_token():
    # Measured: the token the web console sends is NOT enforced upstream, so
    # sending one would be cargo cult — and a stale one might be worse than none.
    assert "x-recaptcha-token" not in {k.lower() for k in default_headers()}


def test_headers_use_browser_user_agent():
    assert "Mozilla" in default_headers()["User-Agent"]


# --- route mapping --------------------------------------------------------
def test_all_kind_uses_enc_envelope():
    # bare /api/pencarian/all/<term> is 404 upstream; the enc route works.
    assert route_for("all") == "/api/pencarian/enc/all/{term}"


@pytest.mark.parametrize("kind", ["mhs", "pt", "prodi"])
def test_mhs_pt_prodi_share_the_enc_envelope(kind):
    # Measured: every `enc` segment except `dosen` returns the SAME
    # search-everything envelope, so there is no reason to use a per-kind path.
    # The bare /api/pencarian/mhs/<term> route does exist but returns a sample
    # of the *whole* index, not a mahasiswa search — the envelope is correct.
    assert route_for(kind) == "/api/pencarian/enc/all/{term}"


def test_dosen_has_a_real_per_kind_route():
    # Measured: enc/dosen returns a flat lecturer list, not the envelope.
    assert route_for("dosen") == "/api/pencarian/enc/dosen/{term}"


# --- envelope flattening --------------------------------------------------
ENVELOPE = {"status": "success", "data": {
    "mahasiswa": [{"id": "a", "nama": "x"}],
    "dosen": [{"id": "b"}],
    "pt": [{"id": "c"}],
    "prodi": [{"id": "d"}],
}}


def test_records_flattens_all_kind_envelope():
    rows = _records(ENVELOPE, "all")
    assert len(rows) == 4
    assert {r["_kind"] for r in rows} == {"mahasiswa", "dosen", "pt", "prodi"}


def test_records_maps_mhs_to_mahasiswa_key():
    # Upstream's envelope key is "mahasiswa"; the kind is "mhs". Off-by-one here
    # silently returns [] for every mahasiswa search.
    assert len(_records(ENVELOPE, "mhs")) == 1


def test_records_handles_flat_list():
    flat = {"status": "success", "data": [{"id": "1"}, {"id": "2"}]}
    assert len(_records(flat, "pt")) == 2


def test_records_handles_null_data():
    # The upstream returns {"status":"success","data":null} for a no-match term.
    assert _records({"status": "success", "data": None}, "mhs") == []


def test_records_handles_all_null_envelope():
    # Measured no-match shape on enc routes: the envelope is present but every
    # category is null — not an empty list, not a missing key.
    null_env = {"status": "success", "data": {"mahasiswa": None, "dosen": None,
                                              "pt": None, "prodi": None}}
    for kind in ("all", "mhs", "dosen", "pt", "prodi"):
        assert _records(null_env, kind) == [], f"{kind} must yield no records"


def test_records_tags_kind_only_for_all():
    # `all` merges four categories, so each row keeps its origin; a single-kind
    # request must NOT have `_kind` injected into the caller's records.
    rows = _records(ENVELOPE, "all")
    assert {r["_kind"] for r in rows} == {"mahasiswa", "dosen", "pt", "prodi"}
    assert all("_kind" not in r for r in _records(ENVELOPE, "pt"))


def test_records_ignores_non_dict_rows():
    assert _records({"data": [{"id": "1"}, "junk", None]}, "pt") == [{"id": "1"}]


# --- error mapping --------------------------------------------------------
def test_error_mapping_status_codes():
    assert _upstream_error(403, "{}").status_code == 403
    assert _upstream_error(429, "{}").status_code == 429
    assert _upstream_error(404, "Not Found").status_code == 404
    assert _upstream_error(500, "{}").status_code == 500


def test_detail_500_explains_mahasiswa_only():
    # A dosen/pt/prodi id POSTed to the mahasiswa detail route 500s upstream.
    # The message must say so, or the caller has no idea why.
    e = _upstream_error(500, "{}", "/api/detail/mhs")
    assert "mahasiswa" in json.dumps(e.detail).lower()


def test_cloudflare_message_mentions_transport():
    e = _upstream_error(403, "<html>Just a moment...</html>")
    assert "curl_cffi" in json.dumps(e.detail)


# --- cache ----------------------------------------------------------------
def test_ttl_cache_hit_and_expiry():
    c = TTLCache()
    c.put("k", {"a": 1}, 100)
    assert c.get("k") == {"a": 1}
    c.put("e", 1, -1)
    assert c.get("e") is None
    assert c.get("never") is None


def test_ttl_cache_stats():
    c = TTLCache()
    c.put("k", 1, 100)
    c.get("k")
    c.get("missing")
    s = c.stats()
    assert s["hits"] == 1 and s["misses"] == 1 and s["hit_rate"] == 0.5


def test_sql_cache_roundtrip_and_change_detection():
    s = SQLCache("sqlite:///:memory:")
    s.put("k", {"a": 1}, 100)
    assert s.get("k") == {"a": 1}

    s.put("k", {"a": 2}, 100)                       # value changed
    cur = s._cursor()
    cur.execute("SELECT changed FROM pddiktiaw_cache WHERE key = 'k'")
    assert cur.fetchone()[0] == 1
    cur.close()

    s.put("k", {"a": 2}, 100)                       # same value
    cur = s._cursor()
    cur.execute("SELECT changed FROM pddiktiaw_cache WHERE key = 'k'")
    assert cur.fetchone()[0] == 0
    cur.close()


def test_sql_cache_expiry():
    s = SQLCache("sqlite:///:memory:")
    s.put("k", {"a": 1}, -1)
    assert s.get("k") is None


# --- search semantics: `pages` must actually widen the result set -------------
# Upstream ignores pagination and re-draws a random sample per request, so
# `pages=N` is the ONLY way past ~100 records. These tests assert the union
# really grows — an earlier build broke out of the loop after one page and
# silently returned 100.
def _fake_sample(ids, category="pt"):
    """A payload shaped like the live 4-category envelope."""
    return {"status": "success",
            "data": {"mahasiswa": [], "dosen": [], "prodi": [],
                     category: [{"id": i, "nama": i} for i in ids]}}


# kind -> the envelope category its records are read from.
ENVELOPE_CATEGORY = {"mhs": "mahasiswa", "pt": "pt", "prodi": "prodi", "all": "pt"}


@pytest.mark.parametrize("kind", ["pt", "mhs", "prodi", "all"])
def test_pages_unions_fresh_samples(monkeypatch, kind):
    # Every fetch returns a brand-new disjoint sample, as the real upstream does.
    calls = {"n": 0}

    async def fake_fetch(method, path, ttl, body=None, cache_key=None):
        calls["n"] += 1
        base = calls["n"] * 1000
        return _fake_sample([str(base + i) for i in range(100)],
                            ENVELOPE_CATEGORY[kind])

    monkeypatch.setattr(pddiktiaw, "fetch", fake_fetch)
    res = asyncio.run(pddiktiaw.search_kind("x", kind, pages=3))
    assert res["count"] == 300, f"pages=3 must union 3 samples, got {res['count']}"


def test_pages_keeps_a_full_first_page(monkeypatch):
    # A full 100-row page is NOT exhaustion: for the envelope kinds the page is
    # a sample of everything, so the loop must not stop after one page.
    calls = {"n": 0}

    async def fake_fetch(method, path, ttl, body=None, cache_key=None):
        calls["n"] += 1
        return _fake_sample([str(i) for i in range(100)])

    monkeypatch.setattr(pddiktiaw, "fetch", fake_fetch)
    res = asyncio.run(pddiktiaw.search_kind("x", "pt", pages=2))
    assert calls["n"] == 2, "a full page must not end the loop"
    assert res["count"] == 100, "identical ids must dedupe, not duplicate"


def test_pages_stops_when_a_draw_adds_nothing(monkeypatch):
    # A sample whose ids are all already known = an empty draw upstream: stop,
    # rather than burning the remaining pages on a term that is exhausted.
    calls = {"n": 0}

    async def fake_fetch(method, path, ttl, body=None, cache_key=None):
        calls["n"] += 1
        return _fake_sample(["dup"] * 100)

    monkeypatch.setattr(pddiktiaw, "fetch", fake_fetch)
    res = asyncio.run(pddiktiaw.search_kind("x", "pt", pages=5))
    assert calls["n"] == 2, "second draw added nothing new -> stop there"
    assert res["count"] == 1


def test_dosen_stops_on_a_short_flat_page(monkeypatch):
    # `enc/dosen` IS a real per-kind flat list, so <100 rows means exhausted.
    calls = {"n": 0}

    async def fake_fetch(method, path, ttl, body=None, cache_key=None):
        calls["n"] += 1
        return {"status": "success",
                "data": [{"id": "d1", "nama": "A", "nidn": "1"}]}

    monkeypatch.setattr(pddiktiaw, "fetch", fake_fetch)
    res = asyncio.run(pddiktiaw.search_kind("x", "dosen", pages=5))
    assert calls["n"] == 1, "a short flat page means the match set is exhausted"
    assert res["count"] == 1


def test_pages_expansion_bypasses_the_cache(monkeypatch):
    # The real cache would serve page 0's sample again and the union would never
    # grow, so a multi-page search must skip cache reads. A memory backend makes
    # this observable: the second identical fetch must still hit upstream.
    seen = []

    async def fake_fetch(method, path, ttl, body=None, cache_key=None):
        seen.append(cache_key)
        return _fake_sample([cache_key or "k"])

    monkeypatch.setattr(pddiktiaw, "fetch", fake_fetch)
    asyncio.run(pddiktiaw.search_kind("x", "pt", pages=3))
    assert len(seen) == 3, f"three pages must mean three fetches, got {seen}"


def test_cache_bypass_counter_is_balanced(monkeypatch):
    # It is a global; leaking it would silently disable the cache process-wide.
    async def fake_fetch(method, path, ttl, body=None, cache_key=None):
        return _fake_sample(["1"])

    monkeypatch.setattr(pddiktiaw, "fetch", fake_fetch)
    assert pddiktiaw._CACHE_BYPASS == 0
    asyncio.run(pddiktiaw.search_kind("x", "pt", pages=3))
    assert pddiktiaw._CACHE_BYPASS == 0, "counter leaked"
def test_hv_decodes_bytes_headers():
    # wreq's HeaderMap yields bytes; httpx yields str. Both must work.
    assert _hv(b"cloudflare") == "cloudflare"
    assert _hv("cloudflare") == "cloudflare"
    assert _hv(None) is None


def test_wreq_emulation_target_exists():
    # The default emulation name must exist in the installed wreq, or the client
    # silently falls back to no fingerprinting.
    wreq = pytest.importorskip("wreq")
    assert hasattr(wreq.Emulation, pddiktiaw.WREQ_EMULATION), \
        f"{pddiktiaw.WREQ_EMULATION} not in wreq.Emulation"


def test_transport_allowlist():
    assert pddiktiaw.TRANSPORTS == ("httpx", "curl_cffi", "wreq")


def test_self_check_rejects_unknown_transport(monkeypatch):
    monkeypatch.setattr(pddiktiaw, "TRANSPORT", "nope")
    with pytest.raises(AssertionError):
        pddiktiaw.self_check()


# --- cache bounding: a public endpoint must not grow memory without limit ----
def test_ttl_cache_is_bounded():
    # Measured before this guard: 50k distinct `q=` values -> 50k live entries.
    c = TTLCache(max_entries=256)
    for i in range(20_000):
        c.put(f"term-{i}", {"i": i}, ttl=300)
    assert c.entries() <= 256 * 1.25, "cache must stay near its cap"
    assert c.evictions > 0, "evictions must be counted so stats can report them"


def test_ttl_cache_reclaims_expired_entries():
    c = TTLCache(max_entries=64)
    for i in range(2000):
        c.put(f"e-{i}", i, ttl=0.001)
    time.sleep(0.01)
    assert c.entries() <= 80, "expired entries must be reclaimed without a get()"


def test_ttl_cache_zero_ttl_does_not_cache():
    # A non-positive TTL means "don't cache": storing it would make it a hit for
    # the rest of the monotonic tick.
    c = TTLCache()
    c.put("k", "v", ttl=0)
    assert c.get("k") is None
    c.put("k2", "v", ttl=-5)
    assert c.get("k2") is None


def test_cache_cap_is_env_configurable(monkeypatch):
    monkeypatch.setenv("PDDIKTIAW_CACHE_MAX_ENTRIES", "32")
    assert TTLCache().max_entries == 32
    monkeypatch.delenv("PDDIKTIAW_CACHE_MAX_ENTRIES")
    assert TTLCache().max_entries == TTLCache._DEFAULT_MAX


# --- single-flight: concurrent identical requests share one upstream call ----
def test_concurrent_identical_requests_hit_upstream_once():
    # Measured before this guard: 10 concurrent identical searches -> 10 calls,
    # i.e. 10x the latency and 10 slots of the 60/min budget for one answer.
    calls = {"n": 0}
    real = pddiktiaw._request

    async def slow_request(method, path, body=None):
        calls["n"] += 1
        await asyncio.sleep(0.05)          # long enough for others to pile up
        return 200, '{"status":"success","data":[{"id":"x"}]}', {}, None

    async def go():
        pddiktiaw.cache = TTLCache()
        pddiktiaw._INFLIGHT.clear()
        pddiktiaw._request = slow_request
        try:
            results = await asyncio.gather(*[pddiktiaw.search_kind("same", "pt")
                                             for _ in range(10)])
            assert all(r["count"] == 1 for r in results)
        finally:
            pddiktiaw._request = real
            pddiktiaw._INFLIGHT.clear()

    asyncio.run(go())
    assert calls["n"] == 1, f"expected 1 upstream call, got {calls['n']}"


def test_different_keys_are_not_coalesced():
    # Single-flight must key on the cache key, not serialise everything.
    calls = {"n": 0}
    real = pddiktiaw._request

    async def slow_request(method, path, body=None):
        calls["n"] += 1
        await asyncio.sleep(0.02)
        return 200, '{"status":"success","data":[{"id":"x"}]}', {}, None

    async def go():
        pddiktiaw.cache = TTLCache()
        pddiktiaw._INFLIGHT.clear()
        pddiktiaw._request = slow_request
        try:
            await asyncio.gather(*[pddiktiaw.search_kind(f"t{i}", "pt")
                                   for i in range(5)])
        finally:
            pddiktiaw._request = real
            pddiktiaw._INFLIGHT.clear()

    asyncio.run(go())
    assert calls["n"] == 5, f"5 distinct terms must make 5 calls, got {calls['n']}"


def test_failed_flight_does_not_poison_later_callers():
    # A leader that fails must clear the in-flight slot and cache nothing.
    real = pddiktiaw._request
    state = {"fail": True}

    async def flaky(method, path, body=None):
        if state["fail"]:
            raise ConnectionError("transient")
        return 200, '{"status":"success","data":[{"id":"ok"}]}', {}, None

    async def go():
        pddiktiaw.cache = TTLCache()
        pddiktiaw._INFLIGHT.clear()
        pddiktiaw._request = flaky
        try:
            with pytest.raises(HTTPException):
                await pddiktiaw.search_kind("recover", "pt")
            assert not pddiktiaw._INFLIGHT, "failed flight must be cleared"
            assert pddiktiaw.cache.entries() == 0, "failure must not be cached"
            state["fail"] = False
            res = await pddiktiaw.search_kind("recover", "pt")
            assert res["count"] == 1, "a retry after a transient failure must work"
        finally:
            pddiktiaw._request = real
            pddiktiaw._INFLIGHT.clear()

    asyncio.run(go())


def test_failed_flight_propagates_to_followers():
    # Concurrent followers must see the leader's error, not hang or get None.
    real = pddiktiaw._request

    async def boom(method, path, body=None):
        await asyncio.sleep(0.03)
        raise ConnectionError("down")

    async def go():
        pddiktiaw.cache = TTLCache()
        pddiktiaw._INFLIGHT.clear()
        pddiktiaw._request = boom
        try:
            results = await asyncio.gather(
                *[pddiktiaw.search_kind("x", "pt") for _ in range(5)],
                return_exceptions=True)
            assert all(isinstance(r, HTTPException) for r in results), \
                f"every follower must get the error, got {results}"
        finally:
            pddiktiaw._request = real
            pddiktiaw._INFLIGHT.clear()

    asyncio.run(go())


# --- client surface -------------------------------------------------------
def test_client_has_raw_passthrough():
    # mdlaw-style escape hatch for endpoints not wrapped yet.
    api = PDDIKTI()
    for m in ("get", "post", "stats"):
        assert callable(getattr(api, m)), f"missing {m}"
    assert isinstance(api.stats(), dict)


def test_client_has_addressable_helpers():
    # No upstream detail route exists for pt/prodi/dosen, so these resolve a
    # query to one record instead. They must be async callables.
    api = PDDIKTI()
    for m in ("pt_by_code", "prodi_by_name", "dosen_by_nidn"):
        assert asyncio.iscoroutinefunction(getattr(api, m)), f"{m} must be async"


# --- throttle -------------------------------------------------------------
def test_throttle_respects_upstream_limit():
    # Upstream allows 60/min. Anything below 1 req/s can trip the limit.
    assert pddiktiaw.MIN_INTERVAL >= 1.0


# --- surface --------------------------------------------------------------
def test_routes_registered():
    paths = {r.path for r in pddiktiaw.app.routes}
    for p in ("/api/v1/health", "/api/v1/status", "/api/v1/search",
              "/api/v1/detail/{person_id}", "/api/v1/mahasiswa", "/api/v1/dosen",
              "/api/v1/pt", "/api/v1/prodi", "/api/v1/cache/stats",
              "/api/v1/dashboard"):
        assert p in paths, f"missing route {p}"


# --- CLI surface ----------------------------------------------------------
def test_cli_help_lists_kind_commands():
    # The per-kind commands are the mdlaw-style one-shot shortcuts.
    usage = pddiktiaw._CLI_USAGE
    for cmd in ("mhs", "dosen", "pt", "prodi", "all", "detail", "stats", "self"):
        assert cmd in usage, f"CLI help must document `{cmd}`"


def test_cli_kind_commands_route_to_the_right_kind():
    # `pddiktiaw pt universitas` must be equivalent to `search --kind pt`,
    # including the default (no command) case, which is `mhs`.
    assert pddiktiaw._CLI_KIND_COMMANDS["pt"] == "pt"
    assert pddiktiaw._CLI_KIND_COMMANDS["mahasiswa"] == "mhs"


def test_cli_unknown_command_exits_nonzero():
    with pytest.raises(SystemExit):
        pddiktiaw._run_cli(["definitely-not-a-command"])


def test_library_client_is_async():
    api = PDDIKTI()
    for m in ("search", "mahasiswa", "dosen", "pt", "prodi", "detail",
              "search_all_kinds", "close"):
        assert asyncio.iscoroutinefunction(getattr(api, m)), f"{m} must be async"


def test_search_rejects_bad_kind_without_network():
    async def go():
        with pytest.raises(Exception):
            await pddiktiaw.search_kind("x", kind="bogus")
    asyncio.run(go())


# --- client-side self-check ----------------------------------------------
def test_offline_self_check_passes():
    assert pddiktiaw.self_check() == 0
