"""Real-life scenario audit: performance + bug hunting under realistic use.

    python3 scripts/scenarios.py            # offline scenarios only
    python3 scripts/scenarios.py --live     # + scenarios that hit the upstream

Realistic use is NOT "one clean request". It is: bursts, repeated identical
queries, concurrent callers, upstream outages, a term that matches nothing, a
huge term, an id from the wrong kind, and a long-running process where memory
must not grow without bound. This script exercises those and reports findings.
"""

import argparse
import asyncio
import gc
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pddiktiaw as P  # noqa: E402
from fastapi import HTTPException  # noqa: E402

FINDINGS: list[tuple[str, str]] = []


def finding(severity: str, text: str) -> None:
    FINDINGS.append((severity, text))
    print(f"      [{severity}] {text}")


def section(name: str) -> None:
    print(f"\n=== {name} ===")


# --------------------------------------------------------------------------
# Scenario 1: memory growth in a long-running process
# --------------------------------------------------------------------------
def scenario_memory_growth() -> None:
    section("1. long-running process: does the TTL cache leak?")
    c = P.TTLCache()
    for i in range(10_000):
        c.put(f"key-{i}", {"data": list(range(50))}, ttl=30)
    print(f"      entries after 10k live inserts: {c.entries()} "
          f"(cap {c.max_entries})")
    # Expire everything, then keep writing. A cache that never reclaims would
    # keep growing; a bounded one must hold near the cap.
    for i in range(10_000):
        c.put(f"exp-{i}", "x", ttl=0.001)
    after = c.entries()
    print(f"      entries after 10k more (short TTL): {after} "
          f"| evictions: {c.evictions}")
    if after > c.max_entries * 1.25:
        finding("HIGH", f"cache grew to {after} past its {c.max_entries} cap — "
                        "expired entries are not being reclaimed")
    else:
        print(f"      bounded correctly (<= {int(c.max_entries * 1.25)})")

    # Long-running process: many distinct terms, then check it still holds.
    c2 = P.TTLCache(max_entries=256)
    for i in range(20_000):
        c2.put(f"term-{i}", i, ttl=300)
    if c2.entries() > 256 * 1.25:
        finding("HIGH", f"20k distinct terms -> {c2.entries()} entries "
                        f"(cap 256): unbounded memory")
    else:
        print(f"      20k distinct terms -> {c2.entries()} entries, "
              f"{c2.evictions} evictions (bounded)")


# --------------------------------------------------------------------------
# Scenario 2: unbounded cache growth from attackers / varied queries
# --------------------------------------------------------------------------
def scenario_cache_flood() -> None:
    section("2. cache flooding: unbounded keys from a public endpoint")
    c = P.TTLCache()
    for i in range(50_000):
        c.put(f"GET /api/pencarian/pt/term{i}", {"x": i}, ttl=300)
    n = c.entries()
    print(f"      50k distinct terms -> {n} entries (cap {c.max_entries}), "
          f"{c.evictions} evictions")
    if n > c.max_entries * 1.25:
        finding("HIGH", "TTLCache has no effective max size — any client can "
                        "grow memory without limit by varying `q`")


# --------------------------------------------------------------------------
# Scenario 3: repeated identical queries (the common real case)
# --------------------------------------------------------------------------
async def scenario_hit_rate(live: bool) -> None:
    section("3. repeated identical query: is the cache actually helping?")
    if not live:
        print("      skipped (needs --live)")
        return
    P.cache = P.TTLCache()
    api = P.PDDIKTI()
    try:
        t0 = time.perf_counter()
        await api.pt("universitas")
        cold = time.perf_counter() - t0
        t0 = time.perf_counter()
        for _ in range(20):
            await api.pt("universitas")
        warm = (time.perf_counter() - t0) / 20
        print(f"      cold: {cold*1000:.1f} ms | warm: {warm*1000:.2f} ms "
              f"| speedup {cold/max(warm,1e-9):.0f}x")
        s = api.stats()
        print(f"      cache: {s}")
        if s["hits"] < 20:
            finding("MEDIUM", f"expected 20 cache hits, saw {s['hits']}")
    finally:
        await api.close()


# --------------------------------------------------------------------------
# Scenario 4: concurrent callers hammer the same cold key
# --------------------------------------------------------------------------
async def scenario_thundering_herd(live: bool) -> None:
    section("4. concurrent identical requests (thundering herd)")
    if not live:
        print("      skipped (needs --live)")
        return
    P.cache = P.TTLCache()
    calls = {"n": 0}
    real_request = P._request

    async def counting_request(method, path, body=None):
        calls["n"] += 1
        return await real_request(method, path, body)

    P._request = counting_request
    api = P.PDDIKTI()
    try:
        await asyncio.gather(*[api.pt("universitas") for _ in range(10)])
        print(f"      upstream calls for 10 concurrent identical requests: {calls['n']}")
        if calls["n"] > 1:
            finding("HIGH", "cache stampede: N concurrent identical requests all "
                            "miss and each hit upstream — every caller pays a "
                            "full round trip and the 60/min budget burns Nx. "
                            "Need single-flight / in-flight de-duplication")
    finally:
        P._request = real_request
        await api.close()


