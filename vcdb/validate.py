"""DBC validation = the canedge-ai-skills `canedge-dbc` linter + the dbc-files repo `check_dbc.py` checks.

Two policies:
- own DBCs (the UDS DBCs we generate): every check must pass (dbc-checks `RESULT: PASS`).
- pass-through DBCs (opendbc, model3dbc): only BLOCKING findings count, i.e. what stops the CSS MF4 decoders,
  our DBC editor or webCAN from loading/decoding the file: lint errors, editor/webCAN parser failures. The lint errors include what
  stops Vector CANdb++ from opening the file (dbc_syntax.py: section order, grammar, dangling references).
  Cosmetic findings (format: LF line endings / style; values: CSS value-table style; editor issues/round trip)
  are recorded as warnings only.
"""
from __future__ import annotations

import importlib.util
import sys
from functools import lru_cache
from pathlib import Path

from . import dbcfix
from .common import ROOT

CHECK_DBC = ROOT.parent / "dbc-files" / "tools" / "check_dbc.py"


@lru_cache(maxsize=1)
def check_module():
    spec = importlib.util.spec_from_file_location("css_check_dbc", CHECK_DBC)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(CHECK_DBC.parent))
    spec.loader.exec_module(mod)
    return mod


def run_checks(path: Path, candb: bool = False) -> dict:
    cm = check_module()
    out = {}
    checks = [("format", lambda: cm.check_format(path)), ("strict", lambda: cm.check_strict(path)),
              ("values", lambda: cm.check_values(path)), ("editor", lambda: cm.check_editor(path, None)),
              ("webcan", lambda: cm.check_webcan(path, None))]
    if candb:
        checks.append(("candb", lambda: cm.check_candb(path, 10 + int(10 * path.stat().st_size / 1e6))))
    for name, fn in checks:
        try:
            e, w, s = fn()
        except Exception as ex:  # noqa: BLE001
            e, w, s = [f"{type(ex).__name__}: {ex}"], [], "failed"
        out[name] = {"errors": [str(x)[:300] for x in e], "warnings": [str(x)[:300] for x in w], "summary": s}
    rep = dbcfix.lint(path)
    out["lint"] = {"errors": [i["text"][:300] for i in dbcfix.errors(rep)],
                   "warnings": [f"{k}: {v}" for k, v in rep.get("by_check", {}).items() if k.startswith("warning")],
                   "summary": rep.get("counts")}
    return out


def blocking(res: dict, own: bool) -> list[str]:
    if own:
        return [f"{k}: {e}" for k, v in res.items() for e in v["errors"]]
    out = [f"lint: {e}" for e in res["lint"]["errors"]]
    if res["webcan"]["summary"] == "failed":
        out += [f"webcan: {e}" for e in res["webcan"]["errors"]]
    if res["editor"]["summary"] == "failed":
        out += [f"editor: {e}" for e in res["editor"]["errors"]]
    if res.get("candb", {}).get("errors"):
        out += [f"candb: {e}" for e in res["candb"]["errors"]]
    return out


def cosmetic(res: dict, own: bool) -> list[str]:
    blk = set(blocking(res, own))
    out = []
    for k, v in res.items():
        out += [f"{k}: {e}" for e in v["errors"] if f"{k}: {e}" not in blk]
        out += [f"{k}: {w}" for w in v["warnings"]]
    return out
