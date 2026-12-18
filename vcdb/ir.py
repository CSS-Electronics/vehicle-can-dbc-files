"""Intermediate representation shared by all adapters and emitters.

UDS layout convention (same as the CSS EV data pack UDS DBCs v2.4+ and the OBD2 DBC ISO-TP version): The CSS MF4
decoders and webCAN strip the ISO-TP header and reassemble the payload, so in the DBC message:
    byte 0      = response service (0x62 for request 0x22, 0x61 for request 0x21)
    byte 1..2   = echoed DID (service 0x22) / byte 1 = echoed local ID (service 0x21)
    byte 3..    = data ("payload")
Signal.start is a DBC start bit RELATIVE to the payload (payload byte 0 = bits 0-7); emitters add the echo length.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

# response payload offset (bytes) per request service
ECHO_LEN = {0x22: 3, 0x21: 2}


@dataclass
class Signal:
    name: str                    # DBC-safe name
    start: int                   # DBC start bit relative to payload (Motorola: MSB position, Intel: LSB position)
    length: int
    byte_order: str              # "big_endian" | "little_endian"
    signed: bool = False
    scale: float = 1.0
    offset: float = 0.0
    unit: str = ""
    choices: dict[int, str] = field(default_factory=dict)
    comment: str = ""
    source_id: str = ""          # identifier in the source (e.g. OBDb signal id)
    group: str = ""              # e.g. OBDb path ("Battery", "Movement")
    null_min: Optional[float] = None  # physical value <= null_min means "no value" (OBDb nullmin)
    null_max: Optional[float] = None  # physical value >= null_max means "no value" (OBDb nullmax)
    source_name: str = ""        # name in the source, when obd2.py gave the signal another one
    source: str = ""             # set by merge_requests: a merged request can hold signals from several sources

    def payload_bits(self) -> set[int]:
        """Bits occupied, as (byte*8 + bit-in-byte with bit 0 = LSB) relative to payload."""
        bits = set()
        if self.byte_order == "little_endian":
            for i in range(self.length):
                bits.add(self.start + i)
        else:
            pos = self.start
            for _ in range(self.length):
                bits.add(pos)
                pos = pos - 1 if pos % 8 else pos + 15
        return bits

    def end_byte(self) -> int:
        """Last payload byte index used (0-based)."""
        return max(self.payload_bits()) // 8


@dataclass
class UdsRequest:
    ecu: str                     # message name stem, e.g. "Battery"
    tx_id: int                   # request CAN ID
    rx_id: int                   # response CAN ID
    extended: bool               # 29-bit IDs
    service: int                 # 0x22 or 0x21
    did: int                     # DID (0x22) or local ID (0x21)
    signals: list[Signal] = field(default_factory=list)
    years: Optional[dict] = None         # {"from":..,"to":..,"years":[..]} or None = all years
    unverified_years: Optional[dict] = None  # OBDb dbgfilter: years where the request is not confirmed
    unverified: bool = False             # OBDb dbg: whole request unconfirmed
    session: Optional[str] = None        # diagnostic session to enter first (hex), e.g. "03"
    period_s: Optional[float] = None     # suggested polling period
    source: str = ""
    source_ref: str = ""                 # e.g. command id in source
    obd2: bool = False                   # standard OBD2 data over UDS, set by obd2.py
    # ISO-TP extended addressing (ISO 15765-2): every CAN frame starts with an address byte. BMW: requests on 6F1
    # carry the ECU address (e.g. 0x07), responses on 0x600+addr carry the tester address 0xF1. Toyota: 750 / 758,
    # both carry the ECU sub-address. None = normal addressing.
    tx_ext_addr: Optional[int] = None
    rx_ext_addr: Optional[int] = None

    @property
    def ext_addr(self) -> bool:
        return self.tx_ext_addr is not None

    @property
    def echo_len(self) -> int:
        return ECHO_LEN[self.service]

    def response_len(self) -> int:
        """Bytes of the reassembled response payload incl. service + DID echo."""
        if not self.signals:
            return self.echo_len
        return self.echo_len + 1 + max(s.end_byte() for s in self.signals)

    @property
    def fc_required(self) -> bool:
        """ISO-TP: a response > 7 bytes (> 6 with extended addressing) is multi-frame, so the CANedge must send a
        Flow Control frame."""
        return self.response_len() > (6 if self.ext_addr else 7)


@dataclass
class BroadcastDbc:
    file: str                    # path relative to dist/
    source: str
    upstream_path: str
    role: str                    # pt | radar | adas | party | body | ...
    license: str
    notes: list[str] = field(default_factory=list)


@dataclass
class VehicleData:
    key: str
    make: str
    model: str
    years: set[int] = field(default_factory=set)
    sources: dict[str, list[str]] = field(default_factory=dict)  # source -> source ids
    requests: list[UdsRequest] = field(default_factory=list)
    supported_pids: dict[int, dict[str, list[str]]] = field(default_factory=dict)  # year -> ecu -> ["010C", ...]
    broadcast: list[dict] = field(default_factory=list)  # {dbc, platform, years, variant, notes}
    flags: list[str] = field(default_factory=list)       # e.g. "can-bus-security (opendbc)"
    notes: list[str] = field(default_factory=list)


def year_set(y: Optional[dict], universe: set[int]) -> set[int]:
    """Model years a filter covers within `universe`. OBDb semantics: `years` list OR range; from > to = wrap-around
    (<= to OR >= from); a missing filter = all years."""
    if not y:
        return set(universe)
    out = set(y.get("years") or ())
    f, t = y.get("from"), y.get("to")
    for yr in universe:
        if f is not None and t is not None:
            if (f <= yr <= t) if f <= t else (yr <= t or yr >= f):
                out.add(yr)
        elif f is not None and yr >= f:
            out.add(yr)
        elif t is not None and yr <= t:
            out.add(yr)
    return out & set(universe)


def years_union(a: Optional[dict], b: Optional[dict], universe: set[int]) -> Optional[dict]:
    if a is None or b is None:
        return None
    if a == b:
        return a
    u = year_set(a, universe) | year_set(b, universe)
    return None if u >= set(universe) else {"years": sorted(u)}