# --------------------------------------------------------------------------
# Scenario 5: upstream down / slow / erroring
# --------------------------------------------------------------------------
async def scenario_upstream_failures() -> None:
    section("5. upstream failure modes (offline, transport stubbed)")
    real = P._request

    async def boom(method, path, body=None):
        raise ConnectionError("connection reset by peer")

    P._request = boom
    P.cache = P.TTLCache()
    api = P.PDDIKTI()
    try:
        try:
            await api.pt("universitas")
            finding("HIGH", "upstream ConnectionError was swallowed")
        except HTTPException as e:
            print(f"      ConnectionError -> HTTP {e.status_code}: "
                  f"{json.dumps(e.detail)[:80]}")
    finally:
        P._request = real
        await api.close()

    # Transient failure: is the error cached (poisoning the cache)?
    section("5b. transient failure must NOT be cached")
    P.cache = P.TTLCache()
    state = {"fail": True}

    async def flaky(method, path, body=None):
        if state["fail"]:
            raise ConnectionError("transient")
        return 200, '{"status":"success","data":[{"id":"ok"}]}', {}, None

    P._request = flaky
    api = P.PDDIKTI()
    try:
        try:
            await api.pt("recovery-test")
        except HTTPException:
            pass
        state["fail"] = False
        res = await api.pt("recovery-test")
        print(f"      after transient failure, retry returns: {res['count']} record(s)")
        if res["count"] != 1:
            finding("HIGH", "a transient upstream failure poisoned the cache / "
                            "blocked recovery")
    finally:
        P._request = real
        await api.close()


# --------------------------------------------------------------------------
# Scenario 6: hostile / awkward inputs
# --------------------------------------------------------------------------
async def scenario_hostile_inputs() -> None:
    section("6. awkward inputs a real client will send")
    P.cache = P.TTLCache()
    api = P.PDDIKTI()
    real = P._request
    seen: list[str] = []

    async def spy(method, path, body=None):
        seen.append(path)
        return 200, '{"status":"success","data":[]}', {}, None

    P._request = spy
    try:
        cases = [
            ("empty", ""),
            ("whitespace only", "   "),
            ("very long term (5k)", "a" * 5000),
            ("path traversal attempt", "../../etc/passwd"),
            ("slash in term", "a/b"),
            ("query-string injection", "x?page=99&limit=999"),
            ("hash / fragment", "x#y"),
            ("percent-encoded", "%2e%2e%2f"),
            ("unicode", "universitas nusantara 印度尼西亚"),
            ("null-ish", "None"),
            ("newline", "a\nb"),
        ]
        for label, term in cases:
            seen.clear()
            try:
                await api.pt(term)
                path = seen[0] if seen else "<no upstream call>"
                # Correct quoting means: the term reaches the wire as exactly
                # ONE segment. Nothing that would split or terminate a segment
                # may appear raw — `a/b` must be `a%2Fb`, never `a/b`.
                bad = None
                if path != "<no upstream call>":
                    tail = path.rsplit("/", 1)[-1]
                    raw_bad = [ch for ch in (" ", "/", "#", "\n", "?") if ch in tail]
                    if raw_bad:
                        bad = f"raw {raw_bad} in the segment"
                    elif not tail:
                        bad = "empty segment"
                print(f"      {label:<24} -> {path[:78]}")
                if bad:
                    finding("HIGH", f"case '{label}': {bad} -> {path}")
            except SystemExit as e:
                print(f"      {label:<24} -> SystemExit: {e}")
                finding("MEDIUM", f"'{label}' raises SystemExit instead of an HTTP error")
            except HTTPException as e:
                print(f"      {label:<24} -> HTTP {e.status_code}")
            except Exception as e:
                print(f"      {label:<24} -> {type(e).__name__}: {str(e)[:60]}")
                finding("HIGH", f"'{label}' raised {type(e).__name__} instead of a clean error")
    finally:
        P._request = real
        await api.close()


# --------------------------------------------------------------------------
# Scenario 7: wrong-kind id to detail()
# --------------------------------------------------------------------------
async def scenario_wrong_kind_detail() -> None:
    section("7. detail() with an id from the wrong kind")
    real = P._request
    P.cache = P.TTLCache()

    async def upstream_500(method, path, body=None):
        return 500, '{"message":"Internal Server Error"}', {}, None

    P._request = upstream_500
    api = P.PDDIKTI()
    try:
        try:
            await api.detail("x" * 72)
            finding("HIGH", "detail() did not raise on an upstream 500")
        except HTTPException as e:
            msg = json.dumps(e.detail)
            print(f"      HTTP {e.status_code}: {msg[:100]}")
            if "mahasiswa" not in msg.lower():
                finding("MEDIUM", "the 500 message no longer explains the mhs-only rule")
    finally:
        P._request = real
        await api.close()


