# Attribution

The files in `dist/` are built from the projects below. The exact commit of each is pinned in
[`sources.lock.json`](sources.lock.json) and listed per vehicle in `dist/vehicles/<vehicle>.json` -> `sources`.
Thank you to everyone who contributes to them.

## Data sources (redistributed in `dist/`)

| Project | License | Used for | Output |
|---|---|---|---|
| [OBDb](https://github.com/OBDb) (one repository per vehicle, plus SAEJ1979) | CC BY-SA 4.0 | UDS requests and signal definitions (`signalsets/v3`), supported OBD2 PIDs per model year, captured responses used as test oracle | `dist/cc-by-sa-4.0/`, `dist/index.json`, `dist/vehicles/` |
| [commaai/opendbc](https://github.com/commaai/opendbc) | MIT | Broadcast CAN DBC files, car / model year / DBC mapping, SecOC and FlexRay flags | `dist/mit/opendbc/` |
| [joshwardell/model3dbc](https://github.com/joshwardell/model3dbc) | MIT | Tesla Model 3 / Y vehicle bus DBC | `dist/mit/model3dbc/` |
| [BogGyver/opendbc](https://github.com/BogGyver/opendbc/tree/tesla_unity_dev) (fork of opendbc, branch `tesla_unity_dev`) | MIT | Extended Tesla Model S / X DBCs, published as a marked variant | `dist/mit/opendbc-boggyver/` |
| [openvehicles/Open-Vehicle-Monitoring-System-3](https://github.com/openvehicles/Open-Vehicle-Monitoring-System-3) (OVMS) | MIT | EV poll tables (Jaguar I-Pace, BYD Atto 3, Smart EQ, Fiat e-Doblo, Maxus, Mitsubishi i-MiEV), extracted by hand into `curated/ovms/` | merged into the UDS DBCs |
| [Contributions](contrib/) in this repository (`contrib/<car key>/vehicle.yaml` names the contributors) | MIT | Broadcast and UDS DBC files contributed directly | `dist/mit/contrib/`, merged into the UDS DBCs |
| [Iternio-Planning-AB/ev-obd-pids](https://github.com/Iternio-Planning-AB/ev-obd-pids) (ABRP) | Apache-2.0 | EV UDS requests and equations | merged into the UDS DBCs |
| [peternixon/MG-EV-OBD-PID](https://github.com/peternixon/MG-EV-OBD-PID) | Apache-2.0 | MG ZS EV UDS requests | merged into the UDS DBCs |

### How the data was changed

Every DBC has a database comment and the attributes `DatabaseCompiler` (CSS Electronics) and `DatabaseSource` (upstream
repositories). Comments that opendbc's file generator adds are removed.

- **OBDb, ABRP, MG-EV-OBD-PID**: Request and signal definitions were converted to DBC files in the CSS Electronics
  ISO-TP layout and to `uds-requests.json`. Signal names had the model prefix removed and were shortened to 32
  characters where needed, units were normalized. Signals from different sources for the same request were merged
  (OBDb first); duplicates were dropped. Requests with ISO-TP extended addressing go to separate `*-uds-extaddr*.dbc`
  files.
  See `LICENSES/NOTICE-obdb.md` and `LICENSES/NOTICE-apache-sources.md`.
- **opendbc**: DBC files were assembled from opendbc's generator templates (re-implemented; the upstream code is not
  run). Files are otherwise published as upstream wrote them, except for minimal fixes where the CSS tools would
  fail to load a file. Each fix is listed in `dist/vehicles/<vehicle>.json` -> `can[].fixes`.
- **model3dbc**: Messages and signals published unchanged.
- **BogGyver opendbc fork**: `tesla_can.dbc` / `tesla_can_pre1916.dbc` published with minimal fixes (a truncated
  value table line; signals beyond their message length dropped), listed per file in `can[].fixes`.
- **OVMS**: The poll tables and decode formulas in the C++ vehicle modules were transcribed by hand into
  `curated/ovms/*.yaml` (each request links to its source line at a pinned commit). Only linear decodes were taken.
  Modules whose data is derived from GPL sources (BMW i3 / MINI SE) were not used.
- **Contributions**: Checked by `python -m vcdb.contrib`. Broadcast DBCs get the same metadata and minimal fixes as opendbc;
  UDS DBCs are read and rebuilt like the other UDS sources.

Each `dist/<license>/` folder carries the license texts and notices of its sources.

## Cross-check sources (not redistributed)

These projects have a GPL license or no license. They are only used to compare against in `reports/`. No data from
them is copied into `dist/`.

| Project | License |
|---|---|
| [dalathegreat/leaf_can_bus_messages](https://github.com/dalathegreat/leaf_can_bus_messages) | GPL-3.0 |
| [fesch/CanZE](https://github.com/fesch/CanZE) | GPL-3.0 |
| [JejuSoul/OBD-PIDs-for-HKMC-EVs](https://github.com/JejuSoul/OBD-PIDs-for-HKMC-EVs) | none stated |
