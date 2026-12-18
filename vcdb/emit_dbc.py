"""UDS DBC writer. Same concept as the CSS EV data pack UDS DBCs (v2.4+):

    BO_ <response ID> <Ecu>_<RespID>: <len>
     SG_ S M : 7|8@0+          service byte (0x62 / 0x61), hidden via SignalIgnore
     SG_ R m98M : 15|16@0+     DID (service 0x22), hidden via SignalIgnore
     SG_ R21 m97M : 15|8@0+    local ID (service 0x21), only when used
     SG_ <signal> m<DID> : ... data signals (extended multiplexing, SG_MUL_VAL_)
    TransportProtocolType "ISOTP" per message (CSS MF4 decoders / webCAN reassemble ISO-TP and strip the header)

Output: ASCII, CRLF, single final newline (the dbc-checks `format` rules).
"""
from __future__ import annotations

import math
from collections import defaultdict

from . import dbcmeta
from .ir import Signal, UdsRequest, year_set, years_union
from .names import shorten
from .obd2 import label, shares_obd2_id

NS = ["NS_DESC_", "CM_", "BA_DEF_", "BA_", "VAL_", "CAT_DEF_", "CAT_", "FILTER", "BA_DEF_DEF_", "EV_DATA_",
      "ENVVAR_DATA_", "SGTYPE_", "SGTYPE_VAL_", "BA_DEF_SGTYPE_", "BA_SGTYPE_", "SIG_TYPE_REF_", "VAL_TABLE_",
      "SIG_GROUP_", "SIG_VALTYPE_", "SIGTYPE_VALTYPE_", "BO_TX_BU_", "BA_DEF_REL_", "BA_REL_", "BA_DEF_DEF_REL_",
      "BU_SG_REL_", "BU_EV_REL_", "BU_BO_REL_", "SG_MUL_VAL_"]

RESP_SVC = {0x22: 0x62, 0x21: 0x61}
SELECTOR = {0x22: ("R", 15, 16), 0x21: ("R21", 15, 8)}


def num(x: float) -> str:
    if float(x).is_integer():
        return str(int(x))
    return f"{x:.12g}"


def phys_range(s: Signal) -> tuple[float, float]:
    """Full raw range in physical units, so the CSS decoders never NULL a valid raw value - narrowed by the
    source's null bounds (OBDb nullmin / nullmax: values at or beyond them mean "no value"), which the CSS
    decoders then write as NULL."""
    if s.signed:
        lo, hi = -(2 ** (s.length - 1)), 2 ** (s.length - 1) - 1
    else:
        lo, hi = 0, 2 ** s.length - 1
    if s.scale > 0 and not s.choices:
        if s.null_min is not None:
            lo = max(lo, math.floor((s.null_min - s.offset) / s.scale + 1e-9) + 1)
        if s.null_max is not None:
            hi = min(hi, math.ceil((s.null_max - s.offset) / s.scale - 1e-9) - 1)
        if lo > hi:  # bounds leave nothing: ignore them
            return phys_range(Signal(**{**s.__dict__, "null_min": None, "null_max": None}))
    a, b = lo * s.scale + s.offset, hi * s.scale + s.offset
    return (round(min(a, b), 9), round(max(a, b), 9))


def fmt_years(y: dict | None) -> str:
    if not y:
        return ""
    parts = []
    if "from" in y and "to" in y and y["from"] <= y["to"]:
        parts.append(f"{y['from']}-{y['to']}")
    elif "from" in y and "to" in y:  # OBDb wrap-around: <= to OR >= from
        parts.append(f"<={y['to']} or >={y['from']}")
    elif "from" in y:
        parts.append(f"{y['from']}+")
    elif "to" in y:
        parts.append(f"<={y['to']}")
    if y.get("years"):
        parts.append(",".join(map(str, y["years"])))
    return " / ".join(parts)


def merge_requests(requests: list[UdsRequest], log: list[dict], vehicle: str,
                   universe: set[int] | None = None) -> dict[int, list[UdsRequest]]:
    """Group by response ID. Requests with the same (rx, service, DID) are merged into the first one; signals
    whose bits overlap an existing signal of that DID are dropped and logged (a DBC cannot hold both).
    A drop between requests for disjoint model years is flagged `year_conflict` (the build then splits the DBC
    into model-year bands)."""
    universe = universe or set()
    by_key: dict[tuple, UdsRequest] = {}
    origin: dict[int, set[int]] = {}  # id(signal) -> model years of the request it came from
    for r in requests:
        k = (r.rx_id, r.service, r.did)
        if k not in by_key:
            by_key[k] = UdsRequest(**{**r.__dict__, "signals": []})
        tgt = by_key[k]
        tgt.years = years_union(tgt.years, r.years, universe)
        r_years = year_set(r.years, universe)
        for s in r.signals:
            bits = s.payload_bits()
            hits = [t for t in tgt.signals if t.payload_bits() & bits]
            if hits:
                dup = next((t for t in hits if t.payload_bits() == bits and t.scale == s.scale
                            and t.offset == s.offset), None)
                yc = bool(universe) and all(not (origin[id(t)] & r_years) for t in hits)
                log.append({"vehicle": vehicle, "level": "drop", "ref": r.source_ref, "year_conflict": yc,
                            "units": [s.unit, (dup or hits[0]).unit],
                            "kept_ref": next((q.source_ref for q in requests if hits[0] in q.signals), ""),
                            "msg": f"{s.source_id or s.name}: same bits as {dup.source_id or dup.name}"
                            if dup else f"{s.source_id or s.name}: overlaps "
                                        f"{', '.join(t.source_id or t.name for t in hits[:2])} in DID "
                                        f"{r.did:04X} - dropped"
                                        + (" (other model years)" if yc else "")})
                continue
            origin[id(s)] = r_years
            s.source = r.source
            tgt.signals.append(s)
    grouped: dict[int, list[UdsRequest]] = defaultdict(list)
    for k in sorted(by_key):
        grouped[k[0]].append(by_key[k])
    return grouped


