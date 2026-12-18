"""Curated adapter: hand-extracted UDS / service 0x21 requests in curated/<source>/*.yaml.

Used for sources whose request definitions live in code rather than data files (e.g. OVMS v3 poll tables in C++),
extracted once by hand with a source_ref (file + line at the pinned commit) per request. See curated/README.md.

Signal layout in the YAML: start_byte = byte offset in the payload after the service + DID echo; start_bit = bit in
that byte (7 = MSB) of the value's MSB (big endian) or LSB (little endian). Both map to the DBC start bit
start_byte * 8 + start_bit relative to the payload (vcdb.ir.Signal.start).
"""
from __future__ import annotations

import yaml

from ..common import ROOT
from ..ir import ECHO_LEN, Signal, UdsRequest
from ..names import comment_text, dbc_name, shorten, unit_text, value_table

CURATED = ROOT / "curated"
ORDERS = {"big_endian", "little_endian"}


class Invalid(Exception):
    pass


def _files(source: str):
    return sorted((CURATED / source).glob("*.yaml"))


def _load(path):
    d = yaml.safe_load(path.read_text(encoding="utf-8"))
    v = d.get("vehicle") or {}
    if not v.get("key") or not v.get("make") or not v.get("model"):
        raise Invalid(f"{path.name}: vehicle key/make/model missing")
    return d


def _years(y) -> dict | None:
    """Request years in the YAML: {from: 2020, to: 2021} / {from: 2022} / [2020, 2021] -> IR year filter."""
    if not y:
        return None
    if isinstance(y, (list, tuple)):
        y = {"from": y[0], "to": y[1]}
    out = {k: int(y[k]) for k in ("from", "to") if y.get(k) is not None}
    return out or None


def _signal(s: dict, used: set[str], ref: str) -> Signal:
    order = s.get("byte_order", "big_endian")
    byte, bit, length = int(s["start_byte"]), int(s.get("start_bit", 7)), int(s["length"])
    if order not in ORDERS or not 0 <= bit <= 7 or byte < 0 or length < 1:
        raise Invalid(f"{ref}:{s.get('name')}: bad layout")
    sig = Signal(
        name=shorten(dbc_name(s["name"]), used),
        start=byte * 8 + bit, length=length, byte_order=order,
        signed=bool(s.get("signed", False)),
        scale=float(s.get("scale", 1)), offset=float(s.get("offset", 0)),
        unit=unit_text(str(s.get("unit") or "")),
        choices=value_table({int(k): str(v) for k, v in (s.get("choices") or {}).items()}),
        comment=comment_text(str(s.get("description") or "")),
        source_id=str(s["name"]), group=str(s.get("group") or ""),
    )
    return sig


def _request(r: dict, source: str, used: set[str]) -> UdsRequest:
    svc, ref = int(r["service"]), str(r["source_ref"])
    if svc not in ECHO_LEN:
        raise Invalid(f"{ref}: service {svc:#x} not supported")
    tx, rx = int(r["tx_id"]), int(r["rx_id"])
    ext = bool(r.get("extended_id", False))
    tx_ea, rx_ea = r.get("tx_ext_addr"), r.get("rx_ext_addr")
    if (tx_ea is None) != (rx_ea is None):
        raise Invalid(f"{ref}: tx_ext_addr and rx_ext_addr must both be set or both null")
    rxs = f"{rx:08X}" if ext else f"{rx:03X}"
    req = UdsRequest(
        ecu=f"{dbc_name(str(r.get('ecu') or 'ECU'))}_{rxs}",
        tx_id=tx, rx_id=rx, extended=ext, service=svc, did=int(r["did"]),
        years=_years(r.get("years")),
        session=r.get("session"), period_s=r.get("period_s"),
        source=source, source_ref=ref,
        tx_ext_addr=None if tx_ea is None else int(tx_ea),
        rx_ext_addr=None if rx_ea is None else int(rx_ea),
    )
    req.signals = [_signal(s, used, ref) for s in r.get("signals") or []]
    return req


def load_dir(source: str, log: list[dict]) -> dict[str, list[UdsRequest]]:
    """curated/<source>/*.yaml -> {vehicle key: [UdsRequest]} (file order, then YAML order)."""
    out: dict[str, list[UdsRequest]] = {}
    for f in _files(source):
        try:
            d = _load(f)
        except Exception as e:  # noqa: BLE001 - a broken file must not stop the build
            log.append({"source": source, "ref": f.name, "level": "skip", "msg": f"unreadable: {e}"})
            continue
        key = d["vehicle"]["key"]
        used: set[str] = set()
        reqs = out.setdefault(key, [])
        for r in d.get("requests") or []:
            ref = f"{f.name}:{r.get('source_ref', '?')}"
            try:
                req = _request(r, source, used)
            except (Invalid, KeyError, TypeError, ValueError) as e:
                log.append({"source": source, "ref": ref, "level": "skip", "msg": str(e)})
                continue
            if req.signals:
                reqs.append(req)
            else:
                log.append({"source": source, "ref": ref, "level": "skip", "msg": "no signals"})
    return out


def vehicles(source: str) -> list[dict]:
    """[{key, make, model, years}] per YAML file (years = [from, to] or None)."""
    res = []
    for f in _files(source):
        v = _load(f)["vehicle"]
        y = v.get("years")
        res.append({"key": v["key"], "make": v["make"], "model": str(v["model"]),
                    "years": [int(y[0]), int(y[1])] if y else None})
    return sorted(res, key=lambda x: x["key"])
