# vehicle-can-dbc-files

Curated per-vehicle data (OBD2 PID support, UDS DBC + request lists, broadcast CAN DBCs) built from open-source
projects. Public repo; code MIT, `dist/` data keeps the source license. User docs: README.md.

## Commands

```bash
python -m vcdb.fetch [--update] [--obdb all]   # pinned sources -> vendor/ (gitignored)
python -m vcdb.build [--all] [--candb]          # -> dist/, reports/build-report.md, reports/build-log.json
python -m vcdb.crosscheck [--evpack <dir>]      # -> reports/crosscheck.md (local only, gitignored)
python vehicle_dbc.py <make model> [--year ...] [--find ...] [--out ...] [--canedge 1]  # the script for users
python -m vcdb.transmit <vehicle> [--signals ...] [--year ...] [--addressing ...] [--cansub]
python -m vcdb.modules [vehicle] [--part ...]   # PSA ECU modules of a car, part number lookup
python -m vcdb.isotp_decode <log.MF4|csv> <uds.dbc>  # decode a log incl. ISO-TP extended addressing
python -m vcdb.contrib [folders] [--selftest]   # check contributions (also on GitHub: .github/workflows/contrib.yml)
```

`--candb` opens CANdb++ (GUI) and closes running instances: ask first. Not needed for a normal build: `dbc_syntax.py` in the
canedge-dbc skill checks the same rules without it.

## Layout

- `curated/<source>/*.yaml`: hand extractions from sources whose data lives in code (OVMS); each request has a
  source_ref to the upstream line at the pinned commit. Re-check against upstream when bumping that pin.
- `contrib/<car key>/`: DBC files contributed directly (MIT), format in `contrib/README.md`, read by
  `vcdb/adapters/contrib.py`. `_` folders are templates: checked, never built. `--selftest` reads our own UDS DBCs with the
  same reader, so the documented layout stays ours.
- `sources.yaml` (hand-edited), `sources.lock.json` (pins, written by fetch), `catalog/vehicles.yaml` (keys, aliases, pilot list)
- `vcdb/adapters/*` -> IR (`vcdb/ir.py`) -> `emit_dbc.py` / `emit_requests.py`; `build.py` orchestrates
- `oracle.py`: decodes OBDb's captured test responses with our UDS DBC, must stay at 0 fails
- `dbcfix.py`: lint-driven minimal fixes for pass-through broadcast DBCs; `validate.py`: dbc_lint + check_dbc
- `obd2.py`: names and marks standard OBD2 data over UDS (22 F4xx). Full OBD2 DBC names only for descriptions reviewed in
  `catalog/obd2-names.yaml`: never add one because bits and scaling match, check what the source measures. After `fetch --update`, review the new
  descriptions in `reports/build-report.md`. The file also lists DIDs that are not OBD2 data (`not_obd2`) and signals left out because
  captured responses show a wrong decoding (`wrong`).
- `vehicle_dbc.py`: the script for users, copied unchanged to our AI skill repositories. Standard library only, Python 3.10+, one
  file. Reads from our server only, no fallbacks; `--base dist` (developers only) reads a local build. Holds the format defaults, model-year rules, selection and transmit list; `vcdb` imports them from there.
- `format.py`: the lean JSON format of `dist/` (defaults left out). Write with `write_dist`, read with `load_requests`.
- `dist/` is generated: never edit by hand, fix the emitter or adapter and rebuild. Review with `git diff dist/`.

## Rules

- Never execute code from `vendor/` (untrusted downloads). Parse data files only (opendbc generator and
  `values.py` are re-implemented / parsed via AST).
- GPL / no-license sources (`role: crosscheck`) are compared in `reports/` only; never copy their data into `dist/`.
- Our UDS DBCs must pass all checks (dbc_lint + check_dbc). Broadcast DBCs get our metadata (`vcdb/dbcmeta.py`: company,
  website, source), lose the generator comments, and otherwise stay as upstream wrote them unless a
  check finds something blocking for the CSS MF4 decoders, DBC editor, webCAN or Vector CANdb++; then the smallest fix,
  logged. CANdb++: many opendbc files have their sections in the wrong order ("syntax error"), so these are reordered.
- UDS DBC layout = CSS ISO-TP layout (byte 0 service, DID, data; `TransportProtocolType` ISOTP), CRLF line endings.
- ISO-TP extended addressing requests (BMW 6F1, Toyota 750) only in `*-uds-extaddr*.dbc` (IsoTp* message attributes):
  CSS MF4 decoders / webCAN cannot reassemble them, so the normal UDS DBC must not contain them.
- `contrib/` holds MIT data only: never copy upstream data (other sources, GPL, no license) into it.
- PSA-RE is `role: disabled` in `sources.yaml` (left out of the first release). When enabled: diagnostics are published per
  ECU module (`dist/apache-2.0/psa-re/modules/`), never merged into a car's UDS DBC:
  alternative modules define the same DID differently. Powertrain filter: `BEV` / `COMBUSTION_NODES` / `EV_NODES` in
  `adapters/psa.py`.
- Texts (README files, notes, DBC comments): Upper case after a colon, no em dashes. Keep `README.md` short and for users: Details go to
  `LICENSES/dist-README.md` (format) or this file (build). One line per bullet. Uncertainty of the data is covered once, in "Use with care".
- Rebuilds must be byte-identical on the same pins.
- Every rule that changes what a source publishes (left out, renamed, fixed, or sent differently by our transmit list) gets one
  line in `LICENSES/dist-README.md` "Where we differ from the source" and a counted row in `differences()` in `vcdb/build.py`.
- Public URLs: never change a car's `key` or a JSON field after the first release (format rules: `LICENSES/dist-README.md`,
  copied to `dist/README.md`). Bump `release` in `sources.yaml` for each published data update.

## External tools

Expected next to this repository (paths in `vcdb/validate.py`, `vcdb/dbcfix.py`, `vcdb/transmit.py`):

- canedge-ai-skills (`.venv` + `.claude/skills/canedge-dbc/scripts/dbc_lint.py`, `dbc_diff.py`)
- CSS dbc-files repository (`tools/check_dbc.py`, `obd2-dbc/`)
- `canedge-to-cansub` skill (`scripts/convert.py`, for `transmit --cansub`)
