"""uds-requests.json: the request side of the UDS DBC, in a device-neutral format (lean: see format.py).

One entry per (request ID, service, DID). The request frame and the Flow Control frame are derived, not stored:
    request  = [len, service, DID...] padded (e.g. 03 22 01 01 AA AA AA AA)
    flow ctl = 30 00 00 ... to the same request ID, needed when fc_required (response > 7 bytes = ISO-TP
               multi-frame). See vcdb/transmit.py for CANedge / CANsub transmit lists.
"""
from __future__ import annotations

from .format import compact
from .ir import UdsRequest, years_union


def _id(v: int, ext: bool) -> str:
    return f"{v:08X}" if ext else f"{v:03X}"


def requests_json(key: str, ve: dict, bands: list[tuple[str, str | None, list[UdsRequest]]],
                  confirmed: dict[str, list[int]], tree: str, uds_sources, lock, universe: set[int]) -> dict:
    """bands: [(dbc file name, model-year label or None, merged requests)]. With more than one band, a request
    present in several bands is listed once; each signal then names the DBC file(s) that hold it."""
    entries: dict[tuple, dict] = {}
    multi = len(bands) > 1
    for fname, _, merged in bands:
        for r in merged:
            e = _entry(r, confirmed)
            k = (r.tx_id, r.rx_id, r.tx_ext_addr if r.ext_addr else -1, r.service, r.did)
            if multi:
                for s in e["signals"]:
                    s["dbc_files"] = [fname]
            if k not in entries:
                entries[k] = e
                continue
            cur = entries[k]
            cur["years"] = years_union(cur["years"], e["years"], universe)
            cur["response_length"] = max(cur["response_length"], e["response_length"])
            cur["fc_required"] = cur["fc_required"] or e["fc_required"]
            have = {s["name"]: s for s in cur["signals"]}
            for s in e["signals"]:
                if s["name"] in have:
                    have[s["name"]]["dbc_files"] += s["dbc_files"]
                else:
                    cur["signals"].append(s)
    out = [entries[k] for k in sorted(entries)]
    return {
        "schema": "vehicle-can-dbc-files/uds-requests/1",
        "vehicle": key, "make": ve["make"], "model": ve["model"],
        "dbc_files": [{"file": f, "years": lab, "addressing": "extended" if "-uds-extaddr" in f else "normal"}
                      for f, lab, _ in bands], "license_tree": tree,
        "sources": [{"source": s, "ref": ref, "commit": lock.get("/".join(ref.split("#")[0].split("/")[:2]))}
                    for s, ref in uds_sources],
        "requests": [compact(r) for r in out],
    }


def module_json(mod: dict, fname: str, merged: list[UdsRequest], source: str, repo: str, lock: dict) -> dict:
    """Requests of one ECU module shared by several cars (PSA-RE). Same request format as requests_json."""
    d = requests_json(mod["key"], {"make": "", "model": ""}, [(fname, None, merged)], {}, "apache-2.0",
                      [(source, f"{repo}#{mod['ref']}")], lock, set())
    for k in ("schema", "vehicle", "make", "model"):
        d.pop(k)
    return {"schema": "vehicle-can-dbc-files/uds-module/1", "module": mod["key"], "function": mod["node"],
            "title": mod["title"], "ecu_model": mod["model"], "identification": mod["identification"], **d}


def _entry(r: UdsRequest, confirmed: dict[str, list[int]]) -> dict:
    did = f"{r.did:04X}" if r.service == 0x22 else f"{r.did:02X}"
    # OBDb command_support ids look like HDR.RAX.22DDDD with OBDb's short 29-bit notation; match on suffix
    conf = sorted({y for cid, ys in confirmed.items()
                   if cid.endswith(f".{r.service:02X}{did}") and _id(r.rx_id, r.extended).endswith(
                       cid.split(".")[1]) for y in ys})
    return {
        "ecu": r.ecu,
        "tx_id": _id(r.tx_id, r.extended),
        "rx_id": _id(r.rx_id, r.extended),
        "service": f"{r.service:02X}",
        "did": did,
        "addressing": "extended" if r.ext_addr else "normal",
        "tx_ext_addr": f"{r.tx_ext_addr:02X}" if r.ext_addr else None,
        "rx_ext_addr": f"{r.rx_ext_addr:02X}" if r.ext_addr else None,
        "fc_required": r.fc_required,
        "response_length": r.response_len(),
        "session": r.session,
        "suggested_period_s": r.period_s,
        "years": r.years,
        "unverified_years": r.unverified_years,
        "unverified": r.unverified,
        "confirmed_years": conf,
        "obd2": r.obd2,
        "source": r.source,
        "source_ref": r.source_ref,
        "signals": [{"name": s.name, "unit": s.unit, "description": s.comment, "group": s.group,
                     "source_name": s.source_name,
                     **({"source": s.source} if s.source != r.source else {})} for s in r.signals],
    }
