#!/usr/bin/env python3
"""Empirical transport comparison for the PDDIKTI API.

    python3 scripts/transport_bench.py

Runs the same 4 requests through each installed transport against the live
upstream and reports status, latency, CF headers, and whether the payload is
valid. Decides — by measurement, not by reputation — which transport pddiktiaw
should default to.

This is a research probe: it uses a public institution term and never calls the
person-detail route.
"""
import asyncio
import json
import statistics
import sys
import time

HOST = "https://pddikti.kemdiktisaintek.go.id"
PATH = "/api/pencarian/pt/universitas"
N = 4
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36")
HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "id-ID,id;q=0.9,en;q=0.8",
    "Origin": HOST,
    "Referer": HOST + "/",
    "User-Agent": UA,
}


def _verdict(status, body):
    try:
        d = json.loads(body)
        n = len(d.get("data") or [])
        return status, f"json ok, {n} records"
    except Exception:
        return status, f"NOT json: {body[:70]!r}"


async def run_httpx():
    import httpx
    out = []
    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as c:
        for _ in range(N):
            t = time.monotonic()
            try:
                r = await c.get(HOST + PATH, headers=HEADERS)
                ms = (time.monotonic() - t) * 1000
                st, msg = _verdict(r.status_code, r.text)
                out.append((ms, st, msg, r.headers.get("server"), r.headers.get("cf-cache-status")))
            except Exception as e:
                out.append(((time.monotonic() - t) * 1000, 0, f"EXC {type(e).__name__}: {e}", None, None))
    return out


async def run_curl_cffi():
    from curl_cffi.requests import AsyncSession
    out = []
    async with AsyncSession(impersonate="chrome") as c:
        for _ in range(N):
            t = time.monotonic()
            try:
                r = await c.get(HOST + PATH, headers=HEADERS)
                ms = (time.monotonic() - t) * 1000
                st, msg = _verdict(r.status_code, r.text)
                out.append((ms, st, msg, r.headers.get("server"), r.headers.get("cf-cache-status")))
            except Exception as e:
                out.append(((time.monotonic() - t) * 1000, 0, f"EXC {type(e).__name__}: {e}", None, None))
    return out


async def run_primp():
    import primp
    out = []
    # primp is sync-only; run each call in a thread to keep the loop honest.
    # impersonate accepts coarse names only in 2.0.1: chrome|firefox|safari|edge|opera|random
    from asyncio import to_thread

    def one():
        c = primp.Client(impersonate="chrome", timeout=25)
        return c.get(HOST + PATH, headers=HEADERS)

    for _ in range(N):
        t = time.monotonic()
        try:
            r = await to_thread(one)
            ms = (time.monotonic() - t) * 1000
            st, msg = _verdict(r.status_code, r.text)
            out.append((ms, st, msg, r.headers.get("server"), r.headers.get("cf-cache-status")))
        except Exception as e:
            out.append(((time.monotonic() - t) * 1000, 0, f"EXC {type(e).__name__}: {e}", None, None))
    return out


async def run_wreq():
    """wreq: async Client with TLS/HTTP2 emulation.

    wreq's Response is NOT httpx-shaped: `.status` (StatusCode, not
    `.status_code`), `.text()` / `.json()` are METHODS, `.headers` is a HeaderMap
    without `.items()`. Emulation members are version-suffixed (Chrome136 …).
    """
    import wreq
    out = []
    pick = "Chrome136"
    for _ in range(N):
        t = time.monotonic()
        try:
            async with wreq.Client(emulation=getattr(wreq.Emulation, pick)) as c:
                r = await c.get(HOST + PATH, headers=HEADERS)
                ms = (time.monotonic() - t) * 1000
                body = await r.text()          # text()/json() are async coroutines
                st, msg = _verdict(r.status.as_int(), body)
                hd = r.headers
                out.append((ms, st, msg, _hv(hd.get("server")), _hv(hd.get("cf-cache-status"))))
        except Exception as e:
            out.append(((time.monotonic() - t) * 1000, 0, f"EXC {type(e).__name__}: {e}", None, None))
    return out


def _hv(v):
    """Header value → str. wreq's HeaderMap yields bytes; httpx/curl_cffi yield str."""
    if isinstance(v, bytes):
        return v.decode("latin-1", "replace")
    return v


def report(name, rows):
    oks = [r for r in rows if r[1] == 200]
    lat = [r[0] for r in oks] or [r[0] for r in rows]
    print(f"\n=== {name} ===")
    for ms, st, msg, srv, cf in rows:
        print(f"  {ms:7.0f} ms  http={st:<4} cf={cf or '-':<9} {msg}")
    if oks:
        print(f"  -> {len(oks)}/{len(rows)} ok | median {statistics.median(lat):.0f} ms "
              f"| server={oks[0][3]} cf-cache={oks[0][4]}")
    else:
        print(f"  -> 0/{len(rows)} succeeded")
    return len(oks), (statistics.median(lat) if lat else None)


async def main():
    runners = [("httpx (plain TLS)", run_httpx),
               ("curl_cffi (impersonate=chrome)", run_curl_cffi),
               ("primp (impersonate=chrome_131)", run_primp),
               ("wreq (Emulation)", run_wreq)]
    results = {}
    for label, fn in runners:
        try:
            rows = await fn()
        except Exception as e:
            print(f"\n=== {label} ===\n  UNAVAILABLE: {type(e).__name__}: {e}")
            results[label] = (0, None)
            continue
        results[label] = report(label, rows)
        await asyncio.sleep(2)      # be polite: upstream allows 60/min

    print("\n" + "=" * 62)
    print("summary")
    for label, (ok, med) in results.items():
        print(f"  {label:<34} {ok}/{N} ok" + (f"  median {med:.0f} ms" if med else ""))
    working = [name for name, (ok, _) in results.items() if ok == N]
    print(f"\nfull-success transports: {working or 'none'}")
    return 0 if working else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
