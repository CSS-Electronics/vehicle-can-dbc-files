"""OBDb adapter (https://github.com/OBDb, CC BY-SA 4.0).

Reads each vehicle repo's signalsets/v3/*.json (UDS 0x22 / service 0x21 requests + decoding) and
tests/test_cases/<year>/command_support.yaml (which requests and standard OBD2 PIDs a car of that model year
answered). Bit semantics follow OBDb's own decoder (OBDb/.schemas python/can/signals.py):
  - bix = bit offset into the payload after the service + DID echo, counted MSB-first (bit 0 = MSB of byte 0)
  - blsb = the bytes holding the value are little-endian
  - value = raw * mul / div + add
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path


from ..common import load_yaml, vendor_dir
from ..ir import Signal, UdsRequest
from ..names import BOOL_TABLES, comment_text, dbc_name, shorten, unit_text, value_table

SOURCE = "obdb"
SVC_OK = {"22": 0x22, "21": 0x21}


class Skip(Exception):
    pass


# Classic ISO-TP carries at most 4095 bytes. Some OBDb entries have typo bit indexes (e.g. Lexus ES 300h
# bix 695928576), which would give a DBC message of ~87 MB that cantools cannot load.
MAX_PAYLOAD_BITS = 4095 * 8
YEAR_MIN, YEAR_MAX = 1990, 2035  # explicit year lists (rare case of several non-adjacent override files)


def ecu_name(ecu_type: str | None, rx_id: int, extended: bool) -> str:
    rx = f"{rx_id:08X}" if extended else f"{rx_id:03X}"
    if not ecu_type:
        return f"ECU_{rx}"
    stem = "".join(p[:1].upper() + p[1:] for p in re.split(r"[^A-Za-z0-9]+", ecu_type) if p)
    return f"{stem}_{rx}"


def fit_choices(choices: dict, length: int, signed: bool) -> tuple[dict, list]:
    """VAL_ keys are raw values. On a signed signal, OBDb's unsigned keys (e.g. 1 on a 1-bit 'offon' flag)
    are the two's-complement bit patterns -> convert. Keys that still fall outside the raw range can never
    decode (e.g. Ford EXTERIOR_LIGHT_STATE key 216 on 1 bit) and are dropped."""
    lo, hi = (-(1 << (length - 1)), (1 << (length - 1)) - 1) if signed else (0, (1 << length) - 1)
    out, bad = {}, []
    for k, v in choices.items():
        raw = k - (1 << length) if signed and (1 << (length - 1)) <= k < (1 << length) else k
        if lo <= raw <= hi and raw not in out:
            out[raw] = v
        else:
            bad.append(k)
    return dict(sorted(out.items())), bad


def ext_addrs(cmd: dict, extended_id: bool) -> tuple[int | None, int | None]:
    """ISO-TP extended addressing bytes (tx, rx) from OBDb eax/tst. Verified on ~13k OBDb captures: BMW (hdr 6F1)
    responses start with the tester address F1; Toyota (hdr 750) responses echo the ECU sub-address (= tst if set)."""
    if "eax" not in cmd:
        return None, None
    if extended_id:
        raise Skip("extended addressing on a 29-bit ID")
    tx = int(cmd["eax"], 16)
    if cmd.get("tst"):
        rx = int(cmd["tst"], 16)
    elif cmd["hdr"].upper() == "6F1":
        rx = 0xF1
    else:
        rx = tx
    return tx, rx


def can_ids(cmd: dict) -> tuple[int, int, bool]:
    """(tx_id, rx_id, extended) from OBDb hdr/rax/pri/tst (ELM327 conventions, verified on OBDb test data:
    hdr DADA -> 18DADAF1 / rax DA -> 18DAF1DA; hdr FC00 + pri 17 + tst 76 -> 17FC0076 / rax FE0076 -> 17FE0076)."""
    hdr = cmd["hdr"].upper()
    rax = cmd.get("rax", "").upper()
    if len(hdr) == 3:
        tx = int(hdr, 16)
        if not rax and tx == 0x6F1 and cmd.get("eax"):  # BMW: the ECU answers on 0x600 + its address
            rax = f"{0x600 + int(cmd['eax'], 16):03X}"
        if not rax:
            # OBDb default = physical request ID + 8 (ISO 15765-4; captured e.g. Volvo V40 720 -> 728).
            # 7DF is the functional broadcast: no single response ID.
            if tx != 0x7DF and tx + 8 <= 0x7FF:
                rax = f"{tx + 8:03X}"
            else:
                raise Skip("no receive address (rax)")
        if len(rax) != 3:
            raise Skip(f"unexpected 11-bit rax {rax}")
        return tx, int(rax, 16), False
    if len(hdr) == 4:
        pri = cmd.get("pri", "18").upper()
        tst = cmd.get("tst")
        if not rax and hdr.startswith("DA"):  # physical 29-bit: the ECU answers 18DA<tester><ecu>
            rax = hdr[2:]
        if not tst:
            tst = rax[-2:] if len(rax) >= 4 else "F1"
        tx = int(pri + hdr + tst.upper(), 16)
        if len(rax) == 2:
            rx = int(pri + hdr[:2] + tst.upper() + rax, 16)
        elif 4 <= len(rax) <= 6:
            rx = int(pri + rax.rjust(6, "0"), 16)
        elif len(rax) == 8:
            rx = int(rax, 16)
        else:
            raise Skip(f"unexpected 29-bit rax '{rax}'")
        return tx, rx, True
    raise Skip(f"unexpected hdr '{hdr}'")


def convert_fmt(fmt: dict) -> dict:
    """OBDb fmt -> DBC bit layout relative to payload + scaling."""
    bix = fmt.get("bix", 0)
    length = fmt["len"]
    if bix < 0 or length <= 0 or bix + length > MAX_PAYLOAD_BITS:
        raise Skip(f"bit range outside an ISO-TP payload (bix {bix}, len {length})")
    byte, r = divmod(bix, 8)
    if fmt.get("blsb") and length > 8 and "map" not in fmt:
        nbits = ((length + 7) // 8) * 8
        shift = nbits - r - length
        if shift < 0:
            raise Skip(f"little-endian value not aligned (bix {bix}, len {length})")
        start, order = byte * 8 + shift, "little_endian"
    else:
        start, order = byte * 8 + (7 - r), "big_endian"
    mul = fmt.get("mul", 1)
    div = fmt.get("div", 1)
    return {
        "start": start, "length": length, "byte_order": order,
        "signed": bool(fmt.get("sign", False)),
        "scale": mul / div, "offset": fmt.get("add", 0),
        "null_min": fmt.get("nullmin"), "null_max": fmt.get("nullmax"),
    }


def vehicle_prefix(commands: list[dict]) -> str | None:
    """OBDb ids carry a model prefix (EV6_, KONAEV_, TAYCAN_). Return it if >= 80% of signals share it."""
    firsts = Counter(s["id"].split("_", 1)[0] for c in commands for s in c["signals"] if "_" in s["id"])
    total = sum(len(c["signals"]) for c in commands)
    if firsts and total:
        p, n = firsts.most_common(1)[0]
        if n / total >= 0.8:
            return p + "_"
    return None


def year_filter(f: dict | None) -> dict | None:
    if not f:
        return None
    out = {k: f[k] for k in ("from", "to") if k in f}
    if f.get("years"):
        out["years"] = sorted(f["years"])
    return out or None


def load_vehicle(repo: str, log: list[dict]) -> dict:
    """Returns {"requests": [UdsRequest], "supported": {year: {ecu_hdr: [cmd ids]}}, "years": set, ...}."""
    root = vendor_dir(f"OBDb/{repo}")
    requests: list[UdsRequest] = []
    files = sorted((root / "signalsets" / "v3").glob("*.json"))
    all_commands = []
    for f in files:
        d = json.loads(f.read_text(encoding="utf-8"))
        file_years = None
        m = re.fullmatch(r"(\d{4})-(\d{4})", f.stem)
        if m:
            file_years = {"from": int(m[1]), "to": int(m[2])}
        ecu_types = {e["hdr"].upper(): e.get("type") for e in d.get("ecu", [])}
        all_commands.append((f, d, file_years, ecu_types))

    prefix = vehicle_prefix([c for _, d, _, _ in all_commands for c in d["commands"]])

    # A model-year file (e.g. 2017-2017.json) overrides default.json for its years: an unfiltered default command
    # with the same hdr/rax/cmd must not claim those years (else the merge keeps only one variant).
    def cmd_key(c: dict) -> tuple:
        return c["hdr"].upper(), c.get("rax", "").upper(), json.dumps(c["cmd"], sort_keys=True)
    overridden: dict[tuple, list[tuple[int, int]]] = defaultdict(list)
    for _, d, fy, _ in all_commands:
        if fy:
            for c in d["commands"]:
                overridden[cmd_key(c)].append((fy["from"], fy["to"]))

    def default_years(c: dict) -> dict | None:
        spans = sorted(set(overridden.get(cmd_key(c), [])))
        if not spans:
            return None
        if len(spans) == 1 or all(spans[i][1] + 1 >= spans[i + 1][0] for i in range(len(spans) - 1)):
            a, b = spans[0][0], max(s[1] for s in spans)
            return {"from": b + 1, "to": a - 1}  # wrap-around: <= a-1 OR >= b+1
        covered = {y for a, b in spans for y in range(a, b + 1)}
        return {"years": [y for y in range(YEAR_MIN, YEAR_MAX + 1) if y not in covered]}

    for f, d, file_years, ecu_types in all_commands:
        for cmd in d["commands"]:
            (svc_s, did_s), = cmd["cmd"].items()
            ref = f"{cmd['hdr']}.{cmd.get('rax', '')}.{svc_s}{did_s}"
            try:
                if svc_s == "01":
                    raise Skip("service 01 = standard OBD2 PID (covered by the CSS OBD2 DBC)")
                if svc_s not in SVC_OK:
                    raise Skip(f"service {svc_s} not supported")
                tx, rx, ext = can_ids(cmd)
                tx_ea, rx_ea = ext_addrs(cmd, ext)
            except Skip as e:
                log.append({"source": SOURCE, "repo": repo, "ref": ref, "level": "skip", "msg": str(e)})
                continue
            req = UdsRequest(
                ecu=ecu_name(ecu_types.get(cmd["hdr"].upper()), rx, ext),
                tx_id=tx, rx_id=rx, extended=ext, service=SVC_OK[svc_s], did=int(did_s, 16),
                years=year_filter(cmd.get("filter")) or file_years
                or (default_years(cmd) if f.stem == "default" else None),
                unverified_years=year_filter(cmd.get("dbgfilter")),
                unverified=bool(cmd.get("dbg")),
                tx_ext_addr=tx_ea, rx_ext_addr=rx_ea,
                session=cmd.get("din"),
                period_s=cmd.get("freq"),
                source=SOURCE, source_ref=f"OBDb/{repo}:{f.name}:{ref}",
            )
            for s in cmd["signals"]:
                fmt = s["fmt"]
                try:
                    lay = convert_fmt(fmt)
                except Skip as e:
                    log.append({"source": SOURCE, "repo": repo, "ref": f"{ref}:{s['id']}", "level": "skip",
                                "msg": str(e)})
                    continue
                name = s["id"]
                if prefix and name.startswith(prefix) and len(name) > len(prefix):
                    name = name[len(prefix):]
                choices = {}
                if "map" in fmt:
                    choices = value_table({int(k): (v["value"] if isinstance(v, dict) else str(v))
                                           for k, v in fmt["map"].items()})
                elif fmt.get("unit") in BOOL_TABLES and fmt["len"] == 1:
                    choices = dict(BOOL_TABLES[fmt["unit"]])
                if choices:
                    choices, bad = fit_choices(choices, lay["length"], lay["signed"])
                    if bad:
                        log.append({"source": SOURCE, "repo": repo, "ref": f"{ref}:{s['id']}", "level": "fix",
                                    "msg": f"value table key(s) {bad} outside the raw range dropped"})
                comment = s.get("name", "")
                if s.get("description"):
                    comment += ". " + s["description"]
                req.signals.append(Signal(
                    name=dbc_name(name), unit=unit_text(fmt.get("unit", "")), choices=choices,
                    comment=comment_text(comment), source_id=s["id"], group=s.get("path", ""), **lay))
            if req.signals:
                requests.append(req)

    supported, years = load_command_support(root)
    return {"requests": requests, "supported": supported, "years": years, "prefix": prefix}


def load_command_support(root: Path) -> tuple[dict, set[int]]:
    """tests/test_cases/<year>/command_support.yaml -> {year: {ecu_hdr: [command ids]}}.
    Service 01 entries are kept as '01XX' (standard PIDs); others as 'HDR.RAX.22DDDD'."""
    out: dict[int, dict[str, list[str]]] = {}
    tc = root / "tests" / "test_cases"
    if not tc.exists():
        return out, set()
    for ydir in sorted(tc.iterdir()):
        f = ydir / "command_support.yaml"
        if not (ydir.name.isdigit() and f.exists()):
            continue
        d = load_yaml(f) or {}
        per_ecu = {}
        for ecu, items in (d.get("supported_commands_by_ecu") or {}).items():
            ids = []
            for it in items or []:
                cid = str(it).split(":", 1)[0].split("|", 1)[0]
                ids.append(cid.upper())
            per_ecu[str(ecu).upper()] = sorted(set(ids))
        out[int(ydir.name)] = per_ecu
    return out, set(out)


def standard_pids(supported: dict) -> dict[int, list[str]]:
    """{year: ['010C', ...]} union over ECUs: service 01 PIDs a car of that year answered."""
    res = {}
    for year, per_ecu in supported.items():
        pids = set()
        for ids in per_ecu.values():
            for cid in ids:
                m = re.fullmatch(r"(?:[0-9A-F]+\.[0-9A-F]+\.)?01([0-9A-F]{2})", cid)
                if m:
                    pids.add("01" + m[1])
        res[year] = sorted(pids)
    return res


def obd2_request_ids(per_ecu: dict[str, list[str]]) -> list[str]:
    """CAN IDs to send service 01 requests to: 7DF (11-bit) and / or 18DB33F1 (29-bit), from the ECUs that answered.
    Empty for old cars recorded on other buses than CAN (ISO 9141, KWP2000, J1850)."""
    ids = set()
    for ecu, cmds in per_ecu.items():
        if any(re.fullmatch(r"(?:[0-9A-F]+\.[0-9A-F]+\.)?01[0-9A-F]{2}", c) for c in cmds):
            if re.fullmatch(r"7[0-9A-F]{2}", ecu):
                ids.add("7DF")
            elif re.fullmatch(r"(18)?D[AB][0-9A-F]{2}(F1)?", ecu):
                ids.add("18DB33F1")
    return sorted(ids, reverse=True)


def confirmed_requests(supported: dict) -> dict[str, list[int]]:
    """{'HDR.RAX.22DDDD': [years answered]} for UDS / service 21 requests."""
    res: dict[str, list[int]] = {}
    for year, per_ecu in supported.items():
        for ids in per_ecu.values():
            for cid in ids:
                if re.fullmatch(r"[0-9A-F]+\.[0-9A-F]+\.2[12][0-9A-F]+", cid):
                    res.setdefault(cid, []).append(year)
    return {k: sorted(v) for k, v in res.items()}


def list_vehicle_repos() -> list[str]:
    from ..common import VENDOR
    return sorted(p.name[len("OBDb__"):] for p in VENDOR.glob("OBDb__*")
                  if (p / "signalsets").exists() and p.name != "OBDb__SAEJ1979")
