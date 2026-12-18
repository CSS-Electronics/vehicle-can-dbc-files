# Attribution: Apache-2.0 sources

Signals and requests in the UDS DBC / `uds-requests.json` files that list one of these sources are adapted from:

- ABRP EV OBD PIDs, https://github.com/Iternio-Planning-AB/ev-obd-pids, Copyright Iternio Planning AB and
  contributors, licensed under the Apache License 2.0.
- MG EV OBD PIDs, https://github.com/peternixon/MG-EV-OBD-PID, Copyright Peter Nixon and contributors, licensed
  under the Apache License 2.0.

Changes: Torque-style equations were converted into DBC signals (bit position, length, scale, offset); ELM327
header commands were converted into CAN IDs. Non-linear equations (boolean logic) were left out.
See Apache-2.0.txt for the license text.
