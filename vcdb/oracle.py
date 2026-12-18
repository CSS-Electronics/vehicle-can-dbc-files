"""OBDb test oracle: decode OBDb's captured responses (tests/test_cases/<year>/commands/*.yaml) with OUR UDS DBC and
compare with OBDb's expected values. Proves the bit/scale conversion end to end, incl. ISO-TP reassembly as the CSS
decoders do it (header stripped, payload starts with the response service byte)."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

import cantools

from .common import load_yaml, vendor_dir


def reassemble_all(frames: list[bytes]) -> list[bytes]:
    """ISO-TP (normal addressing) -> list of complete payloads (incomplete ones are dropped)."""
    msgs = []
    out = b""
    total = None
    for d in frames:
        if not d:
            continue
        pci = d[0] >> 4
        if pci == 0:
            ln = d[0] & 0x0F
            if ln == 0 and len(d) > 1:  # CAN FD single frame escape
                ln, data = d[1], d[2:]
            else:
                data = d[1:]
            msgs.append(data[:ln])
        elif pci == 1:
            total = ((d[0] & 0x0F) << 8) | d[1]
            out = d[2:]
        elif pci == 2 and total is not None:
            out += d[1:]
            if len(out) >= total:
                msgs.append(out[:total])
                total = None
        # pci 3 = flow control: ignored
    return msgs


def reassemble(frames: list[bytes], prefix: bytes = b"") -> bytes | None:
    """Last complete payload starting with `prefix` (response service + DID echo); OBDb's expected values
    refer to the last response when a test case holds several."""
    hits = [p for p in reassemble_all(frames) if p.startswith(prefix)]
    return hits[-1] if hits else None


def parse_response(text: str, rx_id: int, extended: bool, rx_ext_addr: int | None = None) -> list[bytes]:
    """Frames from rx_id. With ISO-TP extended addressing only frames starting with rx_ext_addr are kept, and
    that address byte is removed (as can-isotp does), so the rest reassembles like normal addressing."""
    frames = []
    idlen = 8 if extended else 3
    for line in str(text).splitlines():
        line = line.replace(" ", "").strip().upper()
        if len(line) <= idlen or not re.fullmatch(r"[0-9A-F]+", line):
            continue
        if int(line[:idlen], 16) != rx_id:
            continue
        d = bytes.fromhex(line[idlen:] if len(line[idlen:]) % 2 == 0 else line[idlen:] + "0")
        if rx_ext_addr is not None:
            if not d or d[0] != rx_ext_addr:
                continue
            d = d[1:]
        frames.append(d)
    return frames


def obdb_fmt_index(repo: str) -> dict[str, list[tuple]]:
    """{signal id: [((from, to) or None, hdr, fmt)]}: a model-year file (e.g. 2017-2017.json) overrides default.json
    for its years, so the same id can carry different formats."""
    idx: dict[str, list[tuple]] = {}
    for f in sorted((vendor_dir(f"OBDb/{repo}") / "signalsets" / "v3").glob("*.json")):
        m = re.fullmatch(r"(\d{4})-(\d{4})", f.stem)
        span = (int(m[1]), int(m[2])) if m else None
        for c in json.loads(f.read_text(encoding="utf-8"))["commands"]:
            for s in c["signals"]:
                idx.setdefault(s["id"], []).append((span, c["hdr"].upper(), s["fmt"]))
    return idx


def fmt_for(entries: list[tuple], year: str, hdr: str) -> dict:
    """The same id can also sit under several headers (e.g. Ford Edge EDGE_GEAR on 7DF and 7E0)."""
    y = int(year) if year.isdigit() else None
    same_hdr = [e for e in entries if e[1] == hdr] or entries
    for span, _, fmt in same_hdr:
        if span and y is not None and span[0] <= y <= span[1]:
            return fmt
    return next((fmt for span, _, fmt in same_hdr if span is None), same_hdr[0][2])


def obdb_view(fmt: dict, value: float):
    """Apply OBDb's clamp / null bounds / enum mapping to a decoded raw-scaled value."""
    if "map" in fmt:
        m = fmt["map"].get(str(int(value)))
        return (m["value"] if isinstance(m, dict) else m) if m is not None else None
    lo, hi = fmt.get("min", 0), fmt["max"]
    if hi > lo:
        value = max(lo, min(value, hi))
    if fmt.get("nullmin") is not None and value <= fmt["nullmin"]:
        return None
    if fmt.get("nullmax") is not None and value >= fmt["nullmax"]:
        return None
    return value


