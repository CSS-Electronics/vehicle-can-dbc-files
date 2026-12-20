# Contribute your own DBC files

Share DBC files for a car here, e.g. from your own reverse engineering (see our [AI CAN bus reverse engineering skills](https://www.csselectronics.com/pages/can-bus-reverse-engineering-ai-llm-claude)). You publish them under the MIT license. With our
next data release, they appear in `dist/` and in the [Vehicle DBC lookup](https://www.csselectronics.com/pages/vehicle-dbc-file-lookup):
Broadcast DBCs in `dist/mit/contrib/`, UDS data in the car's UDS DBC.

1. **Fork** this repository and add a folder `contrib/<car key>/` (see below)
2. **Check** it: `pip install cantools pyyaml`, then `python -m vcdb.contrib contrib/<car key>`
3. **Open a pull request.** The same check runs on GitHub. We review and merge it by hand

Only share files you made yourself, or that you may share under MIT. Never copy files from GPL projects or projects without a license.

## Folder

The folder name is the car key: Make and model in lower case, with `-` instead of spaces, e.g. `hyundai-i10` or `kia-ev6`.
Use the key the car already has in [`dist/index.json`](../dist/index.json). File names start with the key.

```
contrib/hyundai-i10/
  vehicle.yaml
  hyundai-i10-can.dbc      broadcast DBC
  hyundai-i10-uds.dbc      UDS DBC (optional)
```

## vehicle.yaml

```yaml
make: Hyundai
model: i10
contributors: [your-github-user]       # names or GitHub users
can:                                   # broadcast DBC files (optional)
  - file: hyundai-i10-can.dbc
    bus: pt                            # pt (powertrain), body, chassis, adas, radar or vehicle (default)
    years: [2019, 2021]                # optional: Model years you tested it on
    note: Engine data on the OBD2 connector
uds:                                   # one UDS DBC (optional)
  file: hyundai-i10-uds.dbc
  years: [2019, 2021]                  # optional
  request_ids: {"7BB": "79B"}          # response ID: request ID. Not needed for 7E8-7EF and 18DAF1xx
  sessions: {"7BB": "03"}              # optional: Diagnostic session to enter first
```

## Broadcast DBC

Any valid DBC file. Message names must not start with `OBD_`.

## UDS DBC

Use the ISO-TP layout of our own UDS DBCs, see the template in [`_example-uds/`](_example-uds/). One message per response
CAN ID, holding the reassembled response:

- `S`: Multiplexer, byte 0 = response service: `0x62` (`m98M`) for service 22
- `R`: Multiplexer of the DID, bytes 1-2, multiplexed by `S` (`SG_MUL_VAL_ ... R S 98-98;`)
- Signals: Multiplexed by `R` with the DID, e.g. `m257` for DID `0101`. Byte 3 is the first data byte (start bit 31 in Motorola byte order)

We build the request list and transmit lists from this file. UDS data for a car that already has UDS data is merged into
its UDS DBC; where both define the same bits, the existing source wins.
