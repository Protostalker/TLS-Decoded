# Bench tools

Run these from a laptop on the station LAN to poke a TLS console directly.
They only send read-only inquiry (`I`) commands.

- `probe.py` - send a few known report commands and print the replies.
- `sweep_reports.py` - try every `I100..I999` code and record which ones the console supports.
  Pass the gauge adapter's LAN IP (and port, default 5000).
