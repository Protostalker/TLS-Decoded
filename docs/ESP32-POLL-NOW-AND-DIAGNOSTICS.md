# ESP32 Edge: "Poll now" button + serial diagnostics

Handoff spec for the next firmware release (**0.2.0**) and matching cloud changes.
Repo: `github.com/Protostalker/TLS-Decoded`, firmware in `firmware/esp32/`, cloud in `cloud/cloud-api/` and `cloud/cloud-frontend/`.

Owner: Raffi Kurbessoian (HTS).

---

## 1. Why

During bench and on-site bring-up (Dec 2 2026, board `tlsd-d300ed29`, WT32-ETH01 + MAX3232 on a TLS-350 port 6), polls kept failing with `no response`. Without the USB-TTL adapter on hand, the only ways to test a wiring change were:

- wait up to 5 minutes for the next scheduled poll, or
- press Reboot in Admin and wait for the first poll after boot.

The only feedback was the one-line `Last error` on the status page. The cloud stores raw bytes (`GET /api/admin/devices/{pk}/raw`), but the admin UI doesn't show them, and the firmware records nothing about *why* a poll failed (line errors, what was sent, whether it was an echo).

Goal: trigger a poll on demand, from the LAN status page and from the cloud admin page, and get enough diagnostic detail back to tell wiring, level, baud and handshake problems apart without a laptop on the USB console.

## 2. Design rules (unchanged)

- The device stays **outbound-only to the cloud**. The cloud never connects in.
- The LAN page gains **actions that only read the console**. Still no settings, credentials or admin functions on the LAN page.
- Only **read-only `I`/`i` report commands** are ever sent to the console. `S` (setup) commands stay rejected by both firmware and cloud. This applies to every new diagnostic too.
- Firmware stays dumb: diagnostics capture facts (bytes, counters, timings). Interpretation is done by the cloud and the UI.

---

## 3. Firmware changes (0.2.0)

### 3.1 Richer poll result

Extend `SerialResult` (`serial_poller.hpp`) and `Reading` (`record.hpp`) with a compact diagnostic block. Keep it small so it still fits one ring-buffer record next to a full report.

| Field | Meaning |
|---|---|
| `tx_hex` | Exact bytes sent, hex (e.g. `01 49 32 30 31 30 30`) |
| `rx_len` | Bytes received (before truncation) |
| `rx_head_hex` | First 64 received bytes, hex |
| `first_byte_ms` | ms from end of TX to first RX byte, or -1 |
| `frame_err`, `parity_err`, `break_cnt`, `fifo_ovf`, `buf_full` | UART line-error counts during this exchange |
| `echo` | true if received bytes start with exactly what was sent (see 3.2) |
| `uart` | settings used, e.g. `9600-8-N-1` |
| `attempt` | which attempt (1..3) produced this result |

**UART error counters:** today `uart_driver_install(PORT, 8192, 0, 0, nullptr, 0)` has no event queue. Install with an event queue (e.g. depth 20) and have `once()` drain it after each exchange, counting `UART_FRAME_ERR`, `UART_PARITY_ERR`, `UART_BREAK`, `UART_FIFO_OVF` and `UART_BUFFER_FULL`. Framing errors are the key signal: garbage with framing errors means a baud/format mismatch or marginal RS-232 levels; zero bytes and zero errors means the console never transmitted (or its TX never reached us).

Encode the block in `reading_encode` as an optional trailing section so 0.1.0 records in the ring buffer still decode after an OTA (version byte or length-prefixed extension). Add a host test in `test/test_record.cpp` for old-to-new decoding.

### 3.2 Clearer error messages

Replace the two current messages with specific ones. `error` stays a human string; add `error_code` for the UI.

| Condition | `error_code` | Message |
|---|---|---|
| 0 bytes, 0 line errors | `no_data` | No data from console. Check the DB9 side: crossover (2/3), cable into the right port, MAX3232 output level, handshake lines. |
| 0 bytes, line errors > 0 | `line_noise` | Line activity but no valid bytes. Likely baud/format mismatch or weak RS-232 levels. |
| RX starts with the TX bytes | `loopback` | Heard our own command echoed (2-3 loopback jumper or a shorted cable). ESP32 and MAX3232 path is OK. |
| bytes, framing errors > 0 | `garbled` | Data received with framing errors. Check baud/format and RS-232 levels. |
| bytes, no ETX | `no_etx` | Response ended without ETX (partial or truncated). |
| ok | `ok` | |

### 3.3 Poll-now plumbing