def build_uds_dbc(requests: list[UdsRequest], title: str, log: list[dict], vehicle: str,
                  universe: set[int] | None = None, origins: dict[str, list[tuple[str, str]]] | None = None) -> tuple[str, list]:
    """Returns (dbc text, merged requests with final DBC signal names). origins = {source: [(url, license)]}; the file
    names those that have signals in it."""
    grouped = merge_requests(requests, log, vehicle, universe)
    lines = ['VERSION ""', "", "", "NS_ :"] + [f"    {n}" for n in NS] + ["", "BS_:", "", "BU_:", "", ""]
    used = {s.source for rs in grouped.values() for r in rs for s in r.signals}
    origin = list(dict.fromkeys(o for src, os_ in (origins or {}).items() if src in used for o in os_))
    cms = [f'CM_ "{title} Provided by {dbcmeta.COMPANY}. Converted from: {dbcmeta.origin_text(origin)}.";']
    vals, muls, attrs = [], [], []
    merged: list[UdsRequest] = []
    used_msg: set[str] = set()
    for rx, reqs in grouped.items():
        ext = reqs[0].extended
        dbc_id = rx | 0x80000000 if ext else rx
        name = shorten(reqs[0].ecu, used_msg)
        if name.upper().startswith("OBD_"):  # the MF4 decoders need other message names than in our OBD2 DBC
            raise ValueError(f"{vehicle}: message name {name} is reserved for the CSS Electronics OBD2 DBC")
        dlc = max(8, max(r.response_len() for r in reqs))
        lines.append(f"BO_ {dbc_id} {name}: {dlc} Vector__XXX")
        lines.append(' SG_ S M : 7|8@0+ (1,0) [0|255] "" Vector__XXX')
        used_sig = {"s", "r", "r21"}
        for svc in sorted({r.service for r in reqs}, reverse=True):
            sel, start, ln = SELECTOR[svc]
            lines.append(f' SG_ {sel} m{RESP_SVC[svc]}M : {start}|{ln}@0+ (1,0) [0|{2 ** ln - 1}] "" Vector__XXX')
            muls.append(f"SG_MUL_VAL_ {dbc_id} {sel} S {RESP_SVC[svc]}-{RESP_SVC[svc]};")
            attrs.append(f'BA_ "SignalIgnore" SG_ {dbc_id} {sel} 1;')
        tx_ids = sorted({r.tx_id for r in reqs})
        ea = reqs[0].ext_addr
        shared = shares_obd2_id(reqs[0])
        who = reqs[0].ecu.removeprefix("UDS_").rsplit("_", 1)[0]
        if ea:
            pairs = sorted({(r.tx_id, r.tx_ext_addr, r.rx_ext_addr) for r in reqs})
            tx_id, tx_ea, rx_ea = pairs[0]
            cms.append(f'CM_ BO_ {dbc_id} "Responses from {who} (request ID {tx_id:X}). '
                       f"ISO-TP EXTENDED addressing: every CAN frame starts with an address byte "
                       f"(requests: {tx_ea:02X}, responses: {rx_ea:02X}). Remove it from each frame, then reassemble: "
                       f"the payload is byte 0 = service, then DID, then data. CSS MF4 decoders and webCAN do not "
                       f"support this yet; use e.g. python-can + can-isotp (AddressingMode.Extended_11bits, "
                       f'txid={tx_id:#X}, rxid={rx:#X}, target_address={tx_ea:#04X}, source_address={rx_ea:#04X}).";')
            attrs.append(f'BA_ "IsoTpAddressing" BO_ {dbc_id} 1;')
            attrs.append(f'BA_ "IsoTpTxId" BO_ {dbc_id} {tx_id};')
            attrs.append(f'BA_ "IsoTpTxAddress" BO_ {dbc_id} {tx_ea};')
            attrs.append(f'BA_ "IsoTpRxAddress" BO_ {dbc_id} {rx_ea};')
            if len(pairs) > 1:
                log.append({"vehicle": vehicle, "level": "warn", "msg": f"{name}: several request IDs / address "
                            f"bytes share response ID {rx:X}: {pairs}"})
        else:
            cms.append(f'CM_ BO_ {dbc_id} "UDS responses from {who} (request ID '
                       f'{", ".join(f"{t:X}" for t in tx_ids)}). ISO-TP payload: byte 0 = service, then DID, then data.'
                       + (" This CAN ID also carries standard OBD2 responses (service 01): decode those with the CSS "
                          "Electronics OBD2 DBC." if shared else "") + '";')
        for r in reqs:
            sel = SELECTOR[r.service][0]
            echo_bits = r.echo_len * 8
            for s in r.signals:
                s.name = shorten(s.name, used_sig)
                lo, hi = phys_range(s)
                order = "1" if s.byte_order == "little_endian" else "0"
                sign = "-" if s.signed else "+"
                lines.append(f" SG_ {s.name} m{r.did} : {s.start + echo_bits}|{s.length}@{order}{sign} "
                             f'({num(s.scale)},{num(s.offset)}) [{num(lo)}|{num(hi)}] "{s.unit}" Vector__XXX')
                muls.append(f"SG_MUL_VAL_ {dbc_id} {s.name} {sel} {r.did}-{r.did};")
                did_txt = f"{r.did:04X}" if r.service == 0x22 else f"{r.did:02X}"
                note = f"Request {r.tx_id:X} {r.service:02X} {did_txt}"
                if r.years:
                    note += f", model years {fmt_years(r.years)}"
                if r.unverified:
                    note += ", unverified in source"
                if r.obd2:
                    note = f"Standard {label(r.did)} over UDS, source name {s.source_name}. {note}"
                cms.append(f'CM_ SG_ {dbc_id} {s.name} "{(s.comment.rstrip(". ") + ". " if s.comment else "")}{note}.";')
                if s.choices:
                    vals.append(f"VAL_ {dbc_id} {s.name} " +
                                " ".join(f'{k} "{v}"' for k, v in sorted(s.choices.items())) + " ;")
            merged.append(r)
        attrs.append(f'BA_ "SignalIgnore" SG_ {dbc_id} S 1;')
        attrs.append(f'BA_ "VFrameFormat" BO_ {dbc_id} {1 if ext else 0};')
        attrs.append(f'BA_ "TransportProtocolType" BO_ {dbc_id} "ISOTP";')
        lines.append("")
    lines.append("")
    lines += cms
    lines += [
        'BA_DEF_ SG_  "SignalIgnore" INT 0 1;',
        'BA_DEF_ BO_  "VFrameFormat" ENUM  "StandardCAN","ExtendedCAN","StandardCAN_FD","ExtendedCAN_FD","J1939PG";',
        'BA_DEF_ BO_  "MessageIgnore" INT 0 1;',
        'BA_DEF_ BO_  "TransportProtocolType" STRING ;',
        'BA_DEF_  "BusType" STRING ;',
        'BA_DEF_  "ProtocolType" STRING ;',
        *dbcmeta.DEFS,
        'BA_DEF_DEF_  "SignalIgnore" 0;',
        'BA_DEF_DEF_  "VFrameFormat" "";',
        'BA_DEF_DEF_  "MessageIgnore" 0;',
        'BA_DEF_DEF_  "TransportProtocolType" "";',
        'BA_DEF_DEF_  "BusType" "";',
        'BA_DEF_DEF_  "ProtocolType" "";',
        *dbcmeta.DEF_DEFS,
        'BA_ "BusType" "CAN";',
        'BA_ "ProtocolType" "";',
        *dbcmeta.values([u for u, _ in origin]),
    ]
    if any(r.ext_addr for r in merged):  # keep Vector order: all BA_DEF_, then BA_DEF_DEF_, then BA_
        i = next(i for i, ln in enumerate(lines) if ln.startswith("BA_DEF_DEF_"))
        lines[i:i] = ['BA_DEF_ BO_  "IsoTpAddressing" ENUM  "Normal","Extended";',
                      'BA_DEF_ BO_  "IsoTpTxId" INT 0 536870911;',
                      'BA_DEF_ BO_  "IsoTpTxAddress" INT 0 255;',
                      'BA_DEF_ BO_  "IsoTpRxAddress" INT 0 255;']
        i = next(i for i, ln in enumerate(lines) if ln.startswith("BA_ "))
        lines[i:i] = ['BA_DEF_DEF_  "IsoTpAddressing" "Normal";',
                      'BA_DEF_DEF_  "IsoTpTxId" 0;',
                      'BA_DEF_DEF_  "IsoTpTxAddress" 0;',
                      'BA_DEF_DEF_  "IsoTpRxAddress" 0;']
    lines += attrs + vals + muls
    text = "\r\n".join(lines).rstrip("\r\n") + "\r\n"
    return text, merged
