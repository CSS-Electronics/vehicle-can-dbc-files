"""Build dist/ from the fetched sources.

    python -m vcdb.build                 # pilot vehicles (catalog/vehicles.yaml `pilot`)
    python -m vcdb.build --all           # every vehicle found in the sources
    python -m vcdb.build --candb         # also open each UDS DBC in Vector CANdb++ (slow, GUI)

Steps: adapters -> vehicle matching -> UDS merge (source priority) -> UDS DBC + uds-requests.json ->
broadcast DBCs (pass-through; minimal fixes only for blocking issues) -> validation -> OBDb oracle ->
vehicle JSON + index.json -> reports/build-report.md.
dist/ holds no timestamps, so two builds on the same pinned sources give identical files.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import sys
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
from pathlib import Path

import cantools
import yaml

from . import dbcfix, dbcmeta, obd2, oracle, validate
from .adapters import abrp, contrib, curated, mg, obdb, opendbc, psa
from .common import (DIST, REPORTS, ROOT, load_catalog, load_lock, load_release, load_sources, slug, vendor_dir,
                     write_json)
from .emit_dbc import build_uds_dbc, fmt_years
from .emit_requests import module_json, requests_json
from .format import load_requests, write_dist
from .ir import UdsRequest, year_set

CACHE = ROOT / ".cache" / "validate"
OBD2_ZIP_DIR = ROOT.parent / "dbc-files" / "obd2-dbc"
TREES = {"MIT": "mit", "Apache-2.0": "apache-2.0", "CC-BY-SA-4.0": "cc-by-sa-4.0"}
RESTRICTIVENESS = ["mit", "apache-2.0", "cc-by-sa-4.0"]
LICENSE_NAMES = {"CC-BY-SA-4.0": "CC BY-SA 4.0"}  # as written in the DBC files


# ------------------------------------------------------------------ helpers
@lru_cache(maxsize=1)
def _checker_version() -> bytes:
    """Results of older linter or check versions must not be used."""
    tools = validate.CHECK_DBC.parent
    return b"".join([(dbcfix.LINT.parent / n).read_bytes() for n in ("dbc_lint.py", "dbc_syntax.py")]
                    + [(tools / n).read_bytes() for n in ("check_dbc.py", "dbc_editor_check.mts", "webcan_check.mts")])


def cached_checks(path: Path, candb: bool) -> dict:
    h = hashlib.sha256(_checker_version() + path.read_bytes()).hexdigest()[:20]
    f = CACHE / f"{h}{'-candb' if candb else ''}.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    res = validate.run_checks(path, candb=candb)
    if any(v["summary"] == "failed" for v in res.values()):
        return res  # also when a check tool could not run (e.g. moved): never cache that
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(res), encoding="utf-8")
    return res


def obd2_pid_names() -> tuple[dict[str, dict[str, str]], str, dict[int, list[dict]]]:
    """({'0C': {'S01PID0C_EngineRPM': 'rpm'}}, version, OBD2-over-UDS signals) from the newest CSS OBD2 DBC zip (ISO-TP
    version). The first one: signal name -> unit, per PID."""
    zips = sorted(OBD2_ZIP_DIR.glob("obd-dbc-files-v*.zip"),
                  key=lambda p: [int(x) for x in re.findall(r"\d+", p.stem)])
    if not zips:
        return {}, "", {}
    z = zipfile.ZipFile(zips[-1])
    name = next(n for n in z.namelist() if re.search(r"iso-tp-version/can1-OBD-isotp-v[\d.]+\.dbc$", n))
    text = z.read(name).decode("latin1")
    out: dict[str, dict[str, str]] = defaultdict(dict)
    for sig, pid, unit in sorted(set(re.findall(r'SG_ (S01PID([0-9A-F]{2})_\w+) m\d+ [^"]*"([^"]*)"', text))):
        out[pid][sig] = unit
    return dict(out), zips[-1].stem, obd2.css_signals(text)


def obd2_pids_doc(pids: set[str], names: dict[str, dict[str, str]], decode_with: str) -> dict:
    """obd2-pids.json: what each PID is, and its signals and units in the CSS OBD2 DBC. All PIDs of the catalog, and those
    that only the source knows (`pids`)."""
    cat = yaml.safe_load((ROOT / "catalog" / "obd2-pids.yaml").read_text(encoding="utf-8"))
    texts = cat["descriptions"]
    pids = pids | {f"01{p}" for p in texts}
    return {
        "schema": "vehicle-can-dbc-files/obd2-pids/1", "decode_with": decode_with or "CSS Electronics OBD2 DBC",
        "descriptions": {p: texts[p[2:]] for p in sorted(pids) if p[2:] in texts},
        "multi_frame": [f"01{p}" for p in sorted(cat["multi_frame"])],
        "units": {s: u for p in sorted(pids) for s, u in names.get(p[2:], {}).items() if u},
        "signals": {p: list(names.get(p[2:], {})) for p in sorted(pids)}}


def car_name(make: str, model: str, cat: dict) -> tuple[str, str]:
    """One spelling per make, and the maker's spelling of the model ("ID3" -> "ID.3", "CR V" -> "CR-V")."""
    make = cat.get("make_names", {}).get(make, make)
    model = cat.get("model_names", {}).get(f"{make} {model}", model)
    for h in cat.get("hyphenated", []):
        model = re.sub(rf"\b{re.escape(h.replace('-', ' '))}\b", h, model)
    return make, model


def split_obdb_repo(repo: str, multi: list[str]) -> tuple[str, str]:
    if repo in multi:  # make-wide repo (e.g. OBDb "Mercedes-Benz"): signals shared across the brand
        return repo, "(all models)"
    for mk in multi:
        if repo.startswith(mk + "-"):
            make, rest = mk, repo[len(mk) + 1:]
            break
    else:
        make, rest = repo.split("-", 1)
    # 'F-150' keeps its hyphen; other hyphens are word breaks
    model = re.sub(r"\b([A-Za-z]{1,2})-(?=\d)", "\\1\x00", rest).replace("-", " ").replace("\x00", "-")
    return make.replace("-", " ") if make not in multi else make, model


