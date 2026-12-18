"""Torque CSV PID list adapter (peternixon/MG-EV-OBD-PID, Apache-2.0).

Columns: Name, ShortName, ModeAndPID (0x22xxxx), Equation, Min Value, Max Value, Units, Header (request ID).
Response ID = Header + 8 (11-bit physical addressing). Derived values (VAL{...}) and LOOKUP() are skipped.
"""
from __future__ import annotations

import csv
import re

from ..common import vendor_dir
from ..ir import UdsRequest
from ..names import comment_text, dbc_name, unit_text
from .torque import Unsupported, to_signal

SOURCE = "mg_ev_pids"
REPO = "peternixon/MG-EV-OBD-PID"


def load_file(rel: str, log: list[dict]) -> list[UdsRequest]:
    path = vendor_dir(REPO) / rel
    reqs: dict[tuple, UdsRequest] = {}
    with path.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh, skipinitialspace=True))
    head = [h.strip() for h in rows[0]]
    for row in rows[1:]:
        if len(row) < len(head):
            continue
        r = dict(zip(head, (c.strip() for c in row)))
        ref = f"{rel}:{r['Name']}"
        m = re.fullmatch(r"(?i)0x(22)([0-9a-f]{4})", r["ModeAndPID"])
        hdr = r.get("Header", "")
        if not m or not re.fullmatch(r"[0-9A-Fa-f]{3}", hdr):
            log.append({"source": SOURCE, "ref": ref, "level": "skip",
                        "msg": f"PID {r['ModeAndPID']} / header {hdr} not a 0x22 request on an 11-bit ID"})
            continue
        try:
            sig = to_signal(dbc_name(r["ShortName"] or r["Name"]), r["Equation"], unit=unit_text(r["Units"]),
                            comment=comment_text(f"{r['Name']} (equation {r['Equation']})"), source_id=r["Name"])
        except Unsupported as e:
            log.append({"source": SOURCE, "ref": ref, "level": "skip",
                        "msg": f"equation '{r['Equation']}' not linear: {e}"})
            continue
        tx = int(hdr, 16)
        k = (tx, int(m[2], 16))
        if k not in reqs:
            reqs[k] = UdsRequest(ecu=f"ECU_{tx + 8:03X}", tx_id=tx, rx_id=tx + 8, extended=False, service=0x22,
                                 did=k[1], source=SOURCE, source_ref=f"{REPO}:{rel}:22{k[1]:04X}")
        reqs[k].signals.append(sig)
    return list(reqs.values())
