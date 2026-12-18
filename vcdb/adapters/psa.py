"""PSA-RE adapter (https://github.com/prototux/PSA-RE, Apache-2.0).

DBMUXEv YAML (format docs: dbmuxev/doc, schemas/dbmuxev.schema.json):
  - cars/<project>.yml: commercial names per project code, `versions` with architecture variant, years, buses and
    ECU models per node
  - buses/<ARCH>.<variant>/<NET>.<BUS>/<ID>[_<NAME>].yml: one frame per file. A variant with a `parent`
    (architectures.yml) inherits its parent's files; a file with the same name in the child replaces the parent's.
  - diag/<ARCH>.<variant>/<NODE>/<MODEL>/: ecu.yml (CAN request / response IDs), dids/*.yml (UDS 0x22),
    lids/*.yml (KWP 0x21). Models are filed under the first architecture they were seen on, so a car's models are
    looked up along its variant chain first, then in the other architectures.
Bits '<byte>.<bit>-<byte>.<bit>': bytes from 1, bit 7 = MSB, range in transmission order (big endian). Motorola
start bit (MSB) = (byte - 1) * 8 + bit (dbmuxev/bits.py). little_endian ranges map to Intel only when byte aligned.
In diagnostics, byte 1 = first data byte after the DID / LID echo (= our payload byte 0).

Diagnostics are published per ECU module ("CMM / CMM_MD1CS003"), not merged per car: a car lists every module it may
be fitted with (e.g. 16 engine ECUs), and alternatives define the same DID differently. `load` returns the modules once
and each car refers to them by key. ecu.yml lists part numbers per module, so a user can identify the fitted one.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from pathlib import Path

import yaml

from ..common import slug, vendor_dir
from ..emit_dbc import NS, num, phys_range
from ..ir import Signal, UdsRequest
from ..names import comment_text, dbc_name, shorten, unit_text
from .obdb import fit_choices

SOURCE = "psa_re"
REPO = "prototux/PSA-RE"
CREDIT = "PSA-RE (github.com/prototux/PSA-RE, Apache-2.0), adapted by vehicle-can-dbc-files"
LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)  # libyaml SafeLoader: same safe subset, ~10x faster

BITS_RE = re.compile(r"^\s*([1-9][0-9]*)\.([0-7])(?:\s*-\s*(?:([1-9][0-9]*)\.([0-7])|(n)))?\s*$")
NUMERIC = {"uint", "sint", "bool", "enum"}
NO_DATA_ARCHS = {"none", "NEA2020.full"}
MAKES = {"ds": "DS", "citroen": "Citroen", "peugeot": "Peugeot", "opel": "Opel", "vauxhall": "Vauxhall"}
ELECTRIFIED = re.compile(r"(?i)(^e-|-e$|\belectric\b|e-tense|hybrid)")
# Battery-electric cars / powertrain nodes. PSA-RE lists one ECU set per platform, so an e-208 also lists the engine and
# gearbox ECUs of the 208. 'E-Tense' is also used for plug-in hybrids: only the DS 3 is battery-electric.
# Platform versions that mix powertrains under one name (e.g. Expert, 3008 plug-in hybrid) keep all modules.
BEV = re.compile(r"(?i)^(e-.*|.*-e|.*\belectric|3 E-Tense|iOn|C-Zero)$")
COMBUSTION_NODES = {"CMM", "BVA", "ADDGO", "SCR", "STT"}  # engine, gearbox, diesel additive, urea, stop-start
EV_NODES = {"VCU", "OBC", "TBMU", "CMEL", "RMCU", "CMU", "DCDC", "PIU", "HCU1", "HCU2", "CCE", "EPLU", "ECOMP",
            "AVAS", "REMOTE_EV"}
ROMAN = {"I", "II", "III", "IV"}
DROP_WORDS = {"sw", "break", "berline", "coupe", "sedan", "sd", "hatchback", "tourer", "sports", "cc", "cabrio",
              "multispace", "tepee", "minibus", "cargo", "crossback", "china", "ph1", "ph2", "ph3"}
# Unit spellings: symbols -> ASCII; capitalised units from the upstream translations ('Mm' = mm, 'M' = m)
UNIT_FIX = {"°C": "degC", "°F": "degF", "N·m": "Nm", "Mm": "mm", "M": "m", "Cm": "cm", "Mg": "mg", "Mg/s": "mg/s",
            "M/s": "m/s", "DB": "dB", "DB/V": "dB/V", "DBµV": "dBuV", "G/l": "g/L", "Cm²": "cm^2",
            "Litres/100 km": "L/100km", "L/100 Kms": "L/100km"}
UNIT_CHARS = {"°": "deg", "Ω": "Ohm", "µ": "u", "²": "^2", "³": "^3", "·": ""}


KEYWORDS = {"VERSION", "BO_", "SG_", "BU_", "BS_", "CM_", "BA_", "EV_", "VAL_", "FILTER", "CAT_"} | set(NS)


class Skip(Exception):
    pass


def _yaml(path: Path):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=LOADER)


def en(ml) -> str:
    """English text of a multilang field."""
    if isinstance(ml, dict):
        return str(ml.get("en") or "")
    return "" if ml is None else str(ml)


def safe_name(text: str) -> str:
    """dbc_name, not a DBC keyword (a frame named VERSION breaks the parsers)."""
    n = dbc_name(text)
    return n + "_" if n in KEYWORDS else n


def fix_unit(u) -> str:
    u = str(u or "").strip()
    u = UNIT_FIX.get(u, u)
    for a, b in UNIT_CHARS.items():
        u = u.replace(a, b)
    return unit_text(u)


def short_label(text: str) -> str:
    """Value label <= 16 chars, cut at a word boundary where possible."""
    t = comment_text(text).replace(";", ",")
    if len(t) > 16:
        cut = t[:17].rsplit(" ", 1)[0]
        cut = re.sub(r"(?i)( (and|or|of|the|with|to|in|for|by|on|a|at))+$", "", cut)
        t = cut if 8 <= len(cut) <= 16 else t[:16]
    return t.strip(" ,.:-")


def value_labels(items: dict[int, str]) -> dict[int, str]:
    """Raw value -> short unique label; reserved states dropped, 'not available' -> N/A (value-table style)."""
    out, seen = {}, set()
    for k in sorted(items):
        lab = short_label(items[k])
        n = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9/ ]+", " ", lab.lower().replace("'", ""))).strip()
        if not lab or re.match(r"(sae )?(reserved|not defined|undefined|not used)\b", n):
            continue
        if re.fullmatch(r"not available|data not available|n/a|na", n):
            lab = "N/A"
        if lab.lower() in seen:
            lab = f"{lab[:12].rstrip()} {k}"[:16]
        if lab.lower() in seen:
            continue
        seen.add(lab.lower())
        out[k] = lab
    return out


def layout(bits, byte_order: str | None) -> tuple[int, int, str]:
    """PSA bits -> (DBC start bit, length, byte order), relative to the payload."""
    m = BITS_RE.match(str(bits))
    if not m:
        raise Skip(f"bits '{bits}' not understood")
    if m[5]:
        raise Skip(f"variable length bits '{bits}'")
    a = (int(m[1]) - 1) * 8 + (7 - int(m[2]))  # transmission-order index
    b = (int(m[3]) - 1) * 8 + (7 - int(m[4])) if m[3] else a
    width = b - a + 1
    if width <= 0:
        raise Skip(f"bits '{bits}' end before they start")
    if width > 64:
        raise Skip(f"{width} bit value")
    if byte_order == "little_endian" and a // 8 != b // 8:
        if a % 8 or (b + 1) % 8:
            raise Skip(f"little endian bits '{bits}' not byte aligned")
        return a, width, "little_endian"  # Intel start = LSB = bit 0 of the first byte
    return (int(m[1]) - 1) * 8 + int(m[2]), width, "big_endian"


def make_signal(pname: str, p: dict, fallback: str = "") -> Signal:
    typ = p.get("type") or "uint"
    if typ not in NUMERIC:
        raise Skip(f"type {typ}")
    start, length, order = layout(p.get("bits"), p.get("byte_order"))
    signed = typ == "sint"
    scale = p.get("factor", 1) or 1
    offset = p.get("offset", 0) or 0
    choices = {}
    for k, v in (p.get("values") or {}).items():
        if isinstance(v, dict) and v.get("unused"):
            continue
        try:
            key = int(k, 0) if isinstance(k, str) else int(k)
        except ValueError:
            continue
        choices[key] = en(v)
    if choices:
        choices, _ = fit_choices(value_labels(choices), length, signed)
    comment = en(p.get("comment")) or fallback
    sig = Signal(name=safe_name(pname), start=start, length=length, byte_order=order, signed=signed,
                 scale=float(scale), offset=float(offset), unit=fix_unit(p.get("units")), choices=choices,
                 source_id=pname)
    inv = p.get("invalid")
    inv = [inv] if isinstance(inv, int) else [i for i in (inv or []) if isinstance(i, int)]
    if inv:
        comment += (". " if comment else "") + "Invalid: " + ", ".join(f"0x{i:X}" for i in inv)
        top = (1 << (length - 1)) - 1 if signed else (1 << length) - 1
        if top in inv and not choices and sig.scale > 0:
            sig.null_max = top * sig.scale + sig.offset  # CSS decoders write NULL
    sig.comment = comment_text(comment)
    return sig


def variant_chain(archs: dict, av: str) -> list[str]:
    chain = []
    while av and av not in chain and "." in av:
        chain.append(av)
        a, v = av.split(".", 1)
        parent = ((archs.get(a) or {}).get(v) or {}).get("parent")
        av = f"{a}.{parent}" if parent else None
    return chain


def can_buses(archs: dict, chain: list[str]) -> dict[str, dict]:
    """{'HS.IS': bus definition} of the CAN buses of a variant chain."""
    out = {}
    for av in reversed(chain):
        a, v = av.split(".", 1)
        for net, bl in (((archs.get(a) or {}).get(v) or {}).get("networks") or {}).items():
            for b, bd in (bl or {}).items():
                if str((bd or {}).get("protocol", "")).startswith("CAN"):
                    out[f"{net}.{b}"] = bd or {}
    return out


def dbc_file_name(av: str, bus: str) -> str:
    return "psa_" + re.sub(r"[^a-z0-9]+", "_", f"{av}_{bus}".lower()).strip("_")


# ---------------------------------------------------------------- broadcast DBCs

def build_bus_dbc(root: Path, archs: dict, av: str, bus: str, bdef: dict, log: list[dict]) -> dict:
    """One DBC for bus `bus` of variant `av`, with the frames inherited from its parents."""
    chain = variant_chain(archs, av)
    ref = f"buses/{av}/{bus}"
    files: dict[str, tuple[int, str, dict]] = {}  # file name -> (chain depth, variant, frame)
    for depth, v in reversed(list(enumerate(chain))):
        d = root / "buses" / v / bus
        for f in sorted(d.glob("*.yml")) if d.is_dir() else []:
            files[f.name] = (depth, v, _yaml(f))
    by_id: dict[tuple, list] = defaultdict(list)
    for fn, (depth, v, fr) in sorted(files.items()):
        if not isinstance(fr, dict) or fr.get("type") not in ("can", "can-tp"):
            continue
        ext = bool(fr.get("extended")) or fr["id"] > 0x7FF
        nsig = sum(1 for s in (fr.get("signals") or {}).values() if (s.get("type") or "uint") in NUMERIC)
        by_id[(fr["id"], ext)].append((depth, -nsig, fn, v, fr))
    lines_bo, cms, attrs, vals, muls = [], [], [], [], []
    nodes: dict[str, str] = {}
    used_nodes: set[str] = set()
    used_msg: set[str] = set()
    skips: Counter = Counter()

    def node(n: str) -> str:
        if n not in nodes:
            nodes[n] = shorten(safe_name(n), used_nodes)
        return nodes[n]

    n_msg = n_sig = 0
    for (fid, ext), cands in sorted(by_id.items()):
        cands.sort()
        _, _, fn, v, fr = cands[0]
        for _, _, fn2, v2, _ in cands[1:]:
            log.append({"source": SOURCE, "ref": f"buses/{v2}/{bus}/{fn2}", "level": "skip",
                        "msg": f"frame ID {fid:X} also defined by {v}/{fn} (kept, a DBC holds one frame per ID)"})
        fref = f"buses/{v}/{bus}/{fn}"
        tp = fr["type"] == "can-tp"
        length = fr.get("length")
        if not tp and length is not None and length > 8:
            log.append({"source": SOURCE, "ref": fref, "level": "skip", "msg": f"{length} byte CAN frame"})
            continue
        sel = next((n for n, s in (fr.get("signals") or {}).items() if s.get("mux_selector")), None)
        placed: list[tuple[Signal, frozenset | None, str]] = []  # (signal, mux values or None, mux tag)
        for pname, p in (fr.get("signals") or {}).items():
            if p.get("unused"):
                continue
            try:
                s = make_signal(pname, p)
            except Skip as e:
                skips[str(e).split(" '")[0]] += 1
                continue
            mv, tag = None, ""
            if pname == sel:
                tag = " M"
            elif p.get("mux"):
                if p["mux"].get("selector") != sel or not p["mux"].get("values"):
                    log.append({"source": SOURCE, "ref": f"{fref}:{pname}", "level": "skip",
                                "msg": "multiplexed by a second selector"})
                    continue
                mv = frozenset(int(x) for x in p["mux"]["values"])
                tag = f" m{min(mv)}"
            end = s.end_byte() + 1
            if not tp and length is not None and end > length:
                log.append({"source": SOURCE, "ref": f"{fref}:{pname}", "level": "skip",
                            "msg": f"bits {p.get('bits')} outside the {length} byte frame"})
                continue
            bits = s.payload_bits()
            hit = next((o for o, omv, _ in placed if (mv is None or omv is None or mv & omv)
                        and o.payload_bits() & bits), None)
            if hit:
                log.append({"source": SOURCE, "ref": f"{fref}:{pname}", "level": "skip",
                            "msg": f"overlaps {hit.source_id}"})
                continue
            placed.append((s, mv, tag))
        if not any(t == " M" for _, _, t in placed) and any(mv for _, mv, _ in placed):
            log.append({"source": SOURCE, "ref": fref, "level": "skip",
                        "msg": f"selector {sel} not decodable: multiplexed signals dropped"})
            placed = [x for x in placed if not x[1]]
        if tp and not placed:
            log.append({"source": SOURCE, "ref": fref, "level": "skip", "msg": "ISO-TP frame without numeric signals"})
            continue
        dlc = length if (length is not None and not tp) else 8
        if placed:
            dlc = max(dlc, max(s.end_byte() + 1 for s, _, _ in placed))
        dbc_id = fid | 0x80000000 if ext else fid
        name = shorten(safe_name(fr.get("name") or f"FRAME_{fid:X}"), used_msg)
        senders = [node(n) for n in (fr.get("senders") or [])]
        frcv = [node(n) for n in (fr.get("receivers") or [])]
        lines_bo.append(f"BO_ {dbc_id} {name}: {dlc} {senders[0] if senders else 'Vector__XXX'}")
        used_sig: set[str] = set()
        ext_mux = any(mv and len(mv) > 1 for _, mv, _ in placed)
        for s, mv, tag in placed:
            s.name = shorten(s.name, used_sig)
            rcv = [node(n) for n in ((fr["signals"][s.source_id].get("receivers")) or [])] or frcv
            lo, hi = phys_range(s)
            lines_bo.append(f" SG_ {s.name}{tag} : {s.start}|{s.length}@{'1' if s.byte_order == 'little_endian' else '0'}"
                            f"{'-' if s.signed else '+'} ({num(s.scale)},{num(s.offset)}) [{num(lo)}|{num(hi)}] "
                            f'"{s.unit}" {",".join(dict.fromkeys(rcv)) or "Vector__XXX"}')
            if s.comment:
                cms.append(f'CM_ SG_ {dbc_id} {s.name} "{s.comment}";')
            if s.choices:
                vals.append(f"VAL_ {dbc_id} {s.name} " + " ".join(f'{k} "{t}"' for k, t in sorted(s.choices.items()))
                            + " ;")
            if ext_mux and mv:
                selname = next(o.name for o, _, t in placed if t == " M")
                rng, vs = [], sorted(mv)
                for x in vs:
                    if rng and rng[-1][1] == x - 1:
                        rng[-1][1] = x
                    else:
                        rng.append([x, x])
                muls.append(f"SG_MUL_VAL_ {dbc_id} {s.name} {selname} " + ", ".join(f"{a}-{b}" for a, b in rng) + ";")
        lines_bo.append("")
        mc = comment_text(en(fr.get("comment")))
        if len(senders) > 1:
            mc += (". " if mc else "") + "Sent by " + ", ".join(senders)
        if tp:
            mc += (". " if mc else "") + "ISO-TP transfer, signals describe the reassembled payload"
        if mc:
            cms.append(f'CM_ BO_ {dbc_id} "{mc}.";' if not mc.endswith(".") else f'CM_ BO_ {dbc_id} "{mc}";')
        attrs.append(f'BA_ "VFrameFormat" BO_ {dbc_id} {1 if ext else 0};')
        per = [int(str(x)[:-2]) for x in (fr.get("periodicity") or []) if re.fullmatch(r"\d+ms", str(x))]
        if per:
            attrs.append(f'BA_ "GenMsgCycleTime" BO_ {dbc_id} {per[0]};')
        if tp:
            attrs.append(f'BA_ "TransportProtocolType" BO_ {dbc_id} "ISOTP";')
        n_msg += 1
        n_sig += len(placed)
    if skips:
        log.append({"source": SOURCE, "ref": ref, "level": "info",
                    "msg": "signals skipped: " + ", ".join(f"{k} x{n}" for k, n in sorted(skips.items()))})
    inherited = [c for c in chain if c != av]
    title = (f"PSA {av} {bus} ({en(bdef.get('display_name')) or bus}, CAN {num(bdef.get('bitrate') or 0)} kbit/s): "
             f"broadcast frames" + (f", incl. frames inherited from {', '.join(inherited)}" if inherited else "")
             + f". Source: {CREDIT}.")
    lines = (['VERSION ""', "", "", "NS_ :"] + [f"    {n}" for n in NS]
             + ["", "BS_:", "", "BU_: " + " ".join(sorted(set(nodes.values()))), "", ""] + lines_bo + [""]
             + [f'CM_ "{comment_text(title)}";'] + cms + [
                 'BA_DEF_ SG_  "SignalIgnore" INT 0 1;',
                 'BA_DEF_ BO_  "VFrameFormat" ENUM  "StandardCAN","ExtendedCAN","StandardCAN_FD","ExtendedCAN_FD","J1939PG";',
                 'BA_DEF_ BO_  "MessageIgnore" INT 0 1;',
                 'BA_DEF_ BO_  "GenMsgCycleTime" INT 0 65535;',
                 'BA_DEF_ BO_  "TransportProtocolType" STRING ;',
                 'BA_DEF_  "BusType" STRING ;',
                 'BA_DEF_  "ProtocolType" STRING ;',
                 'BA_DEF_  "DatabaseCompiler" STRING ;',
                 'BA_DEF_DEF_  "SignalIgnore" 0;',
                 'BA_DEF_DEF_  "VFrameFormat" "";',
                 'BA_DEF_DEF_  "MessageIgnore" 0;',
                 'BA_DEF_DEF_  "GenMsgCycleTime" 0;',
                 'BA_DEF_DEF_  "TransportProtocolType" "";',
                 'BA_DEF_DEF_  "BusType" "";',
                 'BA_DEF_DEF_  "ProtocolType" "";',
                 'BA_DEF_DEF_  "DatabaseCompiler" "CSS Electronics (www.csselectronics.com)";',
                 'BA_ "BusType" "CAN";',
                 'BA_ "ProtocolType" "";',
             ] + attrs + vals + muls)
    text = "\r\n".join(lines).rstrip("\r\n") + "\r\n"
    return {"text": text, "upstream": ref, "messages": n_msg, "signals": n_sig, "architecture": av, "bus": bus,
            "bitrate_kbit": bdef.get("bitrate")}


def load_broadcast(root: Path, archs: dict, log: list[dict]) -> tuple[dict, dict]:
    """DBCs for every (variant, CAN bus) that has its own frame folder. Returns (dbcs, {(variant, bus): name})."""
    dbcs, own = {}, {}
    seen: set[tuple] = set()
    for vdir in sorted((root / "buses").iterdir()):
        av = vdir.name
        buses = can_buses(archs, variant_chain(archs, av))
        for bdir in sorted(p for p in vdir.iterdir() if p.is_dir()):
            if bdir.name not in buses:
                continue  # VAN / LIN
            name = dbc_file_name(av, bdir.name)
            blog: list[dict] = []
            d = build_bus_dbc(root, archs, av, bdir.name, buses[bdir.name], blog)
            for e in blog:  # inherited frames repeat their findings in every child DBC: log once
                if (e["ref"], e["msg"]) not in seen:
                    seen.add((e["ref"], e["msg"]))
                    log.append(e)
            if d["messages"]:
                dbcs[name] = d
                own[(av, bdir.name)] = name
    return dbcs, own


# ---------------------------------------------------------------- diagnostics

def load_ecu_model(folder: Path, root: Path, log: list[dict]) -> list[UdsRequest]:
    """Readable live DIDs / LIDs of one diag/<ARCH>.<variant>/<NODE>/<MODEL>/ folder."""
    ecu = _yaml(folder / "ecu.yml") or {}
    node = str(ecu.get("node") or folder.parent.name)
    rel = folder.relative_to(root).as_posix()
    addr = [a for a in (ecu.get("addressing") or []) if a.get("transport") == "can-tp"]
    out: list[UdsRequest] = []
    skips: Counter = Counter()
    for sub, svc, key, protos in (("dids", 0x22, "did", ("UDS",)), ("lids", 0x21, "lid", ("KWP-PSA2000", "KWP2000"))):
        d = folder / sub
        if not d.is_dir():
            continue
        a = next((x for x in addr if x.get("protocol") in protos), None)
        if a is None and addr:
            a = addr[0]
            log.append({"source": SOURCE, "ref": rel, "level": "info",
                        "msg": f"no {'/'.join(protos)} addressing, {sub} use the {a.get('protocol')} IDs"})
        if a is None or "request_id" not in a or "response_id" not in a:
            log.append({"source": SOURCE, "ref": rel, "level": "skip", "msg": f"{sub}: no CAN addressing"})
            continue
        tx, rx = int(a["request_id"]), int(a["response_id"])
        ext = tx > 0x7FF or rx > 0x7FF
        for f in sorted(d.glob("*.yml")):
            x = _yaml(f) or {}
            fref = f"{rel}/{sub}/{f.name}"
            if x.get("service") not in (None, svc):
                skips[f"service {x['service']:#x}"] += 1
                continue
            if x.get("kind") != "live":
                skips[f"kind {x.get('kind')}"] += 1
                continue
            if x.get("access") not in ("read", "read-write"):
                skips[f"access {x.get('access')}"] += 1
                continue
            if x.get("mapped"):
                skips["mapped (no fixed position)"] += 1
                continue
            if x.get("alternatives"):
                skips["alternative layouts ignored"] += 1
            req = UdsRequest(ecu=f"{dbc_name(node)}_{rx:08X}" if ext else f"{dbc_name(node)}_{rx:03X}",
                             tx_id=tx, rx_id=rx, extended=ext, service=svc, did=int(x[key]),
                             session=f"{x['session']:02X}" if isinstance(x.get("session"), int) else None,
                             source=SOURCE, source_ref=fref)
            title = en(x.get("display_name")) or en(x.get("comment"))
            nlen = x.get("length")
            for pname, p in (x.get("params") or {}).items():
                if p.get("unused"):
                    continue
                if p.get("mux"):
                    skips["multiplexed param"] += 1
                    continue
                try:
                    s = make_signal(pname, p, title)
                except Skip as e:
                    skips[str(e).split(" '")[0]] += 1
                    continue
                if isinstance(nlen, int) and nlen and s.end_byte() >= nlen:
                    log.append({"source": SOURCE, "ref": f"{fref}:{pname}", "level": "skip",
                                "msg": f"bits {p.get('bits')} beyond the {nlen} byte data"})
                    continue
                s.group = node
                req.signals.append(s)
            if req.signals:
                out.append(req)
    if skips:
        log.append({"source": SOURCE, "ref": rel, "level": "info",
                    "msg": "skipped: " + ", ".join(f"{k} x{n}" for k, n in sorted(skips.items()))})
    return out


# ---------------------------------------------------------------- cars

def parse_years(text) -> list | None:
    m = re.fullmatch(r"\s*(\d{4})\s*(?:-\s*(\d{4})?)?\s*", str(text or ""))
    if not m:
        return None
    a = int(m[1])
    if m[2]:
        return [a, int(m[2])]
    return [a, None] if "-" in str(text) else [a, a]


def split_name(full: str) -> tuple[str, str]:
    """'peugeot 308 II SW (China)' -> ('Peugeot', '308'); 'ds DS 7 Crossback' -> ('DS', '7')."""
    make, _, rest = full.strip().partition(" ")
    make_l = make.lower()
    year = r"\b(?:19|20)\d\d\+?"
    if make_l == "peugeot":
        year = r"\b(?!2008\b)(?:19|20)\d\d\+?"  # the Peugeot 2008 / e-2008 is a model, not a year
    rest = re.sub(r'\([^)]*\)|"[^"]*"|\bEuro \d\b|' + year, " ", rest)
    words = []
    for w in rest.split():
        if w in ROMAN or w.lower() in DROP_WORDS:
            continue
        words.append(w)
    if make_l == "ds" and words and words[0].upper() == "DS":
        words = words[1:]
    elif len(words) > 1 and words[0] == "DS" and words[1][:1].isdigit():
        words = ["DS" + words[1]] + words[2:]  # Citroen 'DS 3' = 'DS3'
    if make_l in ("opel", "vauxhall") and len(words) > 1 and re.fullmatch(r"[A-WYZ]", words[-1]):
        words = words[:-1]  # generation letter: Corsa F, Astra L (but Grandland X)
    return MAKES.get(make_l, make.title()), " ".join(words)


def car_entries(root: Path, archs: dict, log: list[dict]) -> list[dict]:
    """One entry per (make, model, architecture) with merged versions."""
    entries: dict[tuple, dict] = {}
    for f in sorted((root / "cars").glob("*.yml")):
        d = _yaml(f) or {}
        cref = f"cars/{f.name}"
        codes = {str(k): ([v] if isinstance(v, str) else list(v or [])) for k, v in (d.get("codes") or {}).items()}
        for vname, v in (d.get("versions") or {}).items():
            arch = str(v.get("architecture") or "none")
            if arch in NO_DATA_ARCHS:
                log.append({"source": SOURCE, "ref": f"{cref}:{vname}", "level": "skip",
                            "msg": f"architecture {arch}: no frames or diagnostics documented"})
                continue
            vcodes = [str(c) for c in (v.get("codes") or codes)]
            names = list(dict.fromkeys(split_name(n) for c in vcodes for n in codes.get(c, [])))
            names = [n for n in names if n[1]]
            elec = arch.split(".")[-1] in ("electric", "hybrid")
            pick = [n for n in names if bool(ELECTRIFIED.search(n[1])) == elec]
            names = pick or names
            years = parse_years(v.get("years") or d.get("years"))
            for make, model in names:
                e = entries.setdefault((make, model, arch), {
                    "make": make, "model": model, "years": None, "codes": [], "architecture": arch, "buses": [],
                    "ecu_models": [], "car_file": cref, "_bus_req": []})
                if years:
                    if e["years"] is None:
                        e["years"] = list(years)
                    else:
                        e["years"][0] = min(e["years"][0], years[0])
                        if years[1] is None or e["years"][1] is None:
                            e["years"][1] = None
                        else:
                            e["years"][1] = max(e["years"][1], years[1])
                e["codes"] = sorted(set(e["codes"]) | set(vcodes))
                e["_bus_req"].append(v.get("buses"))
                for node, models in (v.get("ecu_models") or {}).items():
                    for m in models or []:
                        if (str(node), str(m)) not in e["ecu_models"]:
                            e["ecu_models"].append((str(node), str(m)))
    return [entries[k] for k in sorted(entries)]


# ---------------------------------------------------------------- modules

def powertrain(model: str, arch: str) -> str:
    """'bev' | 'combustion' | 'mixed' (hybrids, and platform versions covering several powertrains)."""
    if BEV.match(model):
        return "bev"
    return "mixed" if arch.split(".")[-1] in ("electric", "hybrid") else "combustion"


def fits(node: str, train: str) -> bool:
    return not (train == "bev" and node in COMBUSTION_NODES or train == "combustion" and node in EV_NODES)


def identification(ecu: dict) -> tuple[dict | None, list[str]]:
    """(how to read the module's part number, known part numbers). part_number_bytes: 1-based first / last data byte
    after the service + DID / local ID echo, BCD coded."""
    parts = sorted({str(p) for v in (ecu.get("variants") or {}).values() for p in ((v or {}).get("parts") or [])})
    i = ecu.get("identification") or {}
    m = BITS_RE.match(str(i.get("part_number") or ""))
    try:
        req = bytes.fromhex(str(i.get("request") or ""))
    except ValueError:
        return None, parts
    if not req or not m or not m[3] or m[2] != "7" or m[4] != "0":
        return None, parts
    protos = ("UDS",) if req[0] == 0x22 else ("KWP-PSA2000", "KWP2000")
    addr = [a for a in (ecu.get("addressing") or []) if a.get("transport") == "can-tp"
            and "request_id" in a and "response_id" in a]
    a = next((x for x in addr if x.get("protocol") in protos), addr[0] if addr else None)
    if a is None:
        return None, parts
    tx, rx = int(a["request_id"]), int(a["response_id"])
    w = 8 if max(tx, rx) > 0x7FF else 3
    return {"tx_id": f"{tx:0{w}X}", "rx_id": f"{rx:0{w}X}", "id_format": "extended" if w == 8 else "standard",
            "service": f"{req[0]:02X}", "did": req[1:].hex().upper(),
            "part_number_bytes": [int(m[1]), int(m[3])]}, parts


def load_module(folder: Path, root: Path, log: list[dict]) -> dict:
    ecu = _yaml(folder / "ecu.yml") or {}
    node, model = folder.parent.name, folder.name
    ident, parts = identification(ecu)
    # "Engine control unit (EDC16C3DV4)" -> "Engine control unit"
    title = re.sub(r"\s*\([^()]*\)\s*$", "", comment_text(en(ecu.get("display_name")))) or node
    key = slug(model) if slug(model).startswith(slug(node)) else slug(f"{node} {model}")
    return {"key": key, "node": node, "model": model, "title": title,
            "ref": folder.relative_to(root).as_posix(), "identification": ident, "part_numbers": parts,
            "requests": load_ecu_model(folder, root, log)}


# ---------------------------------------------------------------- entry point

def load(log: list[dict]) -> dict:
    """{"vehicles": [car entries, each with "modules": [module keys]], "dbcs": {name: broadcast DBC},
    "vehicle_dbcs": {(make, model): [name]}, "modules": {key: module}}. Modules without readable numeric data are
    left out."""
    root = vendor_dir(REPO)
    archs = _yaml(root / "architectures.yml")
    dbcs, own = load_broadcast(root, archs, log)

    model_dirs: dict[tuple[str, str], list[str]] = defaultdict(list)  # (node, model) -> [arch variants]
    for e in sorted((root / "diag").glob("*/*/*/ecu.yml")):
        model_dirs[(e.parent.parent.name, e.parent.name)].append(e.parent.parent.parent.name)
    cache: dict[Path, dict] = {}
    missing: set[tuple] = set()

    vehicles, vehicle_dbcs, modules = [], defaultdict(list), {}
    for e in car_entries(root, archs, log):
        arch = e["architecture"]
        chain = variant_chain(archs, arch)
        # buses with frames: nearest variant in the chain with its own folder
        avail = {}
        for bus in can_buses(archs, chain):
            av = next((c for c in chain if (c, bus) in own), None)
            if av:
                avail[bus] = own[(av, bus)]
        wanted = set()
        for bl in e.pop("_bus_req"):
            wanted |= set(bl) if bl else set(avail)
        e["buses"] = sorted(b for b in avail if b in wanted)
        # diagnostics: ECU model folders along the chain, then same architecture family, then anywhere
        e["powertrain"] = powertrain(e["model"], arch)
        e["modules"] = []
        for node, m in e["ecu_models"]:
            found = model_dirs.get((node, m), [])
            fam = arch.split(".")[0]
            order = chain + sorted(a for a in found if a.startswith(fam + ".") and a not in chain) + sorted(found)
            av = next((a for a in order if a in found), None)
            if av is None:
                if (node, m) not in missing:
                    missing.add((node, m))
                    log.append({"source": SOURCE, "ref": f"{e['car_file']}:{node}/{m}", "level": "skip",
                                "msg": f"ECU model {m} has no diag folder"})
                continue
            if not fits(node, e["powertrain"]):
                continue
            fd = root / "diag" / av / node / m
            if fd not in cache:
                cache[fd] = load_module(fd, root, log)
            mod = cache[fd]
            if not mod["requests"]:
                continue
            if modules.setdefault(mod["key"], mod) is not mod:
                raise ValueError(f"module key {mod['key']} used by {mod['ref']} and {modules[mod['key']]['ref']}")
            e["modules"].append(mod["key"])
        e["modules"].sort()
        vk = (e["make"], e["model"])
        dbc_list = sorted({avail[b] for b in e["buses"]})
        if not dbc_list and not e["modules"]:
            log.append({"source": SOURCE, "ref": e["car_file"], "level": "skip",
                        "msg": f"{e['make']} {e['model']} ({arch}): no CAN frames or readable diagnostics"})
            continue
        vehicles.append(e)
        vehicle_dbcs[vk] = sorted(set(vehicle_dbcs[vk]) | set(dbc_list))
    return {"vehicles": vehicles, "dbcs": dbcs, "vehicle_dbcs": dict(vehicle_dbcs), "modules": modules}