def dbc_stats(path: Path) -> dict:
    try:
        db = cantools.database.load_file(str(path), strict=False)
        return {"messages": len(db.messages), "signals": sum(len(m.signals) for m in db.messages)}
    except Exception:  # noqa: BLE001
        return {"messages": None, "signals": None}


def write_text_crlf_safe(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


# ------------------------------------------------------------------ main build
def year_universe(reqs: list[UdsRequest], years: set[int]) -> set[int]:
    """Contiguous model-year range spanning the vehicle's known years and every year-filter bound."""
    pts = set(years)
    for r in reqs:
        if r.years:
            pts |= {r.years[k] for k in ("from", "to") if k in r.years} | set(r.years.get("years") or ())
    return set(range(min(pts), max(pts) + 1)) if pts else set()


def year_bands(reqs: list[UdsRequest], universe: set[int], key: str) -> list[tuple]:
    """[(label, file tag, years)]: one band (None, None, None) unless the merge drops signals between requests
    for disjoint model years (e.g. OBDb Leaf 2101 before / from 2018). Then split the model years into bands
    where the set of applicable conflicting requests is constant, one DBC per band."""
    probe: list[dict] = []
    build_uds_dbc(copy.deepcopy(reqs), "", probe, key, universe)
    refs = {e["ref"] for e in probe if e.get("year_conflict")}
    if not refs:
        return [(None, None, None)]
    keys = {(r.rx_id, r.service, r.did) for r in reqs if r.source_ref in refs}
    variants = [r for r in reqs if (r.rx_id, r.service, r.did) in keys and r.years]
    lo, hi = min(universe), max(universe)
    bands: list[list] = []
    for yr in sorted(universe):
        sig = tuple(i for i, r in enumerate(variants) if yr in year_set(r.years, universe))
        if bands and bands[-1][0] == sig:
            bands[-1][2] = yr
        else:
            bands.append([sig, yr, yr])
    out = []
    for _, a, b in bands:
        if a == lo:
            label, tag = f"<={b}", f"up-to-{b}"
        elif b == hi:
            label, tag = f"{a}+", f"{a}-on"
        else:
            label, tag = f"{a}-{b}", f"{a}-{b}"
        out.append((label, tag, set(range(a, b + 1))))
    return out


_ctx: dict = {}  # what build_uds needs besides the car, set once per worker process


def _init_worker(ctx: dict) -> None:
    _ctx.update(ctx)


def build_uds(ve: dict) -> dict:
    """The UDS files of one car, checked and tested. Cars do not depend on each other here, so this runs in parallel."""
    key, al, sources, lock = ve["key"], ve["aliases"], _ctx["sources"], _ctx["lock"]
    log: list[dict] = []
    validations: dict[str, dict] = {}
    years: set[int] = set()
    uds = oracle_result = None

    # UDS requests from all sources, in priority order
    reqs: list[UdsRequest] = []
    uds_sources = []
    supported = {}
    confirmed = {}
    for repo in al.get("obdb", []):
        d = obdb.load_vehicle(repo, log)
        reqs += d["requests"]
        supported.update(d["supported"])
        confirmed.update(obdb.confirmed_requests(d["supported"]))
        years |= d["years"]
        uds_sources.append(("obdb", f"OBDb/{repo}"))
    for f in al.get("abrp", []):
        reqs += abrp.load_file(f, log)
        uds_sources.append(("abrp", f"{abrp.REPO}/{f}"))
    for f in al.get("mg_ev_pids", []):
        reqs += mg.load_file(f, log)
        uds_sources.append(("mg_ev_pids", f"{mg.REPO}/{f}"))
    for csrc, by_key in _ctx["curated_reqs"].items():
        for ck in al.get(f"curated_{csrc}", []):
            reqs += copy.deepcopy(by_key.get(ck, []))
            uds_sources.append((csrc, f"{sources[csrc]['repo']}#" + (f"contrib/{ck}" if csrc == "contrib"
                                                                      else f"curated/{csrc}/{ck}.yaml")))
    years |= ve.get("curated_years", set())
    years |= ve.get("psa_years", set())
    prio = {n: s.get("priority", 9) for n, s in sources.items()}
    reqs.sort(key=lambda r: prio.get(r.source, 9))
    reqs = obd2.apply(reqs, _ctx["obd2_css"], _ctx["obd2_rules"], key, log)

    if reqs:
        used_srcs = sorted({r.source for r in reqs})
        universe = year_universe(reqs, years)
        title = f"UDS DBC for {ve['make']} {ve['model']}."
        origins: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for src, ref in uds_sources:
            repo = "/".join(ref.split("#")[0].split("/")[:2])
            origins[src].append((f"https://github.com/{repo}", LICENSE_NAMES.get(sources[src]["license"], sources[src]["license"])))
        built = []  # (file name, band label, band years, merged requests, text, addressing)
        seen_log = set()
        # Extended-addressing requests (BMW 6F1, Toyota 750) go to separate *-uds-extaddr*.dbc files: CSS MF4
        # decoders and webCAN decode normal addressing only, so the normal DBC must stay clean for them.
        for addressing, greqs in (("normal", [r for r in reqs if not r.ext_addr]),
                                  ("extended", [r for r in reqs if r.ext_addr])):
            if not greqs:
                continue
            gtag, gtitle = ("", "") if addressing == "normal" else (
                "-extaddr", " ISO-TP EXTENDED addressing (address byte in every CAN frame): decode with e.g. "
                            "python-can + can-isotp; not supported by CSS MF4 decoders / webCAN yet.")
            for label, file_tag, yrs in year_bands(greqs, universe, key):
                breqs = copy.deepcopy(greqs if yrs is None else
                                      [r for r in greqs if year_set(r.years, universe) & yrs])
                blog: list[dict] = []
                text, merged = build_uds_dbc(
                    breqs, title + gtitle + (f" Model years {label}." if label else ""), blog, key, universe, origins)
                if not any(r.signals for r in merged):  # no request applies to this model-year band
                    continue
                for e in blog:  # same drops repeat per band
                    sig_ = json.dumps(e, sort_keys=True)
                    if sig_ not in seen_log:
                        seen_log.add(sig_)
                        log.append(e)
                built.append((f"{key}-uds{gtag}{'-' + file_tag if file_tag else ''}.dbc", label, yrs, merged,
                              text, addressing))
        all_merged = [r for b in built for r in b[3]]
        kept_srcs = sorted({s.source for r in all_merged for s in r.signals})
        tree = max((sources[s]["license_tree"] for s in kept_srcs), key=RESTRICTIVENESS.index)
        rel_dir = f"{tree}/uds/{key}"
        for old in (DIST / rel_dir).glob(f"{key}-uds*.dbc"):
            old.unlink()
        orc: dict[str, dict] = {}
        dbc_files, blocking_any = [], False
        for fname, label, yrs, merged, text, addressing in built:
            dbc_rel = f"{rel_dir}/{fname}"
            write_text_crlf_safe(DIST / dbc_rel, text)
            res = cached_checks(DIST / dbc_rel, candb=_ctx["candb"])
            blk = validate.blocking(res, own=True)
            blocking_any |= bool(blk)
            validations[dbc_rel] = {"policy": "own", "blocking": blk, "results": {
                k: {"errors": len(v["errors"]), "warnings": len(v["warnings"])} for k, v in res.items()}}
            dbc_files.append({"file": dbc_rel, "years": label, "addressing": addressing})
            for repo in al.get("obdb", []):
                o = oracle.run(repo, DIST / dbc_rel, [r for r in merged if r.source == "obdb"], yrs)
                acc = orc.setdefault(repo, {"cases": 0, "values": 0, "pass": 0, "fail": [], "skipped_cases": 0})
                for k in ("cases", "values", "pass", "skipped_cases"):
                    acc[k] += o[k]
                acc["fail"] = (acc["fail"] + o["fail"])[:20]
        oracle_result = orc
        rj = requests_json(key, ve, [(f, lab, m) for f, lab, _, m, _, _ in built], confirmed, tree,
                           uds_sources, lock, universe)
        write_dist(DIST / rel_dir / "uds-requests.json", rj, split=("requests",))
        uds = {"dbc_files": dbc_files, "requests_file": f"{rel_dir}/uds-requests.json",
               "license_tree": tree, "ecus": len({r["rx_id"] for r in rj["requests"]}),
               "requests": len(rj["requests"]),
               "signals": sum(len(r["signals"]) for r in rj["requests"] if not r.get("obd2")),
               "signals_obd2": sum(len(r["signals"]) for r in rj["requests"] if r.get("obd2")),
               "signals_verified": sum(len(r["signals"]) for r in rj["requests"]
                                       if not r.get("unverified") and not r.get("obd2")),
               "sources": kept_srcs,
               "validation": "PASS" if not blocking_any else "FAIL"}
        if used_srcs != kept_srcs:
            log.append({"vehicle": key, "level": "info",
                        "msg": f"sources without unique signals after merge: {set(used_srcs) - set(kept_srcs)}"})

    return {"uds": uds, "oracle": oracle_result, "validations": validations, "years": years, "supported": supported,
            "uds_sources": uds_sources, "log": log}


def build(all_vehicles: bool, candb: bool) -> int:
    sources = load_sources()
    lock = load_lock()
    cat = load_catalog()
    pilot = set(cat.get("pilot", []))
    multi = cat.get("multiword_makes", [])
    log: list[dict] = []

    # ---- vehicles: catalog entries + automatic discovery
    vehicles: dict[str, dict] = {}

    def vehicle(key: str, make: str, model: str) -> dict:
        if key not in vehicles:
            make, model = car_name(make, model, cat)
            vehicles[key] = {"key": key, "make": make, "model": model, "aliases": defaultdict(list)}
        return vehicles[key]

    for v in cat["vehicles"]:
        ve = vehicle(v["key"], v["make"], v["model"])
        for src, ids in (v.get("aliases") or {}).items():
            ve["aliases"][src] += ids
    alias_owner = {(src, i): v["key"] for v in cat["vehicles"] for src, ids in (v.get("aliases") or {}).items()
                   for i in ids if isinstance(i, str)}  # dict items (opendbc_dbc with years) never own a key

    for repo in obdb.list_vehicle_repos():
        make, model = split_obdb_repo(repo, multi)
        key = alias_owner.get(("obdb", repo)) or slug(" ".join(car_name(make, model, cat)))
        ve = vehicle(key, make, model)
        if repo not in ve["aliases"]["obdb"]:
            ve["aliases"]["obdb"].append(repo)

    od = opendbc.load(log)
    for car in od["cars"]:
        name = f"{car['make']} {car['model']}"
        key = alias_owner.get(("opendbc", name)) or slug(" ".join(car_name(car["make"], car["model"], cat)))
        if key in vehicles or all_vehicles:
            vehicle(key, car["make"], car["model"])["aliases"]["opendbc_rows"].append(car)

    # hand-curated extractions (curated/<source>/*.yaml, e.g. OVMS poll tables)
    curated_reqs: dict[str, dict[str, list[UdsRequest]]] = {}
    for csrc in ("ovms",):
        curated_reqs[csrc] = curated.load_dir(csrc, log)
        for cv in curated.vehicles(csrc):
            ve = vehicle(cv["key"], cv["make"], cv["model"])
            ve["aliases"][f"curated_{csrc}"].append(cv["key"])
            if cv["years"]:
                ve.setdefault("curated_years", set()).update(range(cv["years"][0], cv["years"][1] + 1))

    # direct contributions (contrib/<car key>/, MIT): UDS requests merge like curated ones, broadcast DBCs below
    contrib_cars = {c["key"]: c for c in contrib.load(log)}
    curated_reqs["contrib"] = {k: c["uds"] for k, c in contrib_cars.items() if c["uds"]}
    for k, c in contrib_cars.items():
        ve = vehicle(k, c["make"], c["model"])
        if c["uds"]:
            ve["aliases"]["curated_contrib"].append(k)
            ve.setdefault("curated_years", set()).update(y for r in c["uds"] if r.years
                                                         for y in range(r.years["from"], r.years["to"] + 1))

    # PSA-RE (Peugeot / Citroen / DS / Opel ...): broadcast DBCs per architecture + bus, UDS / KWP requests per ECU
    # module (shared by the cars that may have it)
    psa_data = psa.load(log) if sources["psa_re"]["role"] == "data" else {"vehicles": [], "modules": {}}
    for pv in psa_data["vehicles"]:
        key = slug(f"{pv['make']} {pv['model']}")
        if pv["make"] == "Vauxhall" and f"opel-{slug(pv['model'])}" in vehicles:
            key = f"opel-{slug(pv['model'])}"
        if key not in vehicles and not all_vehicles:
            continue
        ve = vehicle(key, pv["make"], pv["model"])
        ref = f"{pv['make']}|{pv['model']}"
        if ref not in ve["aliases"]["psa"]:
            ve["aliases"]["psa"].append(ref)
        y0, y1 = pv["years"] or [None, None]
        for m in pv["modules"]:  # module -> model-year ranges of the car versions that list it
            ve.setdefault("psa_modules", {}).setdefault(m, set()).add((y0, y1))
        if y0:
            ve.setdefault("psa_years", set()).update(range(y0, (y1 or 2026) + 1))

    excluded = set(cat.get("exclude", []))
    selected = sorted(k for k in vehicles if (all_vehicles or k in pilot or k in contrib_cars) and k not in excluded)

    # ---- outputs
    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)
    pid_names, obd2_dbc, obd2_css = obd2_pid_names()
    if not obd2_css:
        print(f"WARNING: no CSS Electronics OBD2 DBC in {OBD2_ZIP_DIR}: OBD2 signals keep their source names")
    obd2_rules = obd2.load_rules((ROOT / "catalog" / "obd2-names.yaml").read_text(encoding="utf-8"))
    oracle_results = {}
    validations = {}
    broadcast_done: dict[str, dict] = {}  # "opendbc/<name>" -> info
    used_modules: set[str] = set()
    obd2_pids: set[str] = set()
    index = []

    def publish_broadcast(src: str, name: str, text: str, upstream: str, license_: str) -> dict:
        rel = f"{TREES[license_]}/{src}/{name}.dbc"
        if rel in broadcast_done:
            return broadcast_done[rel]
        out = DIST / rel
        tmp = ROOT / ".cache" / "stage" / f"{src}__{name}.dbc"
        write_text_crlf_safe(tmp, text)
        res = cached_checks(tmp, candb=False)
        blk = validate.blocking(res, own=False)
        fixes: list[dict] = []
        modified = False
        if blk:
            fixed, _ = dbcfix.fix(text, tmp, f"{src}/{name}", fixes)
            if fixed is None:
                info = {"file": None, "excluded": True, "reason": [f["msg"] for f in fixes
                                                                   if f["level"] == "exclude"]}
                log.extend(fixes)
                broadcast_done[rel] = info
                return info
            write_text_crlf_safe(tmp, fixed)
            res = cached_checks(tmp, candb=False)
            blk = validate.blocking(res, own=False)
            if blk:
                log.append({"dbc": f"{src}/{name}", "level": "exclude", "msg": "; ".join(blk[:3])})
                info = {"file": None, "excluded": True, "reason": blk[:3]}
                broadcast_done[rel] = info
                return info
            text, modified = fixed, True
            log.extend(fixes)
        key_ = {"opendbc-boggyver": "tesla_boggyver", "psa-re": "psa_re"}.get(src, src)
        text = dbcmeta.stamp(text, [(sources[key_]["url"], LICENSE_NAMES.get(license_, license_))])
        write_text_crlf_safe(tmp, text)
        res = cached_checks(tmp, candb=False)
        blk = validate.blocking(res, own=False)
        if blk:
            raise RuntimeError(f"{src}/{name}: the metadata broke the file: {blk[:3]}")
        write_text_crlf_safe(out, text)
        info = {"file": rel, "excluded": False, "modified": modified, "upstream": upstream,
                "fixes": [f["msg"] for f in fixes if f["level"] == "fix"],
                "cosmetic_findings": len(validate.cosmetic(res, own=False)), **dbc_stats(out)}
        validations[rel] = {"policy": "pass-through", "blocking": blk, "results": {
            k: {"errors": len(v["errors"]), "warnings": len(v["warnings"])} for k, v in res.items()}}
        broadcast_done[rel] = info
        return info

    ctx = {"sources": sources, "lock": lock, "curated_reqs": curated_reqs, "obd2_css": obd2_css, "obd2_rules": obd2_rules,
           "candb": candb}
    # 8 workers: more is slower, the disk is the limit. CANdb++ is one GUI program, so no parallel work with it
    with ProcessPoolExecutor(1 if candb else min(8, os.cpu_count() or 1), initializer=_init_worker, initargs=(ctx,)) as pool:
        done = dict(zip(selected, pool.map(build_uds, [vehicles[k] for k in selected], chunksize=4)))

    for key in selected:
        ve = vehicles[key]
        al = ve["aliases"]
        vj = {"key": key, "make": ve["make"], "model": ve["model"], "years": [], "obd2": None, "uds": None, "can": [], "flags": [], "sources": []}
        r = done[key]
        years, supported, uds_sources = r["years"], r["supported"], r["uds_sources"]
        vj["uds"] = r["uds"]
        log += r["log"]
        validations.update(r["validations"])
        if r["oracle"] is not None:
            oracle_results[key] = r["oracle"]

        # ---- UDS modules shared between cars (PSA-RE)
        if ve.get("psa_modules"):
            vj["uds_modules"] = car_modules(ve["psa_modules"], psa_data["modules"])
            used_modules.update(ve["psa_modules"])

        # ---- standard OBD2 PIDs (OBDb command_support)
        if supported:
            per_year = obdb.standard_pids(supported)
            per_year = {y: p for y, p in per_year.items() if p}
            if per_year:
                obd2_pids |= {p for ps in per_year.values() for p in ps}
                vj["obd2"] = {"source": "obdb", "supported_pids_by_year": {str(y): p for y, p in sorted(per_year.items())},
                              "request_ids_by_year": {str(y): obdb.obd2_request_ids(supported[y]) for y in sorted(per_year)}}

        # ---- broadcast DBCs
        rows = al.get("opendbc_rows", [])
        by_dbc: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            years |= row["years"]
            for n in row["dbcs"]:
                by_dbc[n].append(row)
            if row["support"] == "Not compatible":
                vj["flags"].append({"flag": row["support_anchor"], "years": fmt_years(
                    {"from": min(row["years"]), "to": max(row["years"])}) if row["years"] else "",
                                    "source": "opendbc docs/CARS.md", "note": f"{row['model_col']}: "
                                    + {"can-bus-security": "CAN bus security (e.g. SecOC message authentication)",
                                       "flexray": "FlexRay network, not CAN"}.get(row["support_anchor"],
                                                                                   row["support"])})
        for n, rws in sorted(by_dbc.items()):
            d = od["dbcs"][n]
            info = publish_broadcast("opendbc", n, d["text"], d["upstream"], "MIT")
            entry = {"source": "opendbc", "name": n, "bus": opendbc.dbc_role(n),
                     "platforms": sorted({r["platform"] for r in rws if r["platform"]}),
                     "years": sorted({y for r in rws for y in r["years"]}),
                     "variants": sorted({r["variant"] for r in rws if r["variant"]}),
                     "note": "openpilot harness bus (camera/ADAS). Often not visible on the OBD2 connector "
                             "behind the gateway; a contactless CAN reader on the vehicle bus may be needed.",
                     **{k: v for k, v in info.items() if k in ("file", "excluded", "reason", "modified",
                                                               "messages", "signals", "fixes")}}
            vj["can"].append(entry)
        for item in al.get("opendbc_dbc", []):
            # "name" or {dbc: name, years: [from, to]} (years = model years the DBC was recorded on / applies to)
            n, yr = (item, None) if isinstance(item, str) else (item["dbc"], item.get("years"))
            d = od["dbcs"].get(n)
            if not d:
                log.append({"vehicle": key, "level": "warn", "msg": f"opendbc DBC {n} not found"})
                continue
            info = publish_broadcast("opendbc", n, d["text"], d["upstream"], "MIT")
            vj["can"].append({"source": "opendbc", "name": n, "bus": opendbc.dbc_role(n), "platforms": [],
                              "years": list(range(yr[0], yr[-1] + 1)) if yr else [], "variants": [],
                              "note": "Community DBC in opendbc, not tied to an openpilot platform (mapped in "
                              "catalog/vehicles.yaml). Bus and coverage vary.", **{k: v for k, v in info.items() if k in (
                                  "file", "excluded", "reason", "modified", "messages", "signals", "fixes")}})
        psa_dbcs = sorted({n for ref in al.get("psa", []) for n in psa_data["vehicle_dbcs"].get(tuple(ref.split("|")), [])})
        for n in psa_dbcs:
            d = psa_data["dbcs"][n]
            info = publish_broadcast("psa-re", n, d["text"], f"{sources['psa_re']['repo']}/{d['upstream']}", "Apache-2.0")
            vj["can"].append({"source": "psa_re", "name": n, "bus": d.get("bus", ""), "platforms": [d.get("architecture", "")],
                              "years": [], "variants": [],
                              "note": f"PSA architecture {d.get('architecture', '')}, bus {d.get('bus', '')}"
                                      f"{', ' + str(d['bitrate_kbit']) + ' kbit/s' if d.get('bitrate_kbit') else ''}. "
                                      "Converted from PSA-RE (reverse-engineered); the bus may not be visible on the "
                                      "OBD2 connector.",
                              **{k: v for k, v in info.items() if k in (
                                  "file", "excluded", "reason", "modified", "messages", "signals", "fixes")}})
        for n in al.get("tesla_boggyver", []):
            # community fork of opendbc's Tesla Model S/X DBC: published next to the upstream file, marked as a variant
            src = sources["tesla_boggyver"]
            p = vendor_dir(src["repo"]) / f"{n}.dbc"
            info = publish_broadcast("opendbc-boggyver", n, p.read_text(encoding="utf-8", errors="replace"),
                                     f"{src['repo']}@{src['branch']}/{n}.dbc", "MIT")
            vj["can"].append({"source": "tesla_boggyver", "name": n, "bus": opendbc.dbc_role(n), "platforms": [],
                              "years": [], "variants": [], "variant_of": "opendbc/tesla_can",
                              "note": "Community fork of opendbc (BogGyver/opendbc, branch tesla_unity_dev) with an "
                                      "extended Tesla Model S/X DBC. Not maintained by comma.ai; prefer it over the "
                                      "upstream tesla_can.dbc when more signals are needed, verify on your car."
                                      + (" For older Model S/X firmware (before 2019.16)." if "pre1916" in n else ""),
                              **{k: v for k, v in info.items() if k in (
                                  "file", "excluded", "reason", "modified", "messages", "signals", "fixes")}})
        for f in al.get("model3dbc", []):
            p = vendor_dir(sources["model3dbc"]["repo"]) / f
            info = publish_broadcast("model3dbc", Path(f).stem, p.read_text(encoding="utf-8", errors="replace"),
                                     f, "MIT")
            vj["can"].append({"source": "model3dbc", "name": Path(f).stem, "bus": "vehicle", "platforms": [],
                              "years": [], "variants": [], "note": "Tesla Model 3/Y vehicle bus (community DBC)",
                              **{k: v for k, v in info.items() if k in (
                                  "file", "excluded", "reason", "modified", "messages", "signals", "fixes")}})

        cc = contrib_cars.get(key, {"can": []})
        for c in cc["can"]:
            info = publish_broadcast("contrib", c["name"], c["text"], c["file"], "MIT")
            years |= set(c["years"])
            by = f"Contributed by {', '.join(cc['contributors'])}."
            vj["can"].append({"source": "contrib", "name": c["name"], "bus": c["bus"], "platforms": [],
                              "years": c["years"], "variants": [],
                              "note": f"{c['note'].rstrip('.')}. {by}" if c["note"] else by,
                              **{k: v for k, v in info.items() if k in (
                                  "file", "excluded", "reason", "modified", "messages", "signals", "fixes")}})

        # ---- sources + summary
        if al.get("psa"):
            uds_sources.append(("psa_re", sources["psa_re"]["repo"]))
        for src, ref in uds_sources:
            owner_repo = "/".join(ref.split("#")[0].split("/")[:2])
            vj["sources"].append({"source": src, "ref": ref, "commit": lock.get(owner_repo),
                                  "license": sources[src]["license"]})
        if rows or al.get("opendbc_dbc"):
            vj["sources"].append({"source": "opendbc", "ref": "commaai/opendbc", "commit": lock.get("commaai/opendbc"),
                                  "license": "MIT"})
        if al.get("tesla_boggyver"):
            vj["sources"].append({"source": "tesla_boggyver", "ref": sources["tesla_boggyver"]["repo"],
                                  "commit": lock.get(sources["tesla_boggyver"]["repo"]), "license": "MIT"})
        if cc["can"] and not any(s == "contrib" for s, _ in uds_sources):
            vj["sources"].append({"source": "contrib", "ref": f"{sources['contrib']['repo']}#contrib/{key}",
                                  "commit": None, "license": "MIT"})
        if al.get("model3dbc"):
            vj["sources"].append({"source": "model3dbc", "ref": sources["model3dbc"]["repo"],
                                  "commit": lock.get(sources["model3dbc"]["repo"]), "license": "MIT"})
        vj["years"] = sorted(years)
        if not (vj["uds"] or vj.get("uds_modules") or vj["can"] or vj["obd2"]):
            continue
        write_dist(DIST / "vehicles" / f"{key}.json", vj)
        can_files = [c for c in vj["can"] if c.get("file")]
        index.append({
            "key": key, "make": ve["make"], "model": ve["model"],
            "years": [min(years), max(years)] if years else None,
            "obd2_pids": [f(len(ps) for ps in vj["obd2"]["supported_pids_by_year"].values()) for f in (min, max)]
            if vj["obd2"] else None,
            "uds_signals": vj["uds"]["signals"] if vj["uds"] else 0,
            "uds_signals_obd2": vj["uds"]["signals_obd2"] if vj["uds"] else 0,
            "uds_requests": vj["uds"]["requests"] if vj["uds"] else 0,
            **({"uds_modules": sum(len(f["modules"]) for f in vj["uds_modules"]["functions"])}
               if vj.get("uds_modules") else {}),
            "can_signals": sum(c.get("signals") or 0 for c in can_files),
            "can_dbcs": len(can_files),
            "flags": sorted({f["flag"] for f in vj["flags"]}),
            "file": f"vehicles/{key}.json",
        })

    publish_modules(used_modules, psa_data["modules"], sources["psa_re"]["repo"], lock, candb, log, validations)
    write_dist(DIST / "obd2-pids.json", obd2_pids_doc(obd2_pids, pid_names, obd2_dbc),
               split=("descriptions", "units", "signals"))
    makes = {v["make"] for v in index}
    write_dist(DIST / "index.json", {
        "schema": "vehicle-can-dbc-files/index/1", "release": load_release(),
        "make_aliases": {m: a for m, a in sorted(cat.get("make_aliases", {}).items()) if m in makes},
        "vehicles": index}, split=("vehicles",))
    write_license_trees()
    write_report(selected, index, log, oracle_results, validations, broadcast_done, lock)
    fails = [k for k, v in validations.items() if v["blocking"]]
    print(f"{len(index)} vehicles, {len(validations)} DBCs validated, {len(fails)} with blocking issues")
    for f in fails:
        print("  BLOCKING:", f, validations[f]["blocking"][:2])
    return 1 if fails else 0


