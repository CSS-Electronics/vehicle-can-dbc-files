# Vehicle CAN DBC files

DBC files and request lists for 800+ cars. They help users of the
[CANedge](https://www.csselectronics.com/pages/can-bus-hardware-products#can-loggers-canedge) CAN bus data loggers and
[CANsub](https://www.csselectronics.com/pages/can-bus-hardware-products#can-interfaces) CAN bus interfaces from
[CSS Electronics](https://www.csselectronics.com) record data from their car and decode it to physical values, such as
speed, state of charge or tire pressure.

1. **Find your car:** See which data is available for your make, model and year
2. **Record:** Request data with a transmit list, or record the data that the car broadcasts
3. **Decode:** Use the DBC files in e.g. our [MF4 decoders](https://www.csselectronics.com/pages/mdf4-decoders-dbc-mf4-parquet-csv), [webCAN](https://www.csselectronics.com/pages/webcan-can-bus-streaming-software-browser) or [python-can](https://www.csselectronics.com/pages/python-can-usb-serial-api-stream)

| Data | What you get | How to record it |
|---|---|---|
| **UDS** | Car-specific signals: DBC file and request list | Send requests via the OBD2 connector |
| **CAN** | Car-specific signals: DBC file | No requests, may need a [contactless reader](https://www.csselectronics.com/products/contactless-can-bus-reader-adapter) |
| **OBD2** | Supported PIDs per year, for our [OBD2 DBC](https://www.csselectronics.com/pages/obd2-dbc-file) | Send requests via the OBD2 connector |

![CANedge and CANsub](assets/canedge-cansub-can-bus-products.jpg)

## Web app

Use our free [Vehicle DBC lookup](https://www.csselectronics.com/pages/vehicle-dbc-file-lookup) to look up your car, browse its
signals, download the DBC files and create a transmit list for the CANedge or CANsub in your browser. It uses the files in this
repository.

## AI skills

Our CANedge and CANsub AI skills support agentic access to the DBC files and request lists. See e.g. our
[CANedge AI skills](https://www.csselectronics.com/pages/can-bus-data-analysis-ai-llm-claude) and
[CANsub AI CAN bus reverse engineering skills](https://www.csselectronics.com/pages/can-bus-reverse-engineering-ai-llm-claude).

## Use with care

The data comes from community projects and is largely reverse engineered. Signals can be wrong, and may not apply to your
car or model year. Requests are sent to the control units of your car: Start with a few, test them while parked, and
check the decoded values before you rely on them. Use is at your own risk.

## Get the files with Python

`vehicle_dbc.py` downloads from our server. It needs no packages and no other files from this repository:

```bash
python vehicle_dbc.py kia ev6 --year 2023                 # what exists for the car
python vehicle_dbc.py kia ev6 --year 2023 --find speed    # signals about speed
python vehicle_dbc.py kia ev6 --year 2023 --out dbc       # download DBC files and request list
```

Or start at [`dist/index.json`](dist/index.json), which lists all cars. See [`dist/README.md`](dist/README.md) for the
folders, all fields and the DBC layout.

## Create a transmit list

This also creates a CANedge transmit list (here for CAN1). Merge it with your configuration in the configuration editor,
and set the channel to Normal mode and the car's bit rate (typically 500 kbit/s):

```bash
python vehicle_dbc.py kia ev6 --year 2023 --signals "HVBAT_SOC*,HVBAT_SOH" --out dbc --canedge 1
```

The CANedge can hold up to 224 transmit messages, so select the signals you need. See `--help` for all options.

If you request both UDS and OBD2 data, the responses often share a CAN ID (e.g. `7E8`): Use the UDS DBC file together with our
OBD2 DBC. In Python, load each file into its own `cantools` database, since the last file wins in a shared one.

## Extended addressing

Some BMW, MINI and Toyota control units use ISO-TP extended addressing. Their signals are in separate
`*-uds-extaddr*.dbc` files. The CANedge and CANsub request them like all other signals, but our MF4 decoders and webCAN
cannot decode the responses yet. Use Python instead:

- Log files (MF4 or CSV): `python -m vcdb.isotp_decode log.MF4 <car>-uds-extaddr.dbc` (needs `cantools`, `python-can` and `asammdf`)
- Live data: python-can with [can-isotp](https://github.com/pylessard/python-can-isotp)

## Other DBC files

Not looking for car-specific data? See our other DBC files:

- [J1939](https://www.csselectronics.com/products/j1939-dbc-file): Trucks, buses and other heavy-duty vehicles
- [J1939-73](https://www.csselectronics.com/products/j1939-73-dbc-file-diagnostic-messages): J1939 diagnostic messages (DM1 trouble codes)
- [ISOBUS](https://www.csselectronics.com/products/isobus-dbc-file-iso-11783): Tractors and implements (ISO 11783)
- [NMEA 2000](https://www.csselectronics.com/products/nmea-2000-dbc-file-pgn-database): Boats and ships
- [OBD2](https://www.csselectronics.com/pages/obd2-dbc-file): Standard data from most cars
- [CANopen](https://www.csselectronics.com/pages/canopen-dbc-file): Industrial machines and automation

## Contribute

- **Car data:** Add or fix it in the source, e.g. [OBDb](https://github.com/OBDb) (UDS) or [opendbc](https://github.com/commaai/opendbc) (broadcast CAN). All sources: [ATTRIBUTION.md](ATTRIBUTION.md). Our next rebuild includes it
- **Your own DBC files:** Add them in `contrib/`, under MIT, see [contrib/README.md](contrib/README.md)
- **Reverse engineer your car:** Record its CAN data with a [CANsub](https://www.csselectronics.com/pages/can-bus-hardware-products#can-interfaces) and decode it with our [AI CAN bus reverse engineering skills](https://www.csselectronics.com/pages/can-bus-reverse-engineering-ai-llm-claude)
- **How we build the files:** Open an issue or pull request here
- **The web app:** Its code is not in this repository, but feedback is welcome as an issue here

## Licenses

The code is [MIT](LICENSE) licensed. The data keeps the license of its source, see [ATTRIBUTION.md](ATTRIBUTION.md):

| Folder | License | Source |
|---|---|---|
| `dist/cc-by-sa-4.0/` | CC BY-SA 4.0 | OBDb, with additions from ev-obd-pids, MG-EV-OBD-PID and OVMS |
| `dist/mit/` | MIT | opendbc, BogGyver's opendbc fork, model3dbc, OVMS, contributions in `contrib/` |
| `dist/vehicles/`, `dist/*.json` | CC BY-SA 4.0 | Contains OBDb data |

## Rebuild

Requires Python 3.11+, `pyyaml`, `cantools`, `git` and `gh`, plus the DBC checks of CSS Electronics (see `CLAUDE.md`).

```bash
python -m vcdb.fetch --obdb all      # Fetch the pinned sources (--update: Latest commits)
python -m vcdb.build --all           # Build dist/ and reports/build-report.md
```

The build never runs code from the sources. It checks every DBC for errors that would stop our tools or Vector CANdb++
from loading it, and compares decoded values with the responses captured by OBDb.
