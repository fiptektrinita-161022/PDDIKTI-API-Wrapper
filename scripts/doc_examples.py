"""Live verification that the *documented* examples still hold.

    python3 scripts/doc_examples.py

`tests/` is offline and therefore cannot catch a doc example that has drifted
from reality — the README's own snippets are executable claims, and they went
stale once already (a `pages=N` example that silently returned 100 records).
This script runs every example the README prints and fails loudly when the
output shape or the numbers stop matching.

Hits the live upstream through the wrapper, so it respects the 1 req/s throttle.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pddiktiaw import PDDIKTI  # noqa: E402

FAILS: list[str] = []


def check(label: str, ok: bool, got: object) -> None:
    print(("  ok    " if ok else "  FAIL  ") + label + "  ->  " + str(got)[:100])
    if not ok:
        FAILS.append(label)


async def main() -> None:
    api = PDDIKTI()
    try:
        # README "Example responses": pt
        r = await api.pt("univ", limit=2)
        check("pt() envelope keys",
              sorted(r) == ["count", "kind", "pages", "query", "records"], sorted(r))
        check("pt() record fields",
              set(r["records"][0]) == {"id", "kode", "nama_singkat", "nama"},
              sorted(r["records"][0]))

        # README: dosen is a flat list with exactly these fields
        d = await api.dosen("teknik informatika", limit=1)
        check("dosen() record fields",
              set(d["records"][0]) == {"id", "nama", "nama_prodi", "nama_pt",
                                       "nidn", "nuptk", "sinkatan_pt"},
              sorted(d["records"][0]))

        # README: kind=all tags every row
        a = await api.search("universitas", kind="all", limit=1)
        check("all records carry _kind", "_kind" in a["records"][0],
              a["records"][0].get("_kind"))

        # README/the mhs bug: students must be student-shaped
        m = await api.mahasiswa("univ", limit=100)
        check("mhs() returns student-shaped records",
              bool(m["records"]) and {"nama", "nim", "nama_pt", "nama_prodi"}
              <= set(m["records"][0]), sorted(m["records"][0])[:6])

        # README library snippet: addressable helpers
        pt = await api.pt_by_code("041056")
        check("pt_by_code('041056') -> UNIVERSITAS SURYA",
              bool(pt) and pt.get("nama") == "UNIVERSITAS SURYA",
              pt and pt.get("nama"))

        dos = await api.dosen_by_nidn("9905536334")
        check("dosen_by_nidn -> SUPRAPTO",
              bool(dos) and dos.get("nama") == "SUPRAPTO", dos and dos.get("nama"))

        pr = await api.prodi_by_name("INFORMATIKA")
        check("prodi_by_name('INFORMATIKA') -> a prodi record",
              bool(pr) and "jenjang" in pr, pr and sorted(pr)[:5])

        # README library snippet: raw passthrough + stats
        raw = await api.get("/api/pencarian/pt/univ")
        check("api.get() returns the upstream envelope",
              raw.get("status") == "success" and isinstance(raw.get("data"), list),
              raw.get("status"))
        check("stats() keys",
              set(api.stats()) == {"backend", "hits", "misses", "hit_rate", "entries"},
              sorted(api.stats()))

        # README "Example responses": detail() field block
        hit = await api.mahasiswa("budi", limit=1)
        det = await api.detail(hit["records"][0]["id"])
        claimed = {"id", "nim", "nama", "jenjang", "prodi", "nama_pt", "kode_pt",
                   "id_pt", "id_sms", "jenis_daftar", "jenis_kelamin", "kode_prodi"}
        check("detail() fields match the README block",
              claimed <= set(det), sorted(set(det) - claimed))

        # README search semantics: the numbers the README prints
        two = await api.search("universitas", kind="pt", pages=2)
        check("kind=pt&pages=2 exceeds one sample (>100)", two["count"] > 100,
              two["count"])
        big = await api.search("universitas", kind="all", pages=2)
        check("kind=all&pages=2 reaches ~800", big["count"] >= 700, big["count"])

        # README: no-match is empty, not an error
        none = await api.search("zzqxnomatchzzqx", kind="pt")
        check("no-match -> count 0, no exception", none["count"] == 0, none["count"])
    finally:
        await api.close()


if __name__ == "__main__":
    print("=== live doc-example audit ===")
    asyncio.run(main())
    print()
    if FAILS:
        print("FAIL — these documented examples no longer hold:")
        for f in FAILS:
            print("   -", f)
        sys.exit(1)
    print("PASS — every documented example matches live behaviour")
