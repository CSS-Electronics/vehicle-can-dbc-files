"""Decode UDS responses in a raw CAN log (MF4 or CSV) with one of our UDS DBCs, incl. ISO-TP extended addressing.

    python -m vcdb.isotp_decode log.MF4 dist/cc-by-sa-4.0/uds/bmw-i3/bmw-i3-uds-extaddr.dbc [-o decoded.csv]

For logs that CSS MF4 decoders / webCAN cannot decode yet: responses that use ISO-TP extended addressing (an
address byte first in every CAN frame, e.g. BMW 0x6F1 / 0x6xx). Messages with the DBC attribute IsoTpAddressing =
Extended have their first byte (IsoTpRxAddress) checked and removed before reassembly; other messages are
reassembled with normal addressing. Each complete payload (byte 0 = service, then DID, data) is decoded with cantools.

Input MF4: CANedge log file, read with python-can (pip install python-can asammdf).
Input CSV: CANedge mdf2csv / CANsub (webCAN) export with a header row containing (case-insensitive) a timestamp
column (TimestampEpoch / Timestamp), ID and DataBytes (hex). Semicolon or comma separated.
Output CSV: timestamp, message, rx_id, service, did, signal, value, unit (one row per decoded signal).

Live use instead (CANsub / python-can): can-isotp with the settings in uds-requests.json requests[].isotp.
"""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

import cantools


def stream_config(db) -> dict[int, int | None]:
    """{response CAN ID: rx address byte (None = normal addressing)} for every message in the DBC."""
    out = {}
    for m in db.messages:
        attrs = getattr(m.dbc, "attributes", {}) if m.dbc else {}
        mode = attrs.get("IsoTpAddressing")
        extended = mode is not None and (mode.value in (1, "Extended"))
        out[m.frame_id] = int(attrs["IsoTpRxAddress"].value) if extended and "IsoTpRxAddress" in attrs else None
    return out


class Reassembler:
    """ISO-TP receive side for one CAN ID (classic CAN frames). Returns complete payloads."""

    def __init__(self):
        self.buf, self.total, self.sn = b"", None, 0

    def feed(self, d: bytes) -> bytes | None:
        if not d:
            return None
        pci = d[0] >> 4
        if pci == 0:  # single frame
            ln = d[0] & 0x0F
            self.total = None
            return d[1:1 + ln] if ln else None
        if pci == 1:  # first frame
            self.total = ((d[0] & 0x0F) << 8) | d[1]
            self.buf, self.sn = d[2:], 1
            return None
        if pci == 2 and self.total is not None:  # consecutive frame
            if (d[0] & 0x0F) != self.sn % 16:
                self.total = None  # sequence error: drop the message
                return None
            self.sn += 1
            self.buf += d[1:]
            if len(self.buf) >= self.total:
                out, self.total = self.buf[:self.total], None
                return out
        return None  # flow control or out of sequence


def read_csv(path: Path):
    with path.open(newline="", encoding="utf-8-sig") as f:
        sample = f.read(4096)
        f.seek(0)
        rd = csv.reader(f, delimiter=";" if sample.count(";") > sample.count(",") else ",")
        head = [h.strip().lower() for h in next(rd)]

        def col(*names):
            for n in names:
                if n in head:
                    return head.index(n)
            raise SystemExit(f"{path}: no column {' / '.join(names)} in header {head}")
        ts, cid, data = col("timestampepoch", "timestamp", "time"), col("id"), col("databytes", "data")
        for row in rd:
            if len(row) <= max(ts, cid, data):
                continue
            try:
                yield row[ts], int(row[cid], 16), bytes.fromhex(row[data].replace(" ", ""))
            except ValueError:
                continue


def read_mf4(path: Path):
    try:
        import can
        reader = can.MF4Reader(path)
    except (ImportError, NotImplementedError):
        raise SystemExit("MF4 files need python-can and asammdf: pip install python-can asammdf") from None
    with reader:
        for m in reader:
            if not (m.is_error_frame or m.is_remote_frame):
                yield f"{m.timestamp:.6f}", m.arbitration_id, bytes(m.data)


def decode(log: Path, dbc: Path):
    db = cantools.database.load_file(str(dbc), strict=False)
    cfg = stream_config(db)
    streams = {i: Reassembler() for i in cfg}
    for ts, can_id, data in (read_mf4 if log.suffix.lower() == ".mf4" else read_csv)(log):
        can_id &= 0x1FFFFFFF
        key = can_id if can_id in cfg else can_id | 0x80000000
        if key not in cfg:
            continue
        addr = cfg[key]
        if addr is not None:
            if not data or data[0] != addr:
                continue
            data = data[1:]
        payload = streams[key].feed(data)
        if payload is None:
            continue
        msg = db.get_message_by_frame_id(key)
        try:
            vals = msg.decode(payload.ljust(msg.length, b"\x00"), decode_choices=True, allow_truncated=True,
                              allow_excess=True)
        except Exception:  # noqa: BLE001 - unknown DID / service: not in this DBC
            continue
        svc = payload[0]
        did = payload[1:3].hex().upper() if svc == 0x62 else payload[1:2].hex().upper()
        units = {s.name: s.unit or "" for s in msg.signals}
        for name, v in vals.items():
            if name in ("S", "R", "R21"):
                continue
            yield ts, msg.name, f"{key & 0x1FFFFFFF:X}", f"{svc:02X}", did, name, v, units.get(name, "")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("log", type=Path, help="raw CAN log: CANedge MF4, or CSV (CANedge mdf2csv / CANsub export)")
    ap.add_argument("dbc", type=Path, help="UDS DBC from dist/ (e.g. *-uds-extaddr.dbc)")
    ap.add_argument("-o", "--output", type=Path, help="output CSV (default: <log>-decoded.csv)")
    a = ap.parse_args(argv)
    out = a.output or a.log.with_name(a.log.stem + "-decoded.csv")
    n, sigs = 0, set()
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["timestamp", "message", "rx_id", "service", "did", "signal", "value", "unit"])
        for row in decode(a.log, a.dbc):
            w.writerow(row)
            n += 1
            sigs.add(row[5])
    print(f"{out}: {n} values, {len(sigs)} signals")
    return 0


if __name__ == "__main__":
    sys.exit(main())
