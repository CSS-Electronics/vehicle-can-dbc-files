"""ABRP ev-obd-pids adapter (https://github.com/Iternio-Planning-AB/ev-obd-pids, Apache-2.0).

Each PID file holds ELM327 init/data commands plus a few telemetry signals (soc, voltage, current, ...) with
Torque-style equations. CAN IDs are recovered by replaying the ELM327 header commands (ATSH, ATCP, ATCRA) in
command order; an explicit "ecu" field wins (7E0-7E7 = request header, 7E8-7EF = response ID).
Non-linear equations (boolean logic) are skipped and logged.
"""
from __future__ import annotations

import json
import re

from ..common import vendor_dir
from ..ir import UdsRequest
from ..names import dbc_name
from .torque import Unsupported, to_signal

SOURCE = "abrp"
REPO = "Iternio-Planning-AB/ev-obd-pids"

# ABRP telemetry API keys -> unit, description
UNITS = {
    "soc": ("%", "State of charge (displayed)"), "soh": ("%", "State of health"),
    "soe": ("kWh", "State of energy"), "voltage": ("V", "HV battery voltage"),
    "current": ("A", "HV battery current (ABRP: positive = discharge)"),
    "batt_temp": ("degC", "HV battery temperature"), "ext_temp": ("degC", "Outside temperature"),
    "vehicle_reported_speed": ("km/h", "Vehicle speed"), "speed": ("km/h", "Vehicle speed"),
    "odometer": ("km", "Odometer"), "kwh_charged": ("kWh", "Cumulative energy charged"),
    "capacity": ("kWh", "Battery capacity"), "is_charging": ("", "Charging"),
    "is_dcfc": ("", "DC fast charging"), "is_parked": ("", "Parked"),
}


def _cmds(d: dict, key: str) -> list[str]:
    for k in (key, key.title().replace("_c", "_C"), key[:1].upper() + key[1:]):
        v = d.get(k)
        if isinstance(v, dict):
            return [c for c in v.get("command", []) if isinstance(c, str)]
    return []


def _camel(key: str) -> str:
    return "".join(p[:1].upper() + p[1:] for p in re.split(r"[_\s]+", key.strip("_")) if p)


def parse_command(cmd: str) -> tuple[int, int] | None:
    """'220101' / '03221E3D55555555' -> (service, did)"""
    c = cmd.replace(" ", "").upper()
    m = re.fullmatch(r"(?:0[0-7])?(22)([0-9A-F]{4})(?:[0-9A-F]*)?", c)
    if m and (len(c) in (6, 16) or c.startswith("03")):
        return 0x22, int(m[2], 16)
    m = re.fullmatch(r"(?:0[0-7])?(21)([0-9A-F]{2})([0-9A-F]*)?", c)
    if m and len(c) in (4, 16):
        return 0x21, int(m[2], 16)
    return None


def load_file(rel: str, log: list[dict]) -> list[UdsRequest]:
    path = vendor_dir(REPO) / rel
    d = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(d, dict):
        log.append({"source": SOURCE, "ref": rel, "level": "skip", "msg": "unsupported file layout"})
        return []
    # replay ELM327 state per data command
    state = {"sh": None, "cp": "18", "cra": None}
    ids: dict[str, tuple[int | None, int | None, bool]] = {}

    def apply(c: str):
        u = c.replace(" ", "").upper()
        if u.startswith("ATSH"):
            state["sh"] = u[4:]
        elif u.startswith("ATCP"):
            state["cp"] = u[4:]
        elif u.startswith("ATCRA"):
            state["cra"] = u[5:] or None
        elif u.startswith("ATSP"):
            pass

    for c in _cmds(d, "init_commands"):
        apply(c)
    for c in _cmds(d, "data_commands"):
        if c.upper().startswith("AT"):
            apply(c)
            continue
        sh, cra = state["sh"], state["cra"]
        ext = bool((sh and len(sh) == 6) or (cra and len(cra) == 8))
        tx = int((state["cp"] + sh) if sh and len(sh) == 6 else sh, 16) if sh else None
        rx = int(cra, 16) if cra else None
        ids[c.replace(" ", "").upper()] = (tx, rx, ext)

    reqs: dict[tuple, UdsRequest] = {}
    for key, v in d.items():
        if not (isinstance(v, dict) and "equation" in v):
            continue
        ref = f"{rel}:{key}"
        cmd = str(v.get("command", "")).replace(" ", "").upper()
        sd = parse_command(cmd)
        if not sd:
            log.append({"source": SOURCE, "ref": ref, "level": "skip", "msg": f"command {cmd} not 0x22/0x21"})
            continue
        tx, rx, ext = ids.get(cmd, (None, None, False))
        ecu = str(v.get("ecu") or "").upper()
        if re.fullmatch(r"7E[0-7]", ecu):
            tx, rx = int(ecu, 16), int(ecu, 16) + 8
        elif re.fullmatch(r"7E[89A-F]", ecu):
            rx = int(ecu, 16)
            tx = tx if tx is not None else rx - 8
        elif re.fullmatch(r"[0-9A-F]{3}", ecu):
            rx = int(ecu, 16)
        if rx is not None and tx is None and not ext and 0x7E8 <= rx <= 0x7EF:
            tx = rx - 8
        if tx is None or rx is None:
            log.append({"source": SOURCE, "ref": ref, "level": "skip", "msg": "request/response ID not derivable"})
            continue
        unit, desc = UNITS.get(key, ("", key.strip("_").replace("_", " ")))
        try:
            sig = to_signal(dbc_name(_camel(key)), v["equation"], unit=unit,
                            comment=f"{desc} (ABRP key '{key}', equation {v['equation']})",
                            source_id=key)
        except Unsupported as e:
            log.append({"source": SOURCE, "ref": ref, "level": "skip",
                        "msg": f"equation '{v['equation']}' not linear: {e}"})
            continue
        if v.get("type") == "Boolean" and sig.length == 1:
            sig.choices = {0: "No", 1: "Yes"}
        k = (tx, rx, sd)
        if k not in reqs:
            rx_txt = f"{rx:08X}" if ext else f"{rx:03X}"
            reqs[k] = UdsRequest(ecu=f"ECU_{rx_txt}", tx_id=tx, rx_id=rx, extended=ext, service=sd[0],
                                 did=sd[1], source=SOURCE, source_ref=f"{REPO}:{rel}:{cmd}")
        reqs[k].signals.append(sig)
    return list(reqs.values())