def run(repo: str, dbc_path: Path, merged_requests, years: set[int] | None = None) -> dict:
    """Decode the OBDb captured responses (optionally only model `years`) with our DBC and compare."""
    db = cantools.database.load_file(str(dbc_path), strict=False)
    fmts = obdb_fmt_index(repo)
    # (rx, service, did) -> {source_id: dbc signal name}
    names = {}
    req_by_ref = {}
    for r in merged_requests:
        names.setdefault((r.rx_id, r.service, r.did), {}).update({s.source_id: s.name for s in r.signals})
        req_by_ref[(r.rx_id, r.service, r.did)] = r
    res = {"cases": 0, "values": 0, "pass": 0, "fail": [], "skipped_cases": 0}
    tc = vendor_dir(f"OBDb/{repo}") / "tests" / "test_cases"
    for f in sorted(tc.glob("*/commands/*.yaml")):
        yr = f.parent.parent.name
        if years is not None and yr.isdigit() and int(yr) not in years:
            continue
        d = load_yaml(f) or {}
        cid = str(d.get("command_id", ""))
        m = re.match(r"([0-9A-F]+)\.(?:([0-9A-F]*)\.)?(2[12])([0-9A-F]+)", cid.upper())
        if not m:
            continue
        svc, did = int(m[3], 16), int(m[4], 16)
        cands = [k for k in names if k[1] == svc and k[2] == did]
        hdr, rax = m[1], m[2] or ""
        em = re.search(r"[|,]E=([0-9A-F]{2})", cid.upper())
        eax = int(em[1], 16) if em else None
        key = None
        for k in cands:
            r = req_by_ref[k]
            rx_txt = f"{r.rx_id:08X}" if r.extended else f"{r.rx_id:03X}"
            tx_txt = f"{r.tx_id:08X}" if r.extended else f"{r.tx_id:03X}"
            if (r.tx_ext_addr if r.ext_addr else None) != eax:
                continue
            if (rx_txt.endswith(rax) if rax else hdr in tx_txt):  # no rax in the file name: OBDb default response ID
                key = k
                break
        if key is None:
            res["skipped_cases"] += len(d.get("test_cases") or [])
            continue
        r = req_by_ref[key]
        dbc_id = r.rx_id | 0x80000000 if r.extended else r.rx_id
        msg = db.get_message_by_frame_id(dbc_id)
        for case in d.get("test_cases") or []:
            echo = bytes([r.service + 0x40]) + r.did.to_bytes(r.echo_len - 1, "big")
            payload = reassemble(parse_response(case.get("response", ""), r.rx_id, r.extended,
                                                r.rx_ext_addr if r.ext_addr else None), echo)
            if payload is None:
                res["skipped_cases"] += 1
                continue
            res["cases"] += 1
            data = payload.ljust(msg.length, b"\x00")[: max(msg.length, len(payload))]
            try:
                dec = msg.decode(data, decode_choices=False, scaling=True, allow_truncated=True,
                                 allow_excess=True)
            except Exception as e:  # noqa: BLE001
                res["fail"].append({"file": f.name, "error": str(e)})
                continue
            for sid, expected in (case.get("expected_values") or {}).items():
                name = names[key].get(sid)
                if name is None or sid not in fmts:
                    continue  # dropped / skipped signal: reported elsewhere
                res["values"] += 1
                got = dec.get(name)
                view = obdb_view(fmt_for(fmts[sid], yr, hdr), got) if got is not None else None
                ok = (view == expected) if not isinstance(expected, (int, float)) or view is None \
                    else math.isclose(view, expected, rel_tol=1e-5, abs_tol=1e-5)
                if ok:
                    res["pass"] += 1
                else:
                    res["fail"].append({"file": f.name, "signal": sid, "expected": expected, "got": view})
    return res