# ------------------------------------------------------------------ shared UDS modules (PSA-RE)
MODULE_DIR = "apache-2.0/psa-re/modules"
MODULE_NOTE = ("The car has one module per function; which of the listed ones is fitted depends on engine, gearbox, "
               "trim and year. Read the part number (python -m vcdb.modules <vehicle>) or try the alternatives.")


def car_modules(mods: dict[str, set], data: dict) -> dict:
    """Modules a car may have, grouped by function. years only when the car's versions differ."""
    spans = {y for ys in mods.values() for y in ys}
    funcs: dict[str, dict] = {}
    for k in sorted(mods):
        m = data[k]
        f = funcs.setdefault(m["node"], {"function": m["node"], "title": m["title"], "modules": []})
        ys = [[a, b] for a, b in sorted(mods[k], key=str) if a] if mods[k] != spans else []
        f["modules"].append({"module": k, **({"years": ys} if ys else {})})
    return {"source": "psa_re", "license_tree": "apache-2.0", "index": f"{MODULE_DIR}/index.json",
            "note": MODULE_NOTE, "functions": [funcs[n] for n in sorted(funcs)]}


def publish_modules(used: set[str], data: dict, repo: str, lock: dict, candb: bool, log: list[dict],
                    validations: dict) -> None:
    """<module>.dbc + <module>.json once per module, index.json and part-numbers.json for the lookup."""
    if not used:
        return
    index = {}
    for k in sorted(used):
        m = data[k]
        fname = f"{k}.dbc"
        title = (f"UDS DBC for the PSA ECU module {m['node']} {m['model']} ({m['title']}). See {k}.json.")
        text, merged = build_uds_dbc(copy.deepcopy(m["requests"]), title, log, f"psa-module:{k}", set(),
                                     {"psa_re": [(f"https://github.com/{repo}", "Apache-2.0")]})
        rel = f"{MODULE_DIR}/{fname}"
        write_text_crlf_safe(DIST / rel, text)
        res = cached_checks(DIST / rel, candb=candb)
        validations[rel] = {"policy": "own", "blocking": validate.blocking(res, own=True), "results": {
            c: {"errors": len(v["errors"]), "warnings": len(v["warnings"])} for c, v in res.items()}}
        doc = module_json(m, fname, merged, "psa_re", repo, lock)
        write_dist(DIST / MODULE_DIR / f"{k}.json", doc, split=("requests",))
        index[k] = {"function": m["node"], "title": m["title"], "ecu_model": m["model"],
                    "rx_ids": sorted({r["rx_id"] for r in doc["requests"]}), "requests": len(doc["requests"]),
                    "signals": sum(len(r["signals"]) for r in doc["requests"]), "identification": m["identification"]}
    write_dist(DIST / MODULE_DIR / "index.json", {"schema": "vehicle-can-dbc-files/uds-module-index/1",
                                                  "modules": index}, split=("modules",))
    write_dist(DIST / MODULE_DIR / "part-numbers.json", {
        "schema": "vehicle-can-dbc-files/part-numbers/1",
        "note": "ECU part numbers per module, space separated. A few part numbers are listed for several modules.",
        "modules": {k: " ".join(data[k]["part_numbers"]) for k in sorted(used)}}, split=("modules",))


