"""The lean JSON format of dist/: how files are written, and how readers get the full request objects back.

Default and empty values are left out of uds-requests.json. Values that follow from the IDs (id_format, isotp) are not
stored either. Every reader goes through load_requests() / expand(), which puts them back. The defaults are in vehicle_dbc.py
(the script for users) and part of the published format (documented in dist/README.md): changing one is a breaking change.
"""
from __future__ import annotations

import json
from pathlib import Path

from vehicle_dbc import REQUEST_DEFAULTS, SIGNAL_DEFAULTS, expand


def _lean(obj: dict, defaults: dict) -> dict:
    return {k: v for k, v in obj.items() if k not in defaults or v not in (defaults[k], None)}


def compact(request: dict) -> dict:
    r = _lean(request, REQUEST_DEFAULTS)
    if r["source"] == "obdb":  # repo = header `sources`, command = tx_id / rx_id / service / did
        r.pop("source_ref", None)
    r["signals"] = [_lean(s, SIGNAL_DEFAULTS) for s in request["signals"]]
    return r


def load_requests(path: Path) -> dict:
    """uds-requests.json (or a module JSON) with every request expanded."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["requests"] = [expand(r) for r in doc["requests"]]
    return doc


def dumps(data: dict, split: tuple[str, ...] = ()) -> str:
    """Minified JSON with one top-level key per line, and one item per line for the keys in `split`, so that
    `git diff dist/` shows the request or car that changed."""
    def mini(v) -> str:
        return json.dumps(v, ensure_ascii=False, separators=(",", ":"))

    def value(k, v) -> str:
        if k not in split or not v:
            return mini(v)
        if isinstance(v, dict):
            return "{\n" + ",\n".join(f"{mini(a)}:{mini(b)}" for a, b in v.items()) + "\n}"
        return "[\n" + ",\n".join(mini(x) for x in v) + "\n]"
    return "{\n" + ",\n".join(f"{mini(k)}:{value(k, v)}" for k, v in data.items()) + "\n}\n"


def write_dist(path: Path, data: dict, split: tuple[str, ...] = ()) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dumps(data, split), encoding="utf-8", newline="\n")