# --------------------------------------------------------------------------
# Scenario 8: cache TTL boundary behaviour
# --------------------------------------------------------------------------
def scenario_ttl_boundary() -> None:
    section("8. cache TTL edge cases")
    c = P.TTLCache()
    c.put("k", "v", ttl=0)          # expires immediately: now <= now
    got = c.get("k")
    print(f"      ttl=0 -> get() returns: {got!r}")
    if got is not None:
        finding("LOW", "ttl=0 still serves a value; a zero-TTL request should re-fetch")

    c.put("n", None, ttl=100)
    print(f"      put(None) -> get() returns: {c.get('n')!r} "
          f"(stored={('n' in c._d)})")
    print("         a miss, not a hit — but unreachable: fetch() is the only")
    print("         put() caller and it only stores a dict with status != error")

    c2 = P.TTLCache()
    c2.put("k", "v", ttl=-5)
    print(f"      negative ttl -> get() returns: {c2.get('k')!r}")

    # A None payload is indistinguishable from a miss. Verified unreachable:
    # fetch() only calls put() with a dict whose status != "error", and it is
    # the sole put() call site. Documented, not worth guarding.
    c3 = P.TTLCache()
    c3.put("n", None, 100)
    print(f"      put(None) -> get() returns: {c3.get('n')!r} "
          f"(stored={('n' in c3._d)}) — a miss, but unreachable from fetch()")


# --------------------------------------------------------------------------
# Scenario 9: throttle correctness under concurrency
# --------------------------------------------------------------------------
async def scenario_throttle(live: bool) -> None:
    section("9. throttle: is the 60/min ceiling actually respected?")
    P._last_out = 0.0
    stamps: list[float] = []
    real = P._request

    async def spy(method, path, body=None):
        stamps.append(time.monotonic())
        return 200, '{"status":"success","data":[]}', {}, None

    P._request = spy
    P.cache = P.TTLCache()
    api = P.PDDIKTI()
    try:
        t0 = time.monotonic()
        # 5 distinct terms (all cache misses) issued at once.
        await asyncio.gather(*[api.pt(f"term{i}") for i in range(5)])
        elapsed = time.monotonic() - t0
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        print(f"      5 concurrent misses took {elapsed:.2f}s "
              f"(min interval {P.MIN_INTERVAL}s)")
        if gaps:
            print(f"      gaps between upstream calls: "
                  f"min={min(gaps):.3f}s max={max(gaps):.3f}s")
            if min(gaps) < P.MIN_INTERVAL * 0.95:
                finding("HIGH", f"throttle violated: two calls {min(gaps):.3f}s "
                                f"apart, below the {P.MIN_INTERVAL}s floor")
        expected = P.MIN_INTERVAL * 4
        if elapsed < expected * 0.9:
            finding("HIGH", f"5 requests in {elapsed:.2f}s exceeds the upstream's "
                            f"60/min budget (expected >= {expected:.1f}s)")
    finally:
        P._request = real
        await api.close()


# --------------------------------------------------------------------------
# Scenario 10: HTTP-level behaviour under a real client
# --------------------------------------------------------------------------
async def scenario_http_surface() -> None:
    section("10. HTTP surface: validation + error shapes (in-process)")
    from httpx import ASGITransport, AsyncClient

    P.cache = P.TTLCache()
    real = P._request

    async def spy(method, path, body=None):
        return 200, '{"status":"success","data":{"mahasiswa":[],"dosen":[],"pt":[],"prodi":[]}}', {}, None

    P._request = spy
    transport = ASGITransport(app=P.app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        try:
            checks = [
                ("limit=0 (below ge=1)", "/api/v1/search?q=x&limit=0"),
                ("limit=1001 (above le=1000)", "/api/v1/search?q=x&limit=1001"),
                ("pages=0", "/api/v1/search?q=x&pages=0"),
                ("pages=21 (above le=20)", "/api/v1/search?q=x&pages=21"),
                ("bad kind", "/api/v1/search?q=x&kind=bogus"),
                ("missing q", "/api/v1/search"),
                ("empty q", "/api/v1/search?q="),
                ("detail too short", "/api/v1/detail/short"),
                ("mahasiswa missing q", "/api/v1/mahasiswa"),
                ("unknown route", "/api/v1/nope"),
            ]
            for label, url in checks:
                r = await c.get(url)
                body = r.text[:60].replace("\n", " ")
                print(f"      {label:<28} -> {r.status_code}  {body}")
                if r.status_code >= 500:
                    finding("HIGH", f"{label} returned {r.status_code} (should be 4xx)")
                if r.status_code in (400, 422) and "detail" not in r.text:
                    finding("LOW", f"{label} error body lacks a `detail` field")
        finally:
            P._request = real


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="include upstream scenarios")
    args = ap.parse_args()

    scenario_memory_growth()
    scenario_cache_flood()
    scenario_ttl_boundary()
    await scenario_throttle(args.live)
    await scenario_upstream_failures()
    await scenario_hostile_inputs()
    await scenario_wrong_kind_detail()
    await scenario_http_surface()
    if args.live:
        await scenario_hit_rate(args.live)
        await scenario_thundering_herd(args.live)
    else:
        await scenario_hit_rate(False)
        await scenario_thundering_herd(False)

    section("SUMMARY")
    if not FINDINGS:
        print("      no findings")
    for sev, text in FINDINGS:
        print(f"      [{sev}] {text}")
    gc.collect()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