# ------------------------------------------------------------------ license trees + report
def write_license_trees():
    lic = ROOT / "LICENSES"
    for tree, files in {"mit": ["opendbc-MIT.txt", "model3dbc-MIT.txt", "ovms-MIT.txt", "boggyver-opendbc-MIT.txt", "contrib-MIT.txt"],
                        "apache-2.0": ["Apache-2.0.txt", "NOTICE-apache-sources.md", "contrib-MIT.txt"],
                        # UDS files here also hold requests merged in from the Apache-2.0 and MIT (OVMS) sources
                        "cc-by-sa-4.0": ["CC-BY-SA-4.0.txt", "NOTICE-obdb.md", "Apache-2.0.txt",
                                         "NOTICE-apache-sources.md", "ovms-MIT.txt", "contrib-MIT.txt"]}.items():
        d = DIST / tree
        if not d.exists():
            continue
        for f in files:
            if (lic / f).exists():
                shutil.copy(lic / f, d / f)
    if (lic / "dist-README.md").exists():
        shutil.copy(lic / "dist-README.md", DIST / "README.md")


def differences(log: list[dict], broadcast: dict) -> list[str]:
    """Report section: How much each rule in "Where we differ from the source" (LICENSES/dist-README.md) changes."""
    from vehicle_dbc import send_id, send_order  # the transmit list rules of our tools
    n = Counter(e.get("level") for e in log)
    fixed = [k for k, v in broadcast.items() if v.get("modified")]
    uds_fix = [e for e in log if e.get("level") == "fix" and e.get("source") == "obdb"]
    to_ecu, merged = Counter(), Counter()
    for path in sorted(DIST.glob("*/uds/*/uds-requests.json")):
        reqs = load_requests(path)["requests"]
        car = path.parent.name
        to_ecu[car] = sum(send_id(r) != r["tx_id"] for r in reqs)
        merged[car] = len(reqs) - len(send_order(reqs))
    cars = lambda c: sum(1 for v in c.values() if v)  # noqa: E731
    rows = [
        ("Left out: Requests and signals we cannot convert, or standard OBD2 (service 01)", n["skip"], "", "skip"),
        ("Left out: Signals with the same bits as another source's signal", n["drop"], "", "drop"),
        ("Left out: OBD2 data over UDS that the source decodes wrongly", n["obd2-wrong"], "", "obd2-wrong"),
        ("Renamed: OBD2 data over UDS (`source_name` keeps the source's name)", n["obd2-name"], "", "obd2-name"),
        ("UDS DBC: Value table entries outside the raw range removed", len(uds_fix), "", "fix / obdb"),
        ("Broadcast DBC: Smallest fix to load in the CSS tools", n["fix"] - len(uds_fix), f"{len(fixed)} DBCs", "fix"),
        ("Transmit list: Request with a long response sent to the ECU that answers", sum(to_ecu.values()),
         f"{cars(to_ecu)} cars", "send_id"),
        ("Transmit list: Request that several ECUs answer sent once", sum(merged.values()), f"{cars(merged)} cars",
         "send_order"),
    ]
    return ["", "## Where we differ from the source (LICENSES/dist-README.md)", "",
            "| Rule | Items | Files / cars | Log level or function |", "|---|---|---|---|"] + \
        [f"| {r} | {i} | {c} | {k} |" for r, i, c, k in rows]


