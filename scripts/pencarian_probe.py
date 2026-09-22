"""Offline verification of the `/api/pencarian/enc/<segment>/<term>` route quirk.

The PDDIKTI web console calls `/api/pencarian/enc/all/<term>` for "search
everything". Measurements (2026-09, repeated 3x per branch):

  - the `<segment>` is only meaningful for `dosen`, which returns a FLAT list
    of lecturers;
  - every other value — `all`, `mhs`, `pt`, `prodi`, and nonsense like `bogus` —
    returns the SAME 4-category envelope, i.e. the search-everything payload;
  - a term with zero matches returns the envelope with all four categories
    `null`, not an empty list.

So `pddiktiaw` maps `kind=mhs|pt|prodi` onto its bare per-kind route and uses
`enc/dosen` only for the lecturer list. This script re-checks that, so an
upstream change fails loudly instead of silently returning everything.

    python3 scripts/pencarian_probe.py

Hits the live upstream through the wrapper, so it respects the 1 req/s throttle.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pddiktiaw  # noqa: E402

MATCHING_TERM = "universitas"
NO_MATCH_TERM = "zzqxnomatchzzqx"
CATEGORIES = ("mahasiswa", "dosen", "pt", "prodi")


async def probe(path: str) -> tuple[str, int]:
    """(shape, record_count) for one live search path."""
    try:
        data = await pddiktiaw.fetch("GET", path, ttl=1, cache_key="probe " + path)
    except Exception as exc:  # noqa: BLE001 — a probe reports, it never raises
        return "error: " + type(exc).__name__, 0
    payload = data.get("data") if isinstance(data, dict) else data
    if isinstance(payload, dict):
        count = sum(len(v) for v in payload.values() if isinstance(v, list))
        empty = all(payload.get(c) in (None, []) for c in CATEGORIES)
        return ("envelope-empty" if empty else "envelope"), count
    if isinstance(payload, list):
        return "flat-list", len(payload)
    return type(payload).__name__, 0


async def main() -> int:
    plans = [
        ("enc/all", f"/api/pencarian/enc/all/{MATCHING_TERM}", "envelope"),
        ("enc/mhs", f"/api/pencarian/enc/mhs/{MATCHING_TERM}", "envelope"),
        ("enc/pt", f"/api/pencarian/enc/pt/{MATCHING_TERM}", "envelope"),
        ("enc/prodi", f"/api/pencarian/enc/prodi/{MATCHING_TERM}", "envelope"),
        ("enc/bogus", f"/api/pencarian/enc/bogus/{MATCHING_TERM}", "envelope"),
        ("enc/dosen", f"/api/pencarian/enc/dosen/{MATCHING_TERM}", "flat-list"),
        ("enc/all(no match)", f"/api/pencarian/enc/all/{NO_MATCH_TERM}", "envelope-empty"),
        ("bare/pt", f"/api/pencarian/pt/{MATCHING_TERM}", "flat-list"),
    ]

    rows = []
    for label, path, want in plans:
        shape, count = await probe(path)
        ok = shape == want
        rows.append(ok)
        status = "ok  " if ok else "FAIL"
        line = "     ".join([status, label.ljust(18), shape.ljust(16),
                             str(count).rjust(5) + " records"])
        if not ok:
            line += "   (expected " + want + ")"
        print(line)

    all_ok = all(rows)
    print("\nPASS — upstream behaviour matches the README" if all_ok else
          "\nFAIL — upstream behaviour changed; see README 'Upstream behaviour'")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
