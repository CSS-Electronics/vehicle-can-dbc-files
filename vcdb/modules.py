"""List and identify the ECU modules of a car whose UDS data is per module (PSA cars, source PSA-RE).

    python -m vcdb.modules peugeot-e-208                           # modules the car may have, grouped by function
    python -m vcdb.modules peugeot-e-208 --function ABS
    python -m vcdb.modules --part 9837013580                       # part number -> module
    python -m vcdb.modules peugeot-e-208 --response 688 62F0FE...  # answer to an identification request -> module

A car lists every module that PSA fitted on the platform (e.g. 5 engine ECUs). To find the fitted one, send the
identification requests (python -m vcdb.transmit <vehicle> --identify) and look up the part number in each answer.
--response takes the response ID and the reassembled ISO-TP payload (from the 62 / 61 / 5A byte on).
"""
from __future__ import annotations

import argparse
import json
import sys

from .common import DIST

MODULE_DIR = DIST / "apache-2.0" / "psa-re" / "modules"


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def car_modules_doc(key: str) -> dict | None:
    p = DIST / "vehicles" / f"{key}.json"
    return _load(p).get("uds_modules") if p.exists() else None


def module_keys(vehicle: str | None) -> list[str]:
    if vehicle is None:
        return sorted(_load(MODULE_DIR / "index.json")["modules"])
    doc = car_modules_doc(vehicle)
    if not doc:
        raise SystemExit(f"no ECU modules for '{vehicle}' (vehicle key as in dist/index.json)")
    return [m["module"] for f in doc["functions"] for m in f["modules"]]


def identify_doc(vehicle: str) -> dict:
    """The distinct identification requests of a car's modules, in the uds-requests format."""
    index = _load(MODULE_DIR / "index.json")["modules"]
    reqs = {}
    for k in module_keys(vehicle):
        i = index[k]["identification"]
        if i:
            reqs[(i["tx_id"], i["service"], i["did"])] = {
                "tx_id": i["tx_id"], "rx_id": i["rx_id"], "id_format": i["id_format"], "service": i["service"],
                "did": i["did"], "fc_required": True, "session": None, "years": None, "unverified": False,
                "unverified_years": None, "signals": []}
    return {"dbc_files": [], "requests": [reqs[k] for k in sorted(reqs)]}


def by_part(part: str, keys: list[str]) -> list[str]:
    parts = _load(MODULE_DIR / "part-numbers.json")["modules"]
    return [k for k in keys if part.upper() in parts[k].split()]


def by_response(rx_id: str, payload: bytes, keys: list[str]) -> tuple[set[str], list[str]]:
    """(part numbers read, matching modules) for the modules that answer on rx_id with this service + DID."""
    index = _load(MODULE_DIR / "index.json")["modules"]
    parts, hits = set(), []
    for k in keys:
        i = index[k]["identification"]
        if not i or int(i["rx_id"], 16) != int(rx_id, 16):
            continue
        echo = bytes([int(i["service"], 16) + 0x40]) + bytes.fromhex(i["did"])
        a, b = i["part_number_bytes"]
        raw = payload[len(echo) + a - 1:len(echo) + b]
        if not payload.startswith(echo) or len(raw) != b - a + 1:
            continue
        part = raw.hex().upper()
        parts.add(part)
        if by_part(part, [k]):
            hits.append(k)
    return parts, hits


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("vehicle", nargs="?", help="vehicle key, e.g. peugeot-e-208 (default: all modules)")
    ap.add_argument("--function", help="only this function, e.g. CMM (engine), BVA (gearbox), ABS, BSI, TBMU")
    ap.add_argument("--part", help="find the module with this ECU part number")
    ap.add_argument("--response", nargs=2, metavar=("RX_ID", "PAYLOAD"),
                    help="answer to an identification request, hex, e.g. 688 62F0FE...")
    a = ap.parse_args(argv)
    if not (MODULE_DIR / "index.json").exists():
        raise SystemExit("no ECU modules in dist/ (run python -m vcdb.build)")
    index = _load(MODULE_DIR / "index.json")["modules"]
    keys = module_keys(a.vehicle)
    if a.function:
        keys = [k for k in keys if index[k]["function"].lower() == a.function.lower()]
    if a.part or a.response:
        if a.part:
            part, hits = a.part, by_part(a.part.replace(" ", ""), keys)
        else:
            try:
                parts, hits = by_response(a.response[0], bytes.fromhex(a.response[1]), keys)
            except ValueError:
                ap.error("--response takes hex values, e.g. 688 62F0FE...")
            part = ", ".join(sorted(parts)) or "not found in this response"
        print(f"part number: {part}")
        for k in hits:
            print(f"  {k}: {index[k]['title']} ({index[k]['ecu_model']}), {index[k]['requests']} requests")
        if not hits:
            print("  no module lists this part number")
        return 0 if hits else 1
    last = None
    for k in sorted(keys, key=lambda k: (index[k]["function"], k)):
        m = index[k]
        if m["function"] != last:
            last = m["function"]
            print(f"{last}: {m['title']}")
        i = m["identification"]
        how = f"identify {i['tx_id']} {i['service']} {i['did']}" if i else "no identification request known"
        print(f"  {k:<28} {m['requests']:>4} requests {m['signals']:>5} signals   {how}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