def write_report(selected, index, log, oracle_results, validations, broadcast, lock):
    REPORTS.mkdir(exist_ok=True)
    write_json(REPORTS / "build-log.json", {"log": log, "oracle": oracle_results, "validation": validations})
    lines = ["# Build report", "", f"Vehicles selected: {len(selected)}, published: {len(index)}", ""]
    lines += ["## Vehicles", "", "| Vehicle | Years | OBD2 PIDs | UDS req / signals | UDS modules | CAN DBCs / signals | "
              "Flags |", "|---|---|---|---|---|---|---|"]
    for v in index:
        y = f"{v['years'][0]}-{v['years'][1]}" if v["years"] else ""
        lines.append(f"| {v['make']} {v['model']} | {y} | {'-'.join(map(str, dict.fromkeys(v['obd2_pids'] or [0])))} | {v['uds_requests']} / "
                     f"{v['uds_signals']} | {v.get('uds_modules', 0)} | {v['can_dbcs']} / {v['can_signals']} | {', '.join(v['flags'])} |")
    lines += ["", "## OBDb oracle (captured responses decoded with our UDS DBC)", "",
              "| Vehicle | OBDb repo | Test cases | Values | Pass | Fail | Skipped cases |", "|---|---|---|---|---|---|---|"]
    for k, per in oracle_results.items():
        for repo, r in per.items():
            lines.append(f"| {k} | {repo} | {r['cases']} | {r['values']} | {r['pass']} | {len(r['fail'])} | "
                         f"{r['skipped_cases']} |")
    lines += ["", "## DBC validation", "", "| DBC | Policy | Blocking | lint err | strict | editor | webcan | format | values |",
              "|---|---|---|---|---|---|---|---|---|"]
    for f, v in sorted(validations.items()):
        r = v["results"]
        cell = lambda k: "ok" if r.get(k, {}).get("errors", 0) == 0 else f"{r[k]['errors']} err"  # noqa: E731
        lines.append(f"| {f} | {v['policy']} | {len(v['blocking']) or ''} | {r['lint']['errors']} | {cell('strict')} | "
                     f"{cell('editor')} | {cell('webcan')} | {cell('format')} | {cell('values')} |")
    mod = {k: v for k, v in broadcast.items() if v.get("modified") or v.get("excluded")}
    lines += ["", "## Pass-through DBCs that needed fixes (blocking issues only)", ""]
    for k, v in sorted(mod.items()):
        if v.get("excluded"):
            lines.append(f"- **{k}**: EXCLUDED - {'; '.join(v['reason'])[:300]}")
        else:
            c = Counter(re.sub(r"^[\w.]+\.\w+ dropped.*?:", "signal dropped:", f)[:90] for f in v["fixes"])
            lines.append(f"- **{k}**: " + "; ".join(f"{n}x {m}" if n > 1 else m for m, n in c.most_common(8)))
    named = [e for e in log if e.get("level") == "obd2-name"]
    how = Counter(e["how"] for e in named)
    lines += ["", "## Standard OBD2 data over UDS: signal names (vcdb/obd2.py)", "",
              f"{len(named)} signals: {how['css']} with the name of the CSS Electronics OBD2 DBC, "
              f"{how['prefix'] + how['review']} with prefix + source name.", "",
              "Same bits, scaling and unit, but the description (or the car / ECU) is not approved in catalog/obd2-names.yaml:", "",
              "| Name in the OBD2 DBC | Description in the source | Signals | Named instead |", "|---|---|---|---|"]
    for (css, msg), n in sorted(Counter((e["css"], e["msg"]) for e in named if e["how"] == "review").items()):
        alt = sorted({e["name"] for e in named if e["css"] == css and e["msg"] == msg and e["how"] == "review"})
        lines.append(f"| {css} | {msg} | {n} | {', '.join(alt)} |")
    wrong = [e for e in log if e.get("level") == "obd2-wrong"]
    lines += ["", f"Left out because captured responses show that the source decodes them wrongly ({len(wrong)} signals):", "",
              "| DID | Description in the source | Signals | Why |", "|---|---|---|---|"]
    for (did, desc, why), n in sorted(Counter((e["did"], e["desc"], e["msg"]) for e in wrong).items()):
        lines.append(f"| {did} | {desc} | {n} | {why} |")
    lines += differences(log, broadcast)
    lvl = Counter((e.get("level"), e.get("source", e.get("dbc", "")).split("/")[0]) for e in log)
    lines += ["", "## Log summary (details: build-log.json)", ""]
    for (level, src), n in sorted(lvl.items(), key=lambda x: (str(x[0][0]), str(x[0][1]))):
        lines.append(f"- {level} / {src or '-'}: {n}")
    skips = Counter(e["msg"][:80] for e in log if e.get("level") == "skip")
    lines += ["", "### Most common skip reasons", ""] + [f"- {n}x {m}" for m, n in skips.most_common(12)]
    lines += ["", "## Pinned sources", ""] + [f"- {k} @ {v[:10]}" for k, v in sorted(lock.items())
                                               if not k.startswith("OBDb/") or any(
                                                   k == f"OBDb/{r}" for per in oracle_results.values() for r in per)]
    (REPORTS / "build-report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="all vehicles, not only the pilot list")
    ap.add_argument("--candb", action="store_true", help="also open UDS DBCs in Vector CANdb++ (GUI, slow)")
    a = ap.parse_args(argv)
    return build(a.all, a.candb)


if __name__ == "__main__":
    sys.exit(main())