`g_rt.req_poll_now` already exists (`state.hpp`) and the poll loop already honors it (`app_main.cpp:113`). Add:

- After a requested poll, **upload immediately** (`req_upload_now = true; rt_kick_uplink();`) so the cloud sees the result in seconds.
- `g_rt.last_poll` snapshot (the last `Reading` incl. diagnostics, raw capped at ~4 KB) for the status page and `status.json`.
- Rate limit: at most one requested poll per 10 s, whatever the source. Scheduled polls unaffected.

### 3.4 LAN status page

`webui.cpp` currently registers `GET /`, `GET /status.json`, `POST /setup` (hotspot only).

Add:

| Route | Method | What |
|---|---|---|
| `/poll` | POST | Sets `req_poll_now`. Returns 202 with `{"queued":true}`, or 429 if rate-limited |
| `/diag.json` | GET | `last_poll` incl. diagnostics, last 10 poll summaries, UART settings, cumulative UART error counters since boot |
| `/scan` | POST | Starts a serial scan (3.5). 409 if one is running |

Status page additions:

- **Poll now** button (POST via `fetch`, then auto-refresh `/diag.json` every 2 s for 30 s).
- **Last poll** panel: time, result, `error_code` message, bytes, first-byte time, UART error counts, `tx_hex`.
- **Raw response** panel: hex + ASCII side by side (first 512 bytes; full text via `/diag.json`).
- **Recent polls** table: last 10, one line each.
- Remove the 30 s full-page reload; use the JSON refresh instead.

Guards:

