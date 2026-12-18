# Attribution: OBDb

The UDS DBC files and `uds-requests.json` files in this folder (`cc-by-sa-4.0/`), plus the vehicle metadata in
`../vehicles/` and `../index.json` (supported OBD2 PIDs, UDS request lists), are adapted from the OBDb.

- Source: Vehicle signal definitions from the OBDb (https://github.com/OBDb), by OBDb contributors, licensed under
  CC BY-SA 4.0 (https://creativecommons.org/licenses/by-sa/4.0/).
- Changes: The OBDb signalset JSON (signalsets/v3) was converted into DBC files (extended multiplexing on
  service + DID, ISO-TP payload layout for the CSS Electronics MF4 decoders and webCAN) and a request list.
  Signal names lose the model prefix, units are abbreviated, ranges are the full raw range minus OBDb's
  null bounds. Where OBDb decodes a request differently per model year, there is one DBC per model-year band.
  Requests with extended addressing are in separate `*-uds-extaddr*.dbc` files. Each file lists the exact OBDb repositories and commits it was built from.
- License: These adapted files are licensed under CC BY-SA 4.0 (see CC-BY-SA-4.0.txt). If you share modified
  versions, keep this attribution and license them under CC BY-SA 4.0 as well.

Where a UDS DBC in this folder also contains signals from Apache-2.0 sources (ABRP ev-obd-pids,
MG-EV-OBD-PID) or from OVMS (MIT), those parts are used under the Apache License 2.0 (see `NOTICE-apache-sources.md`) and
the MIT License (see `ovms-MIT.txt`). `uds-requests.json` -> `source` names the source of each request, and of signals merged into it from another source.
