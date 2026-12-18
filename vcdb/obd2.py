"""Standard OBD2 data that a car also answers over UDS (service 22, DID F4xx = OBD2 PID xx).

These requests stay in the UDS files, but are marked and get predictable names: S22F4PID0C_..., the prefix used in the
CSS Electronics OBD2 DBC. The prefix states which request it is, so it is always true. The full name from that DBC
(S22F4PID0C_EngineRPM) is only used when everything matches:
    1. same request (service 22 and PID)
    2. same start bit, length, byte order, sign, scale and offset
    3. same unit, apart from spelling or a missing unit in the source
    4. the source's description is approved for that name in catalog/obd2-names.yaml, also for this car and ECU
Rule 4 is needed because bits and scaling alone are ambiguous: some EVs report the battery charge on 22 F404, where the
standard puts the engine load (same byte, same 100/255 scale). Unknown descriptions get the prefix + source name, and
are listed in reports/build-report.md for review. The same file lists DIDs that a manufacturer uses for something else (not
marked as OBD2) and signals that the source decodes wrongly (left out).
"""
from __future__ import annotations

import re
from collections import defaultdict

import yaml

from .ir import UdsRequest
from .names import MAX_NAME

PREFIX = {0xF4: "S22F4PID", 0xF5: "S22F5PID", 0xF6: "S22F6MID", 0xF7: "S22F7MID", 0xF8: "S22F8PID"}
KIND = {0xF4: "PID", 0xF5: "PID", 0xF6: "monitor", 0xF7: "monitor", 0xF8: "vehicle information type"}
SAME_UNIT = {("s", "seconds"), ("g/s", "grams/sec"), ("V", "volts"), ("deg", "deg before TDC"), ("L", "L/h")}
OTHER_CAR = re.compile(r"^(E_TRON_TRON|TRON|RANGE_ROVER|PQ35)_")  # left over from the car the request was copied from


def is_obd2(service: int, did: int) -> bool:
    return service == 0x22 and (did >> 8) in PREFIX


def label(did: int) -> str:
    """'OBD2 PID 0C' for DID F40C."""
    return f"OBD2 {KIND[did >> 8]} {did & 0xFF:02X}"


def shares_obd2_id(r: UdsRequest) -> bool:
    """Responses on the CAN IDs that standard OBD2 also uses."""
    return not r.ext_addr and (r.rx_id >> 8 == 0x18DAF1 if r.extended else 0x7E8 <= r.rx_id <= 0x7EF)


def css_signals(dbc_text: str) -> dict[int, list[dict]]:
    """{DID: [{name, layout, scale, offset, unit}]} of the OBD2-over-UDS signals in the CSS Electronics OBD2 DBC."""
    out: dict[int, dict[str, dict]] = defaultdict(dict)
    for name, did, mux, layout, scale, offset, unit in re.findall(
            r'^ SG_ (S22(F[0-9A-F]PID[0-9A-F]{2})_\S+) m(\d+) : (\S+) \(([^,]+),([^)]+)\) \[[^\]]*\] "([^"]*)"',
            dbc_text, re.M):
        d = int(did.replace("PID", ""), 16)
        if int(mux) != d & 0xFF:
            raise ValueError(f"{name}: multiplexor {mux} does not match its PID")
        out[d].setdefault(name, {"name": name, "layout": layout, "scale": float(scale), "offset": float(offset),
                                 "unit": unit})
    return {d: list(v.values()) for d, v in out.items()}


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().rstrip(".").lower()


def same_bits(s, c: dict) -> bool:
    layout = f"{s.start + 24}|{s.length}@{'1' if s.byte_order == 'little_endian' else '0'}{'-' if s.signed else '+'}"
    return (layout == c["layout"] and abs(s.scale - c["scale"]) <= abs(c["scale"]) * 1e-3
            and abs(s.offset - c["offset"]) < 1e-6)


def same_unit(s, c: dict) -> bool:
    return not s.unit or s.unit == c["unit"] or (s.unit, c["unit"]) in SAME_UNIT


def stem(name: str, room: int) -> str:
    """Source name within `room` characters, kept readable: drop the other car's prefix, then inner vowels."""
    if len(name) > room:
        name = OTHER_CAR.sub("", name)
    if len(name) > room:
        name = "_".join(w if len(w) < 4 else w[0] + re.sub("[AEIOU]", "", w[1:]) for w in name.split("_"))
    return name[:room].rstrip("_")


def load_rules(text: str) -> dict:
    """catalog/obd2-names.yaml, with normalized descriptions."""
    r = yaml.safe_load(text)
    r["names"] = {name: {norm(t) for t in texts} for name, texts in r["names"].items()}
    for e in r["not_obd2"] + r["wrong"]:
        e["did"], e["texts"] = int(str(e["did"]), 16), {norm(t) for t in e["descriptions"]}
    return r


def _find(entries: list[dict], r: UdsRequest, s, vehicle: str) -> dict | None:
    return next((e for e in entries if e["did"] == r.did and norm(s.comment) in e["texts"]
                 and int(e.get("rx_id", f"{r.rx_id:X}"), 16) == r.rx_id and vehicle in e.get("cars", [vehicle])), None)


def _allowed(name: str, s, r: UdsRequest, rules: dict, vehicle: str) -> bool:
    if norm(s.comment) not in rules["names"].get(name, ()):
        return False
    if vehicle in rules["electric_cars"] and name not in rules["electric_names"]:
        return False
    return all(vehicle in e["cars"] for e in rules["only_for"]
               if e["name"] == name and int(e["rx_id"], 16) == r.rx_id)


def apply(requests: list[UdsRequest], css: dict[int, list[dict]], rules: dict, vehicle: str,
          log: list[dict]) -> list[UdsRequest]:
    """Marks and names OBD2-over-UDS signals, leaves out wrong ones, and puts UDS_ in front of message names on the CAN
    IDs shared with OBD2. Returns the requests that still have signals."""
    for r in requests:
        if shares_obd2_id(r):
            r.ecu = f"UDS_{r.ecu}"
        if not is_obd2(r.service, r.did):
            continue
        keep = []
        for s in r.signals:
            bad = _find(rules["wrong"], r, s, vehicle)
            if bad:
                log.append({"vehicle": vehicle, "level": "obd2-wrong", "did": f"{r.did:04X}", "source_name": s.name,
                            "desc": s.comment, "msg": bad["why"]})
            else:
                keep.append(s)
        r.signals = keep
        other = [s for s in r.signals if _find(rules["not_obd2"], r, s, vehicle)]
        if other and len(other) != len(r.signals):
            raise ValueError(f"{vehicle} {r.did:04X}: a request is either OBD2 data or not, see not_obd2")
        r.obd2 = not other
        if other:
            continue
        prefix = f"{PREFIX[r.did >> 8]}{r.did & 0xFF:02X}_"
        for s in r.signals:
            s.source_name = s.name
            hit = next((c for c in css.get(r.did, []) if same_bits(s, c) and same_unit(s, c)), None)
            if hit and _allowed(hit["name"], s, r, rules, vehicle):
                s.name, s.unit = hit["name"], hit["unit"]
                how = "css"
            else:
                s.name = prefix + stem(s.name, MAX_NAME - len(prefix))
                how = "review" if hit else "prefix"
            log.append({"vehicle": vehicle, "level": "obd2-name", "how": how, "name": s.name, "css": hit and hit["name"],
                        "source_name": s.source_name, "msg": s.comment})
    return [r for r in requests if r.signals]
