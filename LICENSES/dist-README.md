# dist/ - generated files (do not edit by hand)

DBC files and request lists that help [CANedge](https://www.csselectronics.com/pages/can-bus-hardware-products#can-loggers-canedge) and
[CANsub](https://www.csselectronics.com/pages/can-bus-hardware-products#can-interfaces) users record and decode data from their car. See
`../README.md` for an introduction.

Built by `python -m vcdb.build` from the pinned sources in `../sources.lock.json`.

| Folder | Contents | License |
|---|---|---|
| `index.json`, `vehicles/`, `obd2-pids.json` | Vehicle overview: OBD2 PIDs, UDS, CAN DBCs per vehicle | CC BY-SA 4.0 (contains OBDb-derived data) |
| `cc-by-sa-4.0/uds/<vehicle>/` | UDS DBC + `uds-requests.json` built from OBDb (plus Apache-2.0 / MIT sources) | CC BY-SA 4.0, see NOTICE-obdb.md |
| `mit/uds/<vehicle>/` | UDS DBC + requests built only from OVMS or contributions | MIT, see ovms-MIT.txt, contrib-MIT.txt |
| `mit/contrib/` | Broadcast CAN DBCs contributed directly to this repository (`../contrib/`) | MIT, see contrib-MIT.txt |
| `mit/opendbc/`, `mit/opendbc-boggyver/`, `mit/model3dbc/` | Broadcast CAN DBCs, messages and signals as published upstream (minimal fixes only where a file would not load in the CSS tools; listed in `vehicles/*.json` -> `can[].fixes`) | MIT (upstream copyright notices included) |

## Read the data from a script or web page

Every file is static. Three steps, starting from any copy of this folder (local, GitHub or web server):

1. `index.json`: Find the car. `vehicles[]` has `key`, `make`, `model`, `years` ([first, last] or null) and counts: `uds_signals` (car-specific),
   `uds_signals_obd2` (standard OBD2 data over UDS), `can_signals`, and `obd2_pids` ([fewest, most] standard PIDs answered
   in one model year, or null).
   `make_aliases` lists other names for a make (Opel: Vauxhall). Compare names without spaces, hyphens and case.
2. `vehicles/<key>.json`: What exists for it. All file paths in it are relative to this folder.
3. The files it links to: `uds.requests_file`, `uds.dbc_files[].file`, `can[].file`.

`../vehicle_dbc.py` does this with the Python standard library only, and fills in the default values of the request list.

Paths are stable: A car keeps its `key`, and fields are only added. A change that breaks readers gets a new `schema`
number and a new base URL (`data/v2/`). `index.json` -> `release` is the data release (year.month).

## vehicles/<key>.json

| Field | Contents |
|---|---|
| `obd2.supported_pids_by_year` | Standard OBD2 requests each model year answered, e.g. `"010C"` (service 01, PID 0C). `obd2-pids.json` -> `signals` has the signal names in the CSS Electronics OBD2 DBC (`decode_with`), `units` their units, `descriptions` what each standard PID is (also those that no car here answered), and `multi_frame` the PIDs with a long response: They need a flow control frame (`30 00 00 00 00 00 00 00`), and a request to one control unit (e.g. `7E0`) instead of all (`7DF`) |
| `obd2.request_ids_by_year` | CAN ID for those requests: `7DF` (11-bit) and / or `18DB33F1` (29-bit). Empty for old cars recorded on another bus than CAN |
| `uds.dbc_files` | UDS DBC files. `years`: Model years of the file (`null` = all, `<=2017`, `2018+` or `2015-2017`); use the one for your car. `addressing`: `normal`, or `extended` for `*-uds-extaddr*.dbc` (see below) |
| `uds.signals`, `uds.signals_verified` | Car-specific signals, and those from requests that the source does not mark as unverified |
| `uds.signals_obd2` | Standard OBD2 data over UDS, see below |
| `can` | Broadcast CAN DBCs with bus, model years and notes. `excluded: true` = no file, see `reason` |
| `flags` | Known blockers: `can-bus-security` (e.g. SecOC), `flexray` |
| `sources` | Upstream repositories, pinned commit and license |

## uds-requests.json

One entry per request, one per line. Fields with the default value are left out, so readers must fill them in:

| Field | Default | Meaning |
|---|---|---|
| `ecu` | - | Message name in the DBC |
| `tx_id`, `rx_id` | - | Request and response CAN ID, hex. 3 digits = 11-bit, 8 digits = 29-bit |
| `service`, `did` | - | Hex, e.g. `22` + `0101` |
| `response_length` | - | Bytes of the reassembled response, including service and DID |
| `fc_required` | `false` | The response is ISO-TP multi-frame: Send a Flow Control frame (`30 00 00 ...`) to `tx_id` shortly after the request. With `tx_id` `7DF` or `18DB33F1` (all control units), send the request and the Flow Control frame to the one that answers instead: `7E5` for `rx_id` `7ED`, `18DAxxF1` for `18DAF1xx` |
| `session` | `null` | Send DiagnosticSessionControl (`10 <session>`) before the request |
| `suggested_period_s` | `null` | Polling period suggested by the source |
| `years` | `null` | Model years the request applies to (`null` = all) |
| `unverified` | `false` | The source has not confirmed this request for this car. It may get no answer, or decode wrongly |
| `unverified_years` | `null` | As `unverified`, for these model years only |
| `confirmed_years` | `[]` | Model years with a captured response in the source's test data |
| `obd2` | `false` | Standard OBD2 data over UDS, see below |
| `addressing` | `normal` | `extended` = ISO-TP extended addressing, see below |
| `tx_ext_addr`, `rx_ext_addr` | `null` | Address byte of the frames you send / receive (extended addressing only) |
| `source`, `source_ref` | -, `null` | Source of the request. `source_ref` is left out for OBDb |
| `signals[]` | - | `name` (as in the DBC), `unit`, `description`, `group` (empty by default). With several DBC files for the same addressing, `dbc_files` names the one(s) holding the signal. `source_name` is the name in the source, when ours differs. `source` is set when the signal comes from another source than the request |

Year filters (`years`, `unverified_years`) hold `{"from": a, "to": b}`, only one of the two, or `{"years": [...]}`.
When `from` is larger than `to`, the filter wraps: Up to `to`, and from `from` on.

### Source of each DBC

Every DBC has the database attributes `DatabaseCompiler` (CSS Electronics) and `DatabaseSource` (links to the upstream
repositories). The database comment also gives the license of each source.

### UDS DBC layout

The UDS DBCs use the ISO-TP layout of the CSS Electronics MF4 decoders and webCAN (TransportProtocolType ISOTP):
byte 0 = response service, then the DID, then data.

Signal min/max cover the full raw range, except values the source marks as "no value" (e.g. a tire sensor reporting -50 °C).
The CSS MF4 decoders write those as NULL.

CAN IDs `7E8` - `7EF` and `18DAF1xx` carry both standard OBD2 and UDS responses. Their messages are named `UDS_...`: They
hold UDS data only. Decode standard OBD2 (service 01) with the CSS Electronics OBD2 DBC. Both DBC files can be loaded
together in the CSS MF4 decoders.

### Standard OBD2 data over UDS

Some cars also answer standard OBD2 data over UDS: Service 22 with DID `F4xx` is OBD2 PID `xx` (`F6xx`: Monitors, `F8xx`:
Vehicle information). These requests have `"obd2": true`, a note in the DBC comment, and signal names that start with the
request: `S22F4PID0C_...` for `22 F40C`. The full name of the CSS Electronics OBD2 DBC (`S22F4PID0C_EngineRPM`) is only used
when request, bits, scaling, unit and the reviewed meaning are the same. All others keep the name of the source after the
prefix, so check their description. A few manufacturers use such a DID for something else: Those are normal car-specific signals.
Signals that the source decodes wrongly according to its own captured responses are left out (see `catalog/obd2-names.yaml`).

**Extended addressing** (BMW, MINI, some Toyota ECUs): Every CAN frame starts with an address byte. The CANedge and
CANsub can send these requests, but the CSS MF4 decoders and webCAN cannot reassemble the responses yet. Use
python-can + can-isotp with `AddressingMode.Extended_11bits` (29-bit IDs: `Extended_29bits`), `txid` = `tx_id`, `rxid` =
`rx_id`, `target_address` = `tx_ext_addr` and `source_address` = `rx_ext_addr`. For log files (MF4 or CSV), run
`python -m vcdb.isotp_decode log.MF4 <vehicle>-uds-extaddr.dbc`.

## Where we differ from the source

The data stays as the sources publish it, except for these rules. `reports/build-report.md` counts what each one changes in every build.

- **Left out:** Requests and signals we cannot convert, and standard OBD2 requests (service 01): Use the CSS Electronics OBD2 DBC for those
- **Left out:** A signal with the same bits as a signal of another source for the same request (one is kept)
- **Left out:** Standard OBD2 data over UDS that the source decodes wrongly according to its own captured responses (`catalog/obd2-names.yaml`)
- **Renamed:** Standard OBD2 data over UDS, see above. `source_name` keeps the name of the source
- **UDS DBC:** Value table entries outside the raw range of the signal are removed
- **Broadcast DBC:** The smallest fix where a file would not load in the CSS tools, listed in `vehicles/*.json` -> `can[].fixes`
- **Transmit list (our tools):** A request to all control units (`7DF`, `18DB33F1`) with a long response goes to the one that answers (`7ED` -> `7E5`), as its Flow Control frame must
- **Transmit list (our tools):** A request that several control units answer is sent once, with a Flow Control frame or session if any of them needs one
- **Transmit list (our tools):** Standard OBD2 PIDs with a long response go to the engine: `7E0`, or `18DA10F1` on 29-bit
