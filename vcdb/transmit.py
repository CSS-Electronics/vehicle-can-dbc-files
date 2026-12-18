"""uds-requests.json -> CANedge transmit list (partial config), optionally converted to a CANsub config.

Users: ../vehicle_dbc.py (no packages needed). This one has more options and reads dist/ only.

    python -m vcdb.transmit kia-ev6                                # all requests
    python -m vcdb.transmit kia-ev6 --signals "*SOC*,HVBAT_V"       # only requests carrying these signals
    python -m vcdb.transmit nissan-leaf --year 2019 --groups Battery
    python -m vcdb.transmit kia-ev6 --signals "*SOC*" --cansub      # + CANsub config via canedge-to-cansub
    python -m vcdb.transmit peugeot-e-208 --identify                # part number requests for the car's ECU modules
    python -m vcdb.transmit tbmu-bmu-cte1                           # one ECU module (see python -m vcdb.modules)

Per request (same pattern as the CSS EV data pack transmit lists):
    DS_10<ss>_<tx>       DiagnosticSessionControl before the first request of an ECU, when a request needs a session
    SF_<svc><did>_<tx>   single frame request, e.g. 03 22 01 01 AA AA AA AA
    FC_<svc><did>_<tx>   Flow Control 30 00 00 00 00 00 00 00 shortly after the request, only when fc_required
A request to all ECUs (7DF) with a long response goes to the ECU that answers (7ED -> 7E5), as the Flow Control must.
A request that several ECUs answer is sent once (send_id, send_order in vehicle_dbc.py).
ISO-TP extended addressing requests (addressing "extended", e.g. BMW 6F1) put the ECU address byte first in every
frame we send: SF_<svc><did>_<tx>x<ea> = <ea> 03 22 DD DD ..., FC = <ea> 30 00 00 ... The CANedge / CANsub transmit
them fine, but CSS MF4 decoders / webCAN cannot reassemble the responses yet (use python-can + can-isotp or
vcdb.isotp_decode with the *-uds-extaddr*.dbc). --addressing normal|extended selects one kind.
Timing and entries are the same as in the OBD tool of the CANedge configuration editor: one request every --spacing-ms,
all requests in one cycle (period = number of requests x spacing), a Flow Control frame 50 ms after its request (at most
half the spacing). All times are in 10 ms steps (CANedge configuration schema).
Output: a partial config with only the transmit list; merge it in the CANedge config editor. Channel mode (Normal) and bit
rate (typically 500 kbit/s) are set there.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from vehicle_dbc import band_file, build_transmit, check_limits, select, transmit_config

from .common import DIST
from .format import load_requests as load_doc
from .modules import MODULE_DIR, car_modules_doc, identify_doc

CANSUB_CONVERTER = Path.home() / ".claude" / "skills" / "canedge-to-cansub" / "scripts" / "convert.py"


def load_requests(key: str) -> tuple[dict, Path]:
    hits = sorted(DIST.glob(f"*/uds/{key}/uds-requests.json"))
    if not hits and (MODULE_DIR / f"{key}.json").exists() and key not in ("index", "part-numbers"):
        hits = [MODULE_DIR / f"{key}.json"]
    if not hits and car_modules_doc(key):
        raise SystemExit(f"'{key}' has its UDS data per ECU module. List them with: python -m vcdb.modules {key}\n"
                         f"then use the module key, e.g. python -m vcdb.transmit "
                         f"{car_modules_doc(key)['functions'][0]['modules'][0]['module']}")
    if not hits:
        known = sorted(p.parent.name for p in DIST.glob("*/uds/*/uds-requests.json"))
        raise SystemExit(f"no uds-requests.json for '{key}'. Vehicles with UDS data: {', '.join(known)}")
    return load_doc(hits[0]), hits[0]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("vehicle", help="vehicle key, e.g. kia-ev6 (see dist/index.json), or an ECU module key")
    ap.add_argument("--signals", default="", help="comma-separated signal names / patterns (fnmatch, e.g. *SOC*)")
    ap.add_argument("--groups", default="", help="comma-separated signal groups (OBDb path, e.g. Battery)")
    ap.add_argument("--year", type=int, help="model year: only requests (and DBC band) valid for this year")
    ap.add_argument("--verified-only", action="store_true", help="skip requests the source marks unverified")
    ap.add_argument("--addressing", default="all", choices=("all", "normal", "extended"),
                    help="ISO-TP addressing of the requests to include (extended: e.g. BMW 6F1, not decodable by CSS "
                         "MF4 decoders / webCAN yet)")
    ap.add_argument("--identify", action="store_true", help="part number requests of the vehicle's ECU modules "
                    "instead of signals (PSA cars); look the answers up with python -m vcdb.modules")
    ap.add_argument("--channel", type=int, default=1, choices=(1, 2))
    ap.add_argument("--spacing-ms", type=int, default=250, help="time between requests (default 250; shorter may "
                                                                "overload the ECU)")
    ap.add_argument("--pad", default="AA", help="padding byte (hex)")
    ap.add_argument("--log", action="store_true", help="also log the transmitted frames")
    ap.add_argument("--cansub", action="store_true", help="also write a CANsub config (canedge-to-cansub script)")
    ap.add_argument("-o", "--output", type=Path, help="output file (default: <vehicle>[-<year>]-canedge-transmit.json)")
    a = ap.parse_args(argv)

    if a.spacing_ms % 10 or not 20 <= a.spacing_ms <= 10000:
        ap.error("--spacing-ms must be 20 to 10000 in steps of 10 ms (CANedge)")

    doc = identify_doc(a.vehicle) if a.identify else load_requests(a.vehicle)[0]
    reqs, matched = select(doc, a.signals.split(","), a.groups.split(","), a.year, a.verified_only, a.addressing)
    if not reqs:
        raise SystemExit("no requests selected")
    entries = build_transmit(reqs, a.spacing_ms, int(a.pad, 16), a.log)
    period = entries[0]["period"]
    check_limits(entries)

    out = a.output or Path(f"{a.vehicle}{f'-{a.year}' if a.year else ''}-canedge-transmit.json")
    out.write_text(json.dumps(transmit_config(entries, a.channel), indent=2) + "\n", encoding="utf-8")
    fc = sum(e["name"].startswith("FC_") for e in entries)
    print(f"{out}: {len(reqs)} requests, {fc} flow control frames, {len(entries)} transmit entries, "
          f"period {period} ms")
    if matched:
        print(f"  signals: {', '.join(matched[:12])}{' ...' if len(matched) > 12 else ''}")
    for adr in ("normal", "extended"):
        if not any(r.get("addressing", "normal") == adr for r in reqs):
            continue
        dbcs = [d for d in doc["dbc_files"] if d.get("addressing", "normal") == adr]
        how = "" if adr == "normal" else " (ISO-TP extended addressing: python-can + can-isotp or vcdb.isotp_decode; " \
                                         "not CSS MF4 decoders / webCAN)"
        if len(dbcs) > 1:
            bf = band_file(doc, a.year, adr) if a.year else None
            print(f"  decode{how} with: " + (bf if bf else "the DBC of the vehicle's model year: "
                                            + ", ".join(f"{d['file']} ({d['years']})" for d in dbcs)))
        elif dbcs:
            print(f"  decode{how} with: {dbcs[0]['file']}")
    if a.identify:
        print("  look up each answer with: python -m vcdb.modules " + a.vehicle + " --response <rx id> <payload hex>")
    elif car_modules_doc(a.vehicle):
        print(f"  more UDS data per ECU module: python -m vcdb.modules {a.vehicle}")
    unver = [r for r in reqs if r["unverified"]]
    if unver:
        print(f"  {len(unver)} request(s) unverified in the source (use --verified-only to skip)")
    print(f"  next: merge it in the CANedge config editor and set can_{a.channel} to Normal mode and the car's bit rate "
          f"(typically 500K)")

    if a.cansub:
        if not CANSUB_CONVERTER.exists():
            raise SystemExit(f"CANsub converter not found: {CANSUB_CONVERTER}")
        cs = out.with_name(out.stem.replace("-canedge-transmit", "") + "-cansub.json")
        p = subprocess.run([sys.executable, str(CANSUB_CONVERTER), str(out), "-o", str(cs)],
                           capture_output=True, text=True)
        print(p.stdout.strip() or p.stderr.strip())
        if p.returncode:
            return p.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
