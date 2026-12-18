"""Discrepancy reports: our generated UDS DBCs / request lists vs. reference data.

    python -m vcdb.crosscheck [--evpack <dir>]

References (none of them feed the build; GPL / no-license sources are compared here only, no data is copied):
  * CSS EV data pack DBCs + CANedge transmit lists (dir with dbc_files/ and transmit_lists/)
  * JejuSoul OBD-PIDs-for-HKMC-EVs Torque CSVs (Kona / Niro EV)
  * CanZE field definitions (Renault ZOE Ph1 + Ph2)
  * merge conflicts between our own sources (build log)

Every signal is normalized to (response ID, request service, DID, payload bits, signed, scale, offset), with the
payload starting after the service + DID echo. Classes per reference signal:
  match        same bits and same scaling
  unit         same bits, same value in another unit (e.g. s vs h)
  scaling      same bits, different scale / offset / signedness
  layout       overlaps one of our signals in the same response, but not the same bits
  not_covered  the DID is in our data, these bits are not
  no_request   we have no request for this response ID + DID
Output: reports/crosscheck.md + reports/crosscheck.json
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .adapters.torque import Unsupported, to_signal
from .dbcfix import LINT, LINT_PY
from .common import DIST, REPORTS, write_json
from .format import load_requests
from .ir import ECHO_LEN

EVPACK_DEFAULT = Path.home() / "Downloads" / "ev-data-pack-v10" / "electric_cars"
JEJU = "JejuSoul__OBD-PIDs-for-HKMC-EVs"
CANZE = "fesch__CanZE"

# reference -> our vehicle keys
EVPACK_DBCS = {
    "can1-hyundai-kia-uds-v2.4.dbc": ["kia-ev6", "hyundai-kona-electric"],
    "can1-vw-skoda-audi-uds-v2.5.dbc": ["volkswagen-id4", "skoda-enyaq"],
    "can1-nissan-leaf-uds-v2.4.dbc": ["nissan-leaf"],
}
EVPACK_TX = {
    "Hyundai-Kia": ["kia-ev6", "hyundai-kona-electric"],
    "VW-Skoda-Audi": ["volkswagen-id4", "skoda-enyaq"],
    "Nissan-Leaf": ["nissan-leaf"],
}
JEJU_FILES = ("Hyundai Kona EV & Kia Niro EV/extendedpids", ["hyundai-kona-electric"])
CANZE_DIRS = (["ZOE", "ZOE_Ph2"], ["renault-zoe"])
# broadcast DBC pairs: (EV pack file, our dist file) - compared with canedge-dbc dbc_diff.py
BROADCAST_PAIRS = [("can1-tesla-model-3.dbc", "mit/model3dbc/Model3CAN.dbc")]


@dataclass
class Sig:
    name: str
    rx: int
    svc: int                 # request service (0x22 / 0x21)
    did: int
    bits: frozenset          # payload-relative, byte*8 + bit (bit 0 = LSB)
    signed: bool
    scale: float
    offset: float
    unit: str = ""
    ref: str = ""

    def desc(self):
        lo, n = min(self.bits), len(self.bits)
        s = "s" if self.signed else "u"
        return f"{self.name} [byte {lo // 8}, {n}b {s}, x{self.scale:g} {self.offset:+g}]"


# ---------------------------------------------------------------- DBC parsing (ours + EV pack, both layouts)

SG_RE = re.compile(r'^\s*SG_\s+(\w+)\s+(M|m\d+M?|)\s*:\s*(\d+)\|(\d+)@([01])([+-])\s*\(([^,]+),([^)]+)\)'
                   r'\s*\[[^\]]*\]\s*"([^"]*)"')
BO_RE = re.compile(r"^BO_\s+(\d+)\s+(\w+)\s*:")
MULVAL_RE = re.compile(r"^SG_MUL_VAL_\s+(\d+)\s+(\w+)\s+(\w+)\s+(\d+)-(\d+)")


def dbc_bits(start: int, length: int, little: bool) -> set[int]:
    if little:
        return {start + i for i in range(length)}
    bits, pos = set(), start
    for _ in range(length):
        bits.add(pos)
        pos = pos - 1 if pos % 8 else pos + 15
    return bits


def parse_uds_dbc(path: Path) -> list[Sig]:
    """Extended-multiplexed UDS DBC (service selector S, DID selector R/R21/...) -> Sig list.
    Handles the CSS ISO-TP layout (S at byte 0) and the legacy layout (S at byte 1)."""
    msgs: dict[int, dict] = {}
    cur = None
    mulval: dict[tuple, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if m := BO_RE.match(line):
            fid = int(m[1]) & 0x1FFFFFFF
            cur = msgs.setdefault(fid, {"name": m[2], "sigs": []})
        elif (m := SG_RE.match(line)) and cur is not None:
            cur["sigs"].append(m.groups())
        elif m := MULVAL_RE.match(line):
            mulval[(int(m[1]) & 0x1FFFFFFF, m[2])] = m[3]
    out = []
    for rx, msg in msgs.items():
        sw = [g for g in msg["sigs"] if g[1] == "M"]
        if len(sw) != 1:
            continue
        s = sw[0]
        sbyte = min(dbc_bits(int(s[2]), int(s[3]), s[4] == "1")) // 8
        # DID selectors: name -> request service, from their S mux value (0x62 -> 0x22)
        selectors = {g[0]: int(g[1][1:-1]) - 0x40 for g in msg["sigs"] if g[1].startswith("m") and g[1].endswith("M")}
        if not selectors:
            continue
        for g in msg["sigs"]:
            if not g[1].startswith("m") or g[1].endswith("M"):
                continue
            selname = mulval.get((rx, g[0])) or (next(iter(selectors)) if len(selectors) == 1 else None)
            if selname not in selectors or selectors[selname] not in ECHO_LEN:
                continue
            svc = selectors[selname]
            shift = 8 * (sbyte + ECHO_LEN[svc])
            bits = {b - shift for b in dbc_bits(int(g[2]), int(g[3]), g[4] == "1")}
            if min(bits) < 0:
                continue
            out.append(Sig(g[0], rx, svc, int(g[1][1:]), frozenset(bits), g[5] == "-", float(g[6]),
                           float(g[7]), g[8], f"{path.name}:{msg['name']}"))
    return out


def ours(key: str) -> tuple[list[Sig], dict]:
    d = next((p for p in DIST.glob(f"*/uds/{key}") if p.is_dir()), None)
    if d is None:
        return [], {}
    reqs = load_requests(d / "uds-requests.json")
    sigs = [s for f in sorted(d.glob(f"{key}-uds*.dbc")) for s in parse_uds_dbc(f)]
    return sigs, reqs


# ---------------------------------------------------------------- reference loaders

def load_torque_csv(path: Path, label: str) -> tuple[list[Sig], list[str]]:
    """JejuSoul-style Torque CSV: Name,ShortName,ModeAndPID,Equation,Min,Max,Unit,Header (no header row)."""
    sigs, skipped = [], []
    with path.open(encoding="utf-8-sig", errors="replace", newline="") as fh:
        for row in csv.reader(fh):
            if len(row) < 8 or not row[2].lower().startswith("0x"):
                continue
            name, pid, eq, unit, hdr = row[0].strip(), row[2].strip(), row[3].strip(), row[6].strip(), row[7].strip()
            m = re.fullmatch(r"(?i)0x(2[12])([0-9a-f]{2,4})", pid)
            if not m or not re.fullmatch(r"[0-9A-Fa-f]{3}", hdr):
                skipped.append(f"{name}: {pid}/{hdr}")
                continue
            # Torque '<' / '>' are bit shifts
            eq2 = re.sub(r"(?<![<>])<(?![<>=])", "<<", re.sub(r"(?<![<>])>(?![<>=])", ">>", eq))
            try:
                s = to_signal("x", eq2)
            except Unsupported as e:
                skipped.append(f"{name}: '{eq}' ({e})")
                continue
            sigs.append(Sig(name, int(hdr, 16) + 8, int(m[1], 16), int(m[2], 16), frozenset(s.payload_bits()),
                            s.signed, s.scale, s.offset, unit, f"{label}:{path.name}"))
    return sigs, skipped


def load_canze(path: Path, label: str) -> tuple[list[Sig], list[str]]:
    """CanZE *_Fields.csv: SID,ID(rx),startBit,endBit,resolution,offset(before multiply),decimals,unit,
    requestID,responseID,options,name[,list]. Bits count MSB-first from the response service byte."""
    sigs, skipped = [], []
    with path.open(encoding="utf-8", errors="replace", newline="") as fh:
        for row in csv.reader(fh):
            if len(row) < 12 or row[0].startswith("#"):
                continue
            rid, req, name = row[1].strip(), row[8].strip(), row[11].strip()
            m = re.fullmatch(r"(?i)(2[12])([0-9a-f]{2,4})", req)
            if not m or len(m[2]) != (4 if m[1] == "22" else 2):
                continue
            try:
                frm, to, res, off, opt = int(row[2]), int(row[3]), float(row[4]), float(row[5]), int(row[10], 16)
            except ValueError:
                skipped.append(f"{name}: unparsable row")
                continue
            if opt & 0x600:  # string / hex string
                continue
            svc = int(m[1], 16)
            first = frm - 8 * ECHO_LEN[svc]
            if first < 0 or to < frm:
                continue
            bits = set()
            for i in range(first, first + to - frm + 1):
                bits.add((i // 8) * 8 + 7 - i % 8)
            sigs.append(Sig(name, int(rid, 16), svc, int(m[2], 16), frozenset(bits), bool(opt & 0x100),
                            res, -off * res, row[7].strip(), f"{label}:{path.parent.name}/{path.name}"))
    return sigs, skipped


# ---------------------------------------------------------------- comparison

def close(a, b, tol=1e-6):
    return abs(a - b) <= tol * max(1.0, abs(a), abs(b))


def norm_unit(u: str) -> str:
    u = u.strip().lower().replace("°", "").replace("deg", "")
    return {"celsius": "c", "hours": "h", "hour": "h", "seconds": "s", "sec": "s", "percent": "%"}.get(u, u)


def unit_conversion(r: Sig, o: Sig) -> bool:
    """Same quantity in other units: units differ and physical values differ by a constant factor."""
    if not (r.unit and o.unit) or norm_unit(r.unit) == norm_unit(o.unit) or not o.scale:
        return False
    k = r.scale / o.scale
    return close(r.offset, o.offset * k, 1e-4)


def compare(refs: list[Sig], mine: list[Sig]) -> list[dict]:
    by_did = defaultdict(list)
    by_rx = defaultdict(list)
    for s in mine:
        by_did[(s.rx, s.svc, s.did)].append(s)
        by_rx[s.rx].append(s)
    rows = []
    for r in refs:
        cands = by_did.get((r.rx, r.svc, r.did), [])
        same = [s for s in cands if s.bits == r.bits]
        row = {"ref": r.desc(), "rx": f"{r.rx:X}", "req": f"{r.svc:02X}{r.did:0{4 if r.svc == 0x22 else 2}X}",
               "ref_unit": r.unit, "source": r.ref}
        if same:
            ok = [s for s in same if close(s.scale, r.scale) and close(s.offset, r.offset, 1e-4)
                  and s.signed == r.signed]
            o = (ok or same)[0]
            cls = "match" if ok else "scaling"
            if not ok and o.signed == r.signed and unit_conversion(r, o):
                cls = "unit"
            row.update(cls=cls, ours=o.desc(), unit=o.unit)
            if not ok:
                diff = []
                if not close(o.scale, r.scale):
                    diff.append(f"scale {r.scale:g} vs ours {o.scale:g}")
                if not close(o.offset, r.offset, 1e-4):
                    diff.append(f"offset {r.offset:g} vs ours {o.offset:g}")
                if o.signed != r.signed:
                    diff.append("signedness")
                row["diff"] = ", ".join(diff)
        elif ov := [s for s in cands if s.bits & r.bits]:
            row.update(cls="layout", ours="; ".join(s.desc() for s in ov[:3]))
        elif cands:
            row.update(cls="not_covered", ours="")
        else:
            row.update(cls="no_request", ours="")
        rows.append(row)
    return rows


def extra_coverage(refs: list[Sig], mine: list[Sig]) -> dict:
    """Our signals in requests the reference does not use at all / bits it does not cover."""
    ref_dids = {(r.rx, r.svc, r.did) for r in refs}
    ref_bits = defaultdict(set)
    for r in refs:
        ref_bits[(r.rx, r.svc, r.did)] |= r.bits
    new_req = [s for s in mine if (s.rx, s.svc, s.did) not in ref_dids]
    new_bits = [s for s in mine if (s.rx, s.svc, s.did) in ref_dids and not (s.bits & ref_bits[(s.rx, s.svc, s.did)])]
    return {"signals_ours": len(mine), "in_requests_not_in_ref": len(new_req),
            "requests_not_in_ref": len({(s.rx, s.svc, s.did) for s in new_req}),
            "extra_bits_in_shared_requests": len(new_bits)}


# ---------------------------------------------------------------- transmit lists

def parse_transmit(path: Path) -> tuple[list[dict], set[int]]:
    cfg = json.loads(path.read_text(encoding="utf-8"))
    reqs, fc_ids = [], set()
    for ch in ("can_1", "can_2"):
        for t in cfg.get(ch, {}).get("transmit", []):
            data, tid = t["data"].lower(), int(t["id"], 16)
            pci = int(data[:2], 16)
            if data.startswith("30"):
                fc_ids.add(tid)
            elif pci >> 4 == 0 and pci >= 2:
                svc = int(data[2:4], 16)
                if svc == 0x22 and pci >= 3:
                    reqs.append({"name": t["name"], "tx": tid, "svc": svc, "did": int(data[4:8], 16)})
                elif svc == 0x21:
                    reqs.append({"name": t["name"], "tx": tid, "svc": svc, "did": int(data[4:6], 16)})
                else:
                    reqs.append({"name": t["name"], "tx": tid, "svc": svc, "did": None, "raw": data})
    return reqs, fc_ids


def compare_transmit(tx_reqs, fc_ids, our_reqs: list[dict]) -> list[dict]:
    idx = {(int(r["tx_id"], 16), int(r["service"], 16), int(r["did"], 16)): r for r in our_reqs}
    rows = []
    for t in tx_reqs:
        if t["did"] is None:
            rows.append({"name": t["name"], "tx": f"{t['tx']:X}", "req": t.get("raw", ""), "cls": "other_service"})
            continue
        o = idx.get((t["tx"], t["svc"], t["did"]))
        row = {"name": t["name"], "tx": f"{t['tx']:X}",
               "req": f"{t['svc']:02X}{t['did']:0{4 if t['svc'] == 0x22 else 2}X}",
               "list_fc": t["tx"] in fc_ids}
        if o is None:
            row["cls"] = "no_request"
        else:
            row.update(rx=o["rx_id"], ours_fc=o["fc_required"], resp_len=o["response_length"],
                       cls="match" if o["fc_required"] == row["list_fc"] or not o["fc_required"]
                       else "fc_missing")
        rows.append(row)
    return rows


# ---------------------------------------------------------------- report

CATEGORIES = {"temp": r"temp|_t_|_t$", "volt": r"volt|vdc|_v$", "current": r"curr|_a_|_a$",
              "soc": r"soc", "energy": r"kwh|_e$|energy", "speed": r"speed|vss"}


def label_clash(a: str, b: str) -> bool:
    """Names that cannot describe the same value: min vs max, or disjoint quantity categories."""
    a, b = a.lower(), b.lower()
    if ("max" in a and "min" in b and "max" not in b) or ("min" in a and "max" in b and "min" not in b):
        return True
    ca = {k for k, rx in CATEGORIES.items() if re.search(rx, a)}
    cb = {k for k, rx in CATEGORIES.items() if re.search(rx, b)}
    return bool(ca and cb and not ca & cb)


def merge_conflicts(log: list[dict]) -> list[dict]:
    """Signals dropped in the merge because a higher-priority source uses the same bits differently:
    same bits + scaling but another unit (likely a wrong label), or overlapping bits with another layout."""
    out = []
    for e in log:
        if e.get("level") != "drop" or e.get("year_conflict"):
            continue
        src_a, src_b = e.get("ref", "").split(":")[0], e.get("kept_ref", "").split(":")[0]
        if src_a == src_b:
            continue
        units = [u.strip().lower() for u in e.get("units", ["", ""])]
        m = re.match(r"(\S+): same bits as (\S+)", e.get("msg", ""))
        if m and ((all(units) and units[0] != units[1]) or label_clash(m[1], m[2])):
            out.append({"vehicle": e["vehicle"], "kind": "label", "dropped": f"{m[1]} [{units[0]}]",
                        "kept": f"{m[2]} [{units[1]}]", "ref": e["ref"]})
        elif not m:
            m = re.match(r"(\S+): overlaps (.+?) in DID", e.get("msg", ""))
            if m:
                out.append({"vehicle": e["vehicle"], "kind": "layout", "dropped": m[1], "kept": m[2],
                            "ref": e["ref"]})
    return out


def md_table(rows, cols):
    head = "| " + " | ".join(c for c, _ in cols) + " |\n|" + "---|" * len(cols) + "\n"
    return head + "".join("| " + " | ".join(str(r.get(k, "")).replace("|", "/") for _, k in cols) + " |\n"
                          for r in rows)


def run(evpack: Path, vendor: Path) -> dict:
    result = {"dbc": [], "transmit": [], "gpl": [], "merge_conflicts": []}
    # EV pack DBCs
    for fname, keys in EVPACK_DBCS.items():
        p = evpack / "dbc_files" / fname
        if not p.exists():
            continue
        refs = parse_uds_dbc(p)
        for k in keys:
            mine, _ = ours(k)
            result["dbc"].append({"reference": f"EV data pack {fname}", "vehicle": k,
                                  "rows": compare(refs, mine), "extra": extra_coverage(refs, mine)})
    # transmit lists
    for folder, keys in EVPACK_TX.items():
        for p in sorted((evpack / "transmit_lists" / folder).glob("*.json")):
            tx, fc = parse_transmit(p)
            for k in keys:
                _, reqs = ours(k)
                result["transmit"].append({"reference": f"EV data pack {folder}/{p.name}", "vehicle": k,
                                           "rows": compare_transmit(tx, fc, reqs.get("requests", []))})
    # JejuSoul
    jdir = vendor / JEJU / JEJU_FILES[0]
    if jdir.exists():
        refs, skipped = [], []
        for p in sorted(jdir.glob("*.csv")):
            if p.name.startswith("ABRP"):
                continue
            r, s = load_torque_csv(p, "JejuSoul (GPL)")
            refs += r
            skipped += s
        for k in JEJU_FILES[1]:
            mine, _ = ours(k)
            result["gpl"].append({"reference": "JejuSoul Kona/Niro EV Torque CSVs (GPL-3.0)", "vehicle": k,
                                  "rows": compare(refs, mine), "extra": extra_coverage(refs, mine),
                                  "skipped": len(skipped)})
    # CanZE
    refs, skipped = [], []
    for d in CANZE_DIRS[0]:
        for p in sorted((vendor / CANZE / "app/src/main/assets" / d).glob("*_Fields.csv")):
            r, s = load_canze(p, "CanZE (GPL-3.0)")
            refs += r
            skipped += s
    if refs:
        for k in CANZE_DIRS[1]:
            mine, _ = ours(k)
            # CanZE covers far more DIDs than any open source: compare only on requests we have
            have = {(s.rx, s.svc, s.did) for s in mine}
            sub = [r for r in refs if (r.rx, r.svc, r.did) in have]
            result["gpl"].append({"reference": "CanZE ZOE + ZOE_Ph2 fields (GPL-3.0), on our requests only",
                                  "vehicle": k, "rows": compare(sub, mine), "extra": extra_coverage(sub, mine),
                                  "skipped": len(skipped), "ref_total": len(refs),
                                  "ref_requests": len({(r.rx, r.svc, r.did) for r in refs})})
    result["broadcast"] = []
    diff_py = LINT.parent / "dbc_diff.py"
    for ref, mine in BROADCAST_PAIRS:
        a, b = evpack / "dbc_files" / ref, DIST / mine
        if not (a.exists() and b.exists() and diff_py.exists()):
            continue
        html = REPORTS / f"crosscheck-{Path(mine).stem}.html"
        p = subprocess.run([str(LINT_PY), str(diff_py), str(a), str(b), "--ignore",
                            "comments,receivers,senders,minmax,cycle_time", "--limit", "30", "--html", str(html)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        lines = [ln for ln in p.stdout.splitlines() if not ln.startswith(("Page:", "OPEN", "A:", "B:"))]
        result["broadcast"].append({"reference": f"EV data pack {ref}", "ours": mine, "summary": lines,
                                    "html": html.name})
    log_path = REPORTS / "build-log.json"
    if log_path.exists():
        result["merge_conflicts"] = merge_conflicts(json.loads(log_path.read_text(encoding="utf-8"))["log"])
    return result


def write(result: dict) -> Path:
    write_json(REPORTS / "crosscheck.json", result)
    sig_cols = [("Class", "cls"), ("Req", "req"), ("RX", "rx"), ("Reference", "ref"), ("Unit", "ref_unit"),
                ("Ours", "ours"), ("Diff", "diff")]
    out = ["# Crosscheck report\n",
           "Reference data vs. our generated UDS DBCs. Classes: match, unit (same value, other unit), scaling (same bits, other scale/offset), "
           "layout (overlapping bits), not_covered (DID known, bits not), no_request (DID/response ID not in ours).\n",
           "Generated by `python -m vcdb.crosscheck`. GPL sources are compared only; nothing is copied.\n"]

    def section(title, entries, rows_cols, show_all=False):
        out.append(f"\n## {title}\n")
        summary = []
        for e in entries:
            c = Counter(r["cls"] for r in e["rows"])
            summary.append({"vehicle": e["vehicle"], "reference": e["reference"], "n": len(e["rows"]),
                            **{k: c.get(k, 0) for k in ("match", "unit", "scaling", "layout", "not_covered", "no_request",
                                                        "fc_missing", "other_service")},
                            **{f"x_{k}": v for k, v in e.get("extra", {}).items()}})
        cols = [("Vehicle", "vehicle"), ("Reference", "reference"), ("Ref signals", "n"), ("match", "match"),
                ("unit", "unit"), ("scaling", "scaling"), ("layout", "layout"), ("not covered", "not_covered"),
                ("no request", "no_request")]
        if entries and "extra" in entries[0]:
            cols += [("Our signals", "x_signals_ours"), ("Ours in other requests", "x_in_requests_not_in_ref")]
        else:
            cols += [("FC missing", "fc_missing"), ("other svc", "other_service")]
        out.append(md_table(summary, cols))
        for e in entries:
            rows = e["rows"] if show_all else [r for r in e["rows"] if r["cls"] != "match"]
            if not rows:
                continue
            order = {"scaling": 0, "fc_missing": 0, "layout": 1, "not_covered": 2, "no_request": 3}
            rows = sorted(rows, key=lambda r: (order.get(r["cls"], 9), r.get("req", ""), r.get("ref", "")))
            out.append(f"\n### {e['vehicle']} vs {e['reference']}\n")
            if e.get("skipped"):
                out.append(f"Reference entries not comparable (non-linear equations, other services): "
                           f"{e['skipped']}.\n\n")
            out.append(md_table(rows, rows_cols))

    section("EV data pack DBCs", result["dbc"], sig_cols)
    section("EV data pack transmit lists", result["transmit"],
            [("Class", "cls"), ("Name", "name"), ("TX", "tx"), ("Req", "req"), ("List has FC", "list_fc"),
             ("Ours FC required", "ours_fc"), ("Our response length", "resp_len")])
    section("GPL / no-license sources", result["gpl"], sig_cols)
    out.append("\n## Broadcast DBCs (dbc_diff.py, ignoring comments, nodes, min/max, cycle time)\n")
    for b in result.get("broadcast", []):
        out.append(f"\n{b['reference']} vs `dist/{b['ours']}` (side by side: `reports/{b['html']}`):\n\n```\n"
                   + "\n".join(b["summary"]) + "\n```\n")
    out.append("\n## Source merge conflicts\n\n"
               "Signals from a lower-priority source dropped in the merge: `label` = same bits and scaling as the "
               "kept signal but another unit or an incompatible name (one label is likely wrong); `layout` = overlapping bits with a "
               "different layout.\n\n")
    out.append(md_table(result["merge_conflicts"], [("Vehicle", "vehicle"), ("Kind", "kind"), ("Kept", "kept"),
                                                    ("Dropped", "dropped"), ("Source", "ref")]))
    path = REPORTS / "crosscheck.md"
    path.write_text("".join(out), encoding="utf-8", newline="\n")
    return path


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--evpack", type=Path, default=EVPACK_DEFAULT, help="EV data pack folder (electric_cars)")
    a = ap.parse_args()
    from .common import VENDOR
    res = run(a.evpack, VENDOR)
    p = write(res)
    for grp in ("dbc", "transmit", "gpl"):
        for e in res[grp]:
            print(f"{grp:8} {e['vehicle']:24} {dict(Counter(r['cls'] for r in e['rows']))}  {e['reference']}")
    print(f"merge conflicts: {len(res['merge_conflicts'])}\n-> {p}")


if __name__ == "__main__":
    main()
