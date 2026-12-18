"""Shared paths and config loading."""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "vendor"
DIST = ROOT / "dist"
REPORTS = ROOT / "reports"
LOCK_FILE = ROOT / "sources.lock.json"


def load_yaml(path: Path):
    """safe_load with the C parser, when PyYAML has it: the test captures are 188,000 YAML files."""
    return yaml.load(path.read_text(encoding="utf-8"), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))


def load_sources() -> dict:
    return yaml.safe_load((ROOT / "sources.yaml").read_text(encoding="utf-8"))["sources"]


def load_release() -> str:
    return yaml.safe_load((ROOT / "sources.yaml").read_text(encoding="utf-8"))["release"]


def load_catalog() -> dict:
    return yaml.safe_load((ROOT / "catalog" / "vehicles.yaml").read_text(encoding="utf-8"))


def load_lock() -> dict:
    if LOCK_FILE.exists():
        return json.loads(LOCK_FILE.read_text(encoding="utf-8"))
    return {}


def save_lock(lock: dict) -> None:
    LOCK_FILE.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def vendor_dir(owner_repo: str) -> Path:
    return VENDOR / owner_repo.replace("/", "__")


def slug(text: str) -> str:
    # transliterate first: "Škoda Octavia" (opendbc) must match OBDb's "Skoda-Octavia"
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    s = text.lower().replace("&", "and").replace("+", "plus").replace(".", "")
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")


def write_json(path: Path, data) -> None:
    """Indented JSON for reports/. Files in dist/ use format.write_dist."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
