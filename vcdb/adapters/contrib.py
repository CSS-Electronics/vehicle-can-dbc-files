"""Contributions adapter: DBC files that users add directly to this repository (contrib/<car key>/, MIT).

One folder per car: vehicle.yaml + broadcast DBC files and / or one UDS DBC in the CSS ISO-TP layout (byte 0 response
service, DID, data: the layout of our own UDS DBCs, see vcdb/ir.py). Folders starting with "_" are templates: They are
checked, but never built. contrib/README.md documents the format for contributors. `python -m vcdb.contrib` runs the
same checks as the build.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import cantools
import yaml

from ..common import DIST, ROOT, slug
from ..ir import ECHO_LEN, Signal, UdsRequest
from ..names import comment_text, dbc_name, shorten, unit_text, value_table

SOURCE = "contrib"
CONTRIB = ROOT / "contrib"
KEYS = {"make", "model", "contributors", "can", "uds"}
CAN_KEYS = {"file", "bus", "years", "note"}
UDS_KEYS = {"file", "years", "request_ids", "sessions"}
BUSES = {"pt", "body", "chassis", "adas", "radar", "vehicle"}  # pt = powertrain, vehicle = a car's main bus
SERVICES = {0x62: 0x22, 0x61: 0x21}  # response service -> request service
KEY_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
HEX_RE = re.compile(r"^([0-9A-F]{3}|[0-9A-F]{8})$")


class Invalid(Exception):
    pass


def folders() -> list[Path]:
    return sorted(p for p in CONTRIB.iterdir() if p.is_dir()) if CONTRIB.exists() else []


def standard_request_id(rx: int, extended: bool) -> int | None:
    """ISO 15765-4: 7E8-7EF answer requests on 7E0-7E7, 18DAF1xx answers 18DAxxF1."""
    if not extended and 0x7E8 <= rx <= 0x7EF:
        return rx - 8
    if extended and rx >> 8 == 0x18DAF1:
        return 0x18DA00F1 | (rx & 0xFF) << 8
    return None


def _years(y, where: str) -> list[int] | None:
    if y is None:
        return None
    if not (isinstance(y, list) and len(y) == 2 and all(isinstance(v, int) for v in y) and 1980 <= y[0] <= y[1] <= 2100):
        raise Invalid(f"{where}: years must be [from, to], e.g. [2019, 2022]")
    return y


def _hex(v, where: str) -> int:
    s = str(v).upper()
    if not HEX_RE.match(s):
        raise Invalid(f"{where}: {v!r} is not a CAN ID in hex (3 or 8 digits, e.g. 7E4 or 18DA10F1)")
    return int(s, 16)


def _load_dbc(path: Path):
    try:
        return cantools.database.load_file(path, strict=True)
    except Exception as e:  # noqa: BLE001 - any parse error is the contributor's to fix
        raise Invalid(f"{path.name}: cannot be read ({e})") from None


def read_uds_dbc(path: Path, request_ids: dict[int, int], sessions: dict[int, str], years: list[int] | None,
                 ref: str) -> list[UdsRequest]:
    """A UDS DBC in the CSS ISO-TP layout -> requests. One message per response ID: Multiplexer S (byte 0, response
    service 0x62 / 0x61), multiplexer R (the DID, multiplexed by S), then the data signals multiplexed by R."""
    db = _load_dbc(path)
    out: list[UdsRequest] = []
    for m in db.messages:
        where = f"{path.name}: {m.name}"
        if m.name.upper().startswith("OBD_"):
            raise Invalid(f"{where}: message names starting with OBD_ are reserved for the CSS Electronics OBD2 DBC")
        s_mux = next((s for s in m.signals if s.name == "S"), None)
        sels = [s for s in m.signals if s.is_multiplexer and s.multiplexer_signal == "S"]
        if not (s_mux and s_mux.is_multiplexer and s_mux.start == 7 and s_mux.length == 8 and sels):
            raise Invalid(f"{where}: not the CSS ISO-TP layout (multiplexer S = byte 0, multiplexer R = DID, "
                          "multiplexed by S)")
        rx = m.frame_id
        tx = request_ids.get(rx) or standard_request_id(rx, m.is_extended_frame)
        if tx is None:
            raise Invalid(f"{where}: no request ID for response ID {rx:X}: add it to request_ids in vehicle.yaml")
        for sel in sels:
            resp = (sel.multiplexer_ids or [None])[0]
            svc = SERVICES.get(resp)
            if svc is None or len(sel.multiplexer_ids) != 1:
                raise Invalid(f"{where}: {sel.name}: response service must be 0x62 (for 22) or 0x61 (for 21)")
            echo = ECHO_LEN[svc]
            if sel.start != 15 or sel.length != (echo - 1) * 8 or sel.byte_order != "big_endian":
                raise Invalid(f"{where}: {sel.name} must be {(echo - 1) * 8} bits from byte 1 (15|{(echo - 1) * 8}@0+)")
            by_did: dict[int, list] = {}
            for s in m.signals:
                if s.multiplexer_signal == sel.name and not s.is_multiplexer:
                    for did in s.multiplexer_ids or []:
                        by_did.setdefault(did, []).append(s)
            for did, sigs in sorted(by_did.items()):
                req = UdsRequest(ecu=dbc_name(m.name), tx_id=tx, rx_id=rx, extended=m.is_extended_frame, service=svc, did=did,
                                 years={"from": years[0], "to": years[1]} if years else None,
                                 session=sessions.get(rx), source=SOURCE, source_ref=ref)
                used: set[str] = set()
                for s in sigs:
                    if s.start < echo * 8:  # Intel: LSB, Motorola: MSB in the lowest byte; both must be in the data
                        raise Invalid(f"{where}: {s.name} overlaps the service / DID bytes")
                    req.signals.append(Signal(
                        name=shorten(dbc_name(s.name), used), start=s.start - echo * 8, length=s.length,
                        byte_order=s.byte_order, signed=s.is_signed, scale=float(s.scale), offset=float(s.offset),
                        unit=unit_text(s.unit or ""), comment=comment_text(s.comment or ""),
                        choices=value_table({int(k): str(v) for k, v in (s.choices or {}).items()}),
                        source_id=s.name))
                out.append(req)
    if not out:
        raise Invalid(f"{path.name}: no UDS signals found")
    return out


def load_folder(folder: Path) -> dict:
    """contrib/<key>/ -> {key, make, model, years, contributors, can: [...], uds: [UdsRequest]}. Raises Invalid."""
    key = folder.name
    template = key.startswith("_")
    yml = folder / "vehicle.yaml"
    if not yml.exists():
        raise Invalid(f"{key}: vehicle.yaml missing")
    try:
        d = yaml.safe_load(yml.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise Invalid(f"{key}/vehicle.yaml: {e}") from None
    if unknown := set(d) - KEYS:
        raise Invalid(f"{key}/vehicle.yaml: unknown fields {sorted(unknown)} (allowed: {sorted(KEYS)})")
    for f in ("make", "model"):
        if not isinstance(d.get(f), (str, int)) or not str(d[f]).strip():
            raise Invalid(f"{key}/vehicle.yaml: {f} missing")
    make, model = str(d["make"]).strip(), str(d["model"]).strip()
    if not template:
        if not KEY_RE.match(key) or not key.startswith(slug(make) + "-"):
            raise Invalid(f"{key}: the folder name must be the car's key, e.g. {slug(f'{make} {model}')}")
        index = DIST / "index.json"
        if index.exists():
            for v in json.loads(index.read_text(encoding="utf-8"))["vehicles"]:
                if slug(f"{v['make']} {v['model']}") == slug(f"{make} {model}") and v["key"] != key:
                    raise Invalid(f"{key}: {make} {model} already exists as {v['key']}: use contrib/{v['key']}/")
    if not isinstance(d.get("contributors"), list) or not d["contributors"]:
        raise Invalid(f"{key}/vehicle.yaml: contributors missing (names or GitHub users)")
    if not d.get("can") and not d.get("uds"):
        raise Invalid(f"{key}/vehicle.yaml: add a broadcast DBC (can) or a UDS DBC (uds)")
    years: set[int] = set()
    car = {"key": key, "make": make, "model": model, "contributors": [str(c) for c in d["contributors"]],
           "can": [], "uds": []}

    def dbc_file(name, where: str) -> Path:
        name = str(name or "")
        if not name.endswith(".dbc") or "/" in name or "\\" in name:
            raise Invalid(f"{where}: file must be a .dbc file name in this folder")
        if not template and not name.startswith(key + "-"):
            raise Invalid(f"{where}: {name}: file names start with the car key ({key}-...)")
        if not (folder / name).exists():
            raise Invalid(f"{where}: {name} not found")
        return folder / name

    for i, c in enumerate(d.get("can") or []):
        where = f"{key}/vehicle.yaml can[{i}]"
        if not isinstance(c, dict) or (unknown := set(c) - CAN_KEYS):
            raise Invalid(f"{where}: allowed fields {sorted(CAN_KEYS)}")
        path = dbc_file(c.get("file"), where)
        if c.get("bus", "vehicle") not in BUSES:
            raise Invalid(f"{where}: bus must be one of {sorted(BUSES)}")
        yr = _years(c.get("years"), where)
        db = _load_dbc(path)
        if not db.messages:
            raise Invalid(f"{path.name}: no messages")
        for m in db.messages:
            if m.name.upper().startswith("OBD_"):
                raise Invalid(f"{path.name}: message names starting with OBD_ are reserved for the CSS Electronics OBD2 DBC")
        if yr:
            years |= set(range(yr[0], yr[1] + 1))
        car["can"].append({"name": path.stem, "file": f"contrib/{key}/{path.name}",
                           "text": path.read_text(encoding="utf-8", errors="replace"), "bus": c.get("bus", "vehicle"),
                           "years": list(range(yr[0], yr[1] + 1)) if yr else [], "note": str(c.get("note") or "")})
    if u := d.get("uds"):
        where = f"{key}/vehicle.yaml uds"
        if not isinstance(u, dict) or (unknown := set(u) - UDS_KEYS):
            raise Invalid(f"{where}: allowed fields {sorted(UDS_KEYS)}")
        path = dbc_file(u.get("file"), where)
        yr = _years(u.get("years"), where)
        ids = {_hex(rx, where): _hex(tx, where) for rx, tx in (u.get("request_ids") or {}).items()}
        sessions = {}
        for rx, ss in (u.get("sessions") or {}).items():
            if not re.match(r"^[0-9A-F]{2}$", str(ss).upper()):
                raise Invalid(f"{where}: session {ss!r} must be one byte in hex, e.g. 03")
            sessions[_hex(rx, where)] = str(ss).upper()
        car["uds"] = read_uds_dbc(path, ids, sessions, yr, f"contrib/{key}/{path.name}")
        if yr:
            years |= set(range(yr[0], yr[1] + 1))
    car["years"] = years
    return car


def load(log: list[dict]) -> list[dict]:
    """All contributions that pass the checks (templates left out). A broken folder is logged, never published."""
    out = []
    for folder in folders():
        if folder.name.startswith("_"):
            continue
        try:
            out.append(load_folder(folder))
        except Invalid as e:
            log.append({"source": SOURCE, "ref": folder.name, "level": "skip", "msg": str(e)})
    return out