- `POST` routes require header `X-TLS-Edge: 1` (sent by the page's `fetch`). This blocks drive-by cross-site form posts from other pages on the LAN.
- Controlled by config flag **`local_actions`** (cloud-settable, default `true` on `dev`/`pilot` channels and `false` on `stable`). When off, the buttons are hidden and the routes return 403.
- No route accepts a command string from the LAN. Only the configured `cmds` and the fixed scan list (3.5) are ever sent.

### 3.5 Serial scan (diagnostic)

Tries the **first configured command** at each combination and reports which ones get a valid reply. For when the console port's settings are unknown, or to rule out baud/format.

- Bauds: 1200, 2400, 4800, 9600, 19200
- Formats: 8-N-1, 7-E-1, 7-O-1
- Per combo: one attempt, 3 s timeout. Record `rx_len`, `error_code` and framing errors.
- Total about 45 s. Feed the task watchdog. Scheduled polls are paused during the scan.
- **Always restore** the configured UART settings afterwards, including on early exit.
- Result: a table plus `best` (first combo with `ok`). The scan **never changes settings** on its own; the admin applies a baud from the cloud (format support: see 3.6).

### 3.6 Configurable data format

Today the format is fixed at 8-N-1 (`serial_init`). Add config key `serial_format` (`8N1` | `7E1` | `7O1`, default `8N1`) next to `baud`, settable from the cloud and the USB console (`format 7E1`). Some TLS console ports are configured 7-E-1.

### 3.7 Optional: handshake lines

Most MAX3232 modules wire only DB9 pins 2, 3 and 5. If a console port waits for DSR/CTS, it never answers. This is a hardware item, not firmware: document the jumper workaround (console-side DB9: 7 to 8, and 1+4+6 together) in the README troubleshooting section. No firmware change.

### 3.8 USB console

Add `diag` (prints `last_poll` incl. diagnostics and hex dump), `scan`, and `format <8N1|7E1|7O1>`.

### 3.9 Heartbeat

Add `uart_errs` (cumulative counters since boot) and `last_error_code` to the heartbeat.

---

## 4. Cloud changes

### 4.1 Actions (`cloud/cloud-api/routers/devices.py`)

The upload response already returns `actions` (`ota_check`, `reboot`). Add:

- `poll_now`: new column `poll_requested_at` on `EdgeDevice`. One-shot: clear it when sent, like `reboot_requested_at`.
- `serial_scan`: new column `scan_requested_at`, one-shot.
- Endpoints: `POST /api/admin/devices/{pk}/poll-now`, `POST /api/admin/devices/{pk}/serial-scan`.
- Firmware (`uplink.cpp`, around line 128): handle `poll_now` (sets `req_poll_now`) and `serial_scan`.

**Fast check-in:** an action only reaches the device on its next upload (60 s by default). When an admin requests `poll_now` or `serial_scan`, the cloud sets `fast_until = now + 15 min` and returns `upload_interval_s: 10` in that device's effective config until then, after which it reverts automatically. This gives about 10 s latency during a debugging session without anyone having to remember to change intervals back.

### 4.2 Storage

- `EdgeRawReading`: add `diag_json` (TEXT, nullable) and `error_code` (TEXT, nullable). Migration needed (follow the existing pattern in `models.py`).
- Ingest: accept the new optional fields; 0.1.0 devices that don't send them keep working.
- Scan results: store as a raw reading with `command = "scan"` and the table in `diag_json`, or in a small `edge_device_scans` table. Either is fine; keep the last 20 per device.

### 4.3 Admin UI (`cloud/cloud-frontend/src/components/EdgeDevicesTab.jsx`, `src/api/client.js`)

Per device, a **Diagnostics** panel:

- Buttons: **Poll now**, **Serial scan**, plus the existing Reboot and Check firmware.
- After a click: "Waiting for device (fast check-in on)..." and auto-refresh every 3 s until a newer reading arrives or 90 s pass.
- **Recent polls** table from `/raw` (already exists): time, command, `error_code`, bytes, duration, UART error counts. Click a row for hex + ASCII view of `raw_text` and the full `diag_json`.
- **Scan results** table with the `best` combo highlighted, and an **Apply baud/format** button (writes device config; the device applies it on next upload).
- Toggle for `local_actions`.

---

## 5. Delivery

This is a firmware update, so it doubles as the **first real OTA test**:

1. Bump `version.txt` to `0.2.0`, `idf.py build`.
2. Deploy the cloud changes first. They are backward compatible with 0.1.0 devices.
3. Admin -> Devices -> Firmware releases: upload `build/tls_edge.bin` on **dev**.
4. Press Check firmware now on the bench board. Expect: download, reboot, self-test, mark valid, heartbeat shows `0.2.0`.
   - The OTA self-test only requires a serial read if the board has ever had one (`ser_ever` in NVS). The current boards never have, so the self-test passes on network + upload alone.
5. Then run the required rollback and power-cut tests from the firmware README before anything goes to pilot.

Tests:

- Host: `test_record.cpp` covers old/new record decoding and the diag block size limit.
- QEMU e2e (`test/qemu/run_e2e.py`): add cases for `poll_now` via cloud, `serial_scan` finding the fake console at a non-default baud, and the `loopback` error code (fake console that echoes).
- Bench: loopback jumper on the MAX3232 DB9 shows `loopback`; no cable shows `no_data`; wrong baud on the fake console shows `garbled` or `line_noise`.

Acceptance:

- Poll now from the LAN page: result visible on the page within 10 s.
- Poll now from Admin: result visible in Admin within 30 s, with no manual interval changes.
- Each failure class in 3.2 produces its own distinct message.
- Serial scan identifies the correct baud on the fake console and restores the configured settings afterwards.
- With `local_actions` off, LAN POST routes return 403 and the buttons are hidden.
- 0.1.0 devices still ingest normally against the updated cloud.

---

## 6. Issue that triggered this (resolved)

**Resolved Dec 2 2026:** the MAX3232 module labels its TTL pins from the ESP32's side, so TXD goes to IO17 and RXD to IO5 (straight, not crossed). With that fixed, raw reports from TLS-350 port 6 reached the cloud. The diagnostics below are still worth building; the `no_data` message and the loopback check would have pointed at this in minutes.

Original notes:

Bench/site state on Dec 2 2026, board 2 (`tlsd-d300ed29`, WT32-ETH01, Ethernet OK at 192.168.0.69):

- Loopback (DB9 pins 2-3 jumpered) gives `response ended without ETX`, i.e. the ESP32 to MAX3232 path works.
- Connected to TLS-350 port 6 with both crossover orientations: `no response` (zero bytes).

Zero bytes, rather than garbage, suggests the console is not transmitting at all, i.e. it never receives a valid command. Remaining suspects, in order:

1. **MAX3232 output level.** The loopback can't detect weak RS-232 output. Check the chip marking (MAX3232/SP3232 is fine at 3.3 V; MAX232 is 5 V only). Measure its TX pin to pin 5 at idle: it should be about -5 V or lower.
2. **Cable or pinout into the console.** Measure console port 6 pins 2 and 3 to pin 5 at idle: its TX sits at -5 V to -12 V. Connect console TX to MAX3232 RX and vice versa.
3. **Handshake.** If the StarTech's cable carried DTR/DSR/RTS/CTS, the console may wait for them. Try the jumper workaround in 3.7.

Board 1 (same device ID earlier) has a hardware Ethernet fault and is kept as a WiFi-only dev unit. Keep it powered off while board 2 uses the same device ID.
