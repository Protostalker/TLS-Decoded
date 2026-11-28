# Bench tools

Run these from a laptop on the station LAN to poke a TLS console directly.
They only send read-only inquiry (`I`) commands.

- `probe.py` - send a few known report commands and print the replies.
- `sweep_reports.py` - try every `I100..I999` code and record which ones the console supports.
  Its last full run against the Gardena TLS-350 is kept as a test fixture in
  `cloud/cloud-api/tests/fixtures/sweep_output.txt`.
