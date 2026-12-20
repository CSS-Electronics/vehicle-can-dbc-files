"""Checks contributions in contrib/ with the same code the build uses (adapters/contrib.py).

    python -m vcdb.contrib                 # every folder in contrib/ (templates in _ folders too)
    python -m vcdb.contrib contrib/my-car  # some folders
    python -m vcdb.contrib --selftest      # reads every UDS DBC in dist/ and compares it with its uds-requests.json

The self test proves that the UDS layout documented in contrib/README.md is exactly the layout of our own UDS DBCs.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

from .adapters.contrib import Invalid, folders, load_folder, read_uds_dbc, standard_request_id
from .common import DIST
from .format import load_requests


def check(paths: list[Path]) -> int:
    fails = 0
    for p in paths:
        try:
            car = load_folder(p)
        except Invalid as e:
            print(f"FAIL {p.name}: {e}")
            fails += 1
            continue
        n = sum(len(r.signals) for r in car["uds"])
        print(f"OK   {p.name}: {car['make']} {car['model']}, {len(car['can'])} broadcast DBC, "
              f"{len(car['uds'])} UDS requests ({n} signals)")
    return fails


def _key(rx: str, svc: str, did: str) -> tuple[int, int, int]:
    return int(rx, 16), int(svc, 16), int(did, 16)


def selftest() -> int:
    index = json.loads((DIST / "index.json").read_text(encoding="utf-8"))
    cars = fails = 0
    for v in index["vehicles"]:
        vj = json.loads((DIST / "vehicles" / f"{v['key']}.json").read_text(encoding="utf-8"))
        uds = vj.get("uds")
        if not uds:
            continue
        doc = load_requests(DIST / uds["requests_file"])
        want: dict[tuple, set] = defaultdict(set)
        ids: dict[int, int] = {}
        for r in doc["requests"]:
            if r["addressing"] != "normal":
                continue
            k = _key(r["rx_id"], r["service"], r["did"])
            want[k] |= {s["name"] for s in r["signals"]}
            rx, tx = int(r["rx_id"], 16), int(r["tx_id"], 16)
            if standard_request_id(rx, len(r["rx_id"]) == 8) != tx:
                ids[rx] = tx
        got: dict[tuple, set] = defaultdict(set)
        tx_got: dict[int, int] = {}
        try:
            for f in uds["dbc_files"]:
                if f["addressing"] == "normal":
                    for r in read_uds_dbc(DIST / f["file"], ids, {}, None, f["file"]):
                        got[(r.rx_id, r.service, r.did)] |= {s.source_id for s in r.signals}
                        tx_got[r.rx_id] = r.tx_id
        except Invalid as e:
            print(f"FAIL {v['key']}: {e}")
            fails += 1
            continue
        txs: dict[int, set] = defaultdict(set)  # a few sources ask one ECU on several IDs (e.g. 7DF and 7E0)
        for r in doc["requests"]:
            if r["addressing"] == "normal":
                txs[int(r["rx_id"], 16)].add(int(r["tx_id"], 16))
        tx_want = {rx: min(t) for rx, t in txs.items() if len(t) == 1}
        cars += 1
        if got != want or any(tx_got[rx] != tx for rx, tx in tx_want.items()):
            diff = sorted(set(got) ^ set(want)) or [k for k in want if got.get(k) != want[k]]
            print(f"FAIL {v['key']}: requests differ, e.g. {[(f'{a:X}', f'{b:X}', f'{c:X}') for a, b, c in diff[:3]]}")
            fails += 1
    print(f"self test: {cars} cars, {fails} failed")
    return fails


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folders", nargs="*", type=Path, help="contrib/<car key> folders (default: all)")
    ap.add_argument("--selftest", action="store_true", help="read our published UDS DBCs with the same reader")
    a = ap.parse_args(argv)
    if a.selftest:
        return 1 if selftest() else 0
    paths = a.folders or folders()
    if not paths:
        print("no folders in contrib/")
        return 0
    return 1 if check(paths) else 0


if __name__ == "__main__":
    sys.exit(main())
