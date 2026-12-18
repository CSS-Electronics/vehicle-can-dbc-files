"""DBC-safe naming, units and value-table labels."""
from __future__ import annotations

import hashlib
import re
import unicodedata

MAX_NAME = 32

UNITS = {
    "volts": "V", "millivolts": "mV", "celsius": "degC", "fahrenheit": "degF", "percent": "%",
    "amps": "A", "milliamps": "mA", "kilometersPerHour": "km/h", "milesPerHour": "mph",
    "kilowattHours": "kWh", "kilopascal": "kPa", "rpm": "rpm", "kilometers": "km", "miles": "mi",
    "meters": "m", "millimeters": "mm", "degrees": "deg", "radians": "rad", "seconds": "s",
    "milliseconds": "ms", "minutes": "min", "hours": "h", "newtonMeters": "Nm", "bars": "bar",
    "psi": "psi", "ampereHours": "Ah", "watts": "W", "kilowatts": "kW", "gramsPerSecond": "g/s",
    "metersPerSecondSquared": "m/s^2", "metersPerSecond": "m/s", "liters": "L", "kiloohms": "kOhm",
    "ohms": "Ohm", "milliohms": "mOhm", "gravity": "g", "kilogramsPerHour": "kg/h", "hertz": "Hz",
    "gramsPerLiter": "g/L", "litersPerHour": "L/h", "kilowattHoursPer100Kilometers": "kWh/100km",
    "kilowattHoursPer100Miles": "kWh/100mi", "milligramsPerStroke": "mg/str",
    "scalar": "", "unknown": "", "hex": "", "noyes": "", "yesno": "", "offon": "", "onoff": "",
}

# OBDb boolean-ish units -> value tables (raw value keys)
BOOL_TABLES = {
    "noyes": {0: "No", 1: "Yes"},
    "yesno": {0: "Yes", 1: "No"},
    "offon": {0: "Off", 1: "On"},
    "onoff": {0: "On", 1: "Off"},
}


def ascii_text(text: str) -> str:
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", t).strip()


def comment_text(text: str) -> str:
    return ascii_text(text).replace('"', "'").replace("\\", "/")


def unit_text(unit: str) -> str:
    if unit in UNITS:
        return UNITS[unit]
    return comment_text(unit)[:16]


def dbc_name(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_]+", "_", ascii_text(text)).strip("_")
    s = re.sub(r"_+", "_", s)
    if not s or not re.match(r"[A-Za-z_]", s[0]):
        s = "S_" + s
    return s


def shorten(name: str, used: set[str]) -> str:
    """Cap at 32 chars and make unique within `used` (case-insensitive); adds a short hash on collision."""
    base = name
    if len(name) > MAX_NAME:
        name = name[:MAX_NAME].rstrip("_")
    if name.lower() in used:
        h = hashlib.sha1(base.encode()).hexdigest()[:4]
        name = name[: MAX_NAME - 5].rstrip("_") + "_" + h
        n = 2
        while name.lower() in used:
            name = name[: MAX_NAME - 7] + f"_{h}{n}"
            n += 1
    used.add(name.lower())
    return name


def value_label(text: str) -> str | None:
    t = comment_text(text).replace(";", ",")
    if not t or re.match(r"(?i)(sae )?(reserved|not defined|undefined|not used)\b", t):
        return None
    if re.fullmatch(r"(?i)not available|n/?a", t):
        return "N/A"
    return t[:16].strip()


def value_table(items: dict[int, str]) -> dict[int, str]:
    out: dict[int, str] = {}
    seen: set[str] = set()
    for k in sorted(items):
        lab = value_label(items[k])
        if lab is None:
            continue
        if lab.lower() in seen:
            lab = (lab[:12] + f" {k}")[:16]
        if lab.lower() in seen:
            continue
        seen.add(lab.lower())
        out[k] = lab
    return out
