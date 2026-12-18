# Curated request definitions

Hand-extracted UDS (service 0x22) and service 0x21 requests from sources that define them in code rather than in
data files. Loaded by `vcdb/adapters/curated.py` (`load_dir(source, log)`, `vehicles(source)`).

- `ovms/`: [OVMS v3](https://github.com/openvehicles/Open-Vehicle-Monitoring-System-3) vehicle modules (MIT), poll
  tables and `IncomingPollReply` decoders, extracted once at the commit in each file. Only linear decodes are
  included. GPL-derived modules (BMW i3 / MINI SE) are excluded.

## Format

One file per vehicle, `<source>/<vehicle-key>.yaml`:

```yaml
source: ovms
repo: openvehicles/Open-Vehicle-Monitoring-System-3
commit: <full sha>
license: MIT
vehicle: {key: jaguar-i-pace, make: Jaguar, model: I-Pace, years: [2018, 2024]}  # years optional
requests:
  - ecu: BECM
    tx_id: 0x7E4
    rx_id: 0x7EC
    extended_id: false          # 29-bit CAN IDs
    tx_ext_addr: null           # ISO-TP extended addressing bytes, else null
    rx_ext_addr: null
    service: 0x22               # or 0x21
    did: 0x4910
    years: {from: 2022}         # optional, model years this request applies to
    source_ref: vehicle/OVMS.V3/components/.../file.cpp#L40
    note: "..."                 # optional, documentation only
    signals:
      - {name: HVBAT_SOC, start_byte: 0, start_bit: 7, length: 16, byte_order: big_endian, signed: false,
         scale: 0.01, offset: 0, unit: "%", description: "HV battery state of charge", choices: {0: "Off"}}
```

`start_byte` is the byte offset in the payload after the response service + DID echo. `start_bit` is the bit in that
byte (7 = MSB) holding the value's MSB (big endian) or LSB (little endian). `choices` is optional.
