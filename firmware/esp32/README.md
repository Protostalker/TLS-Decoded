# TLS-Decoded edge firmware (ESP32)

A ~$30 board that replaces the on-site PC and the StarTech serial adapter.
It polls the Veeder-Root console over RS-232 and uploads the raw responses
over outbound HTTPS to the TLS-Decoded cloud, with over-the-air updates and
automatic rollback.

**Design rule: the firmware stays dumb.** It sends `Ctrl-A` + a read-only
`I` report (default `I20100`), stores the raw bytes, and uploads them. All
parsing happens in the cloud (`cloud/cloud-api/tls_decode.py`), so a parser
fix or a new report type is a cloud deploy, not a firmware update.

C++17 on ESP-IDF 5.3.

```
[TLS-350 port 6] --RS-232--> [MAX3232] --UART2--> [ESP32] --Ethernet (or WiFi backup)--> router --> HTTPS --> cloud-api
```

## What's in it

| Module | Job |
|---|---|
| `serial_poller` | UART2, 9600-8-N-1 by default (`serial_format` 7E1/7O1 for console ports set that way). SOH + command, read to ETX (or 1.5 s idle / timeout), 3 attempts. Counts UART line errors per exchange from the driver's event queue, and runs the serial scan |
| `serial_diag` | Pure diagnostics types and the error-code classification (host-tested) |
| `polldiag` | Poll now / scan requests (rate-limited), last-poll snapshot and last 10 summaries for the LAN page and console |
| `ringbuf` + `store` | Raw flash ring buffer (896 KB, about 3 days of readings at 5-minute polls). Each reading is written before upload and kept until the cloud acks it. Survives power cuts and torn writes. When full, the oldest readings are dropped |
| `uplink` | HTTPS POST of buffered readings + heartbeat, exponential backoff (5 s to 5 min), applies cloud config, handles cloud actions (check firmware, reboot) |
| `net` | Ethernet primary. WiFi backup: it connects after Ethernet has been down 15 s and disconnects once Ethernet has been back 30 s. Ethernet address by DHCP, static, or DHCP with a static fallback. Retries / restarts Ethernet that never gets a link. Also runs the setup hotspot and SNTP. The cloud server's clock is used as a fallback if NTP is blocked |
| `netcfg` | Static IP settings validation (host-tested) |
| `ota` | Pull-based OTA into the inactive slot, sha256 check, self-test, rollback |
| `health` | Task watchdog (60 s), brownout, heartbeat fields, soft watchdog (restarts after 12 h with no upload, or if heap stays below 20 KB for 5 min) |
| `console` | USB-serial setup commands (`help`) |
| `webui` | Status page on the LAN (`http://<board-ip>/`, `/status.json`, `/diag.json`) with Poll now / Serial scan buttons, and the setup form on the hotspot only |

## Hardware

Per station: WT32-ETH01 (ESP32 + LAN8720), MAX3232 RS-232 module with DB9,
5 V supply, enclosure. One-time: a 3.3 V USB-TTL adapter (CP2102/CH340) for
flashing, since the WT32-ETH01 has no USB port.

### Wiring (WT32-ETH01)

| From | To |
|---|---|
| MAX3232 VCC | WT32 **3V3** (not 5 V, so its TTL side matches the ESP32) |
| MAX3232 GND | WT32 GND |
| MAX3232 TTL **TXD** | WT32 **IO17** (labelled TXD, UART2 TX) |
| MAX3232 TTL **RXD** | WT32 **IO5** (labelled RXD, UART2 RX) |
| MAX3232 DB9 | Console port 6, same null-modem arrangement as today: 2/3 crossed, 5 straight |

**TTL side, straight through (TXD to TXD, RXD to RXD).** The MAX3232
modules bought for this project label their TTL pins from the ESP32's
side, so they are *not* crossed (confirmed on site, Gardena, Dec 2 2026).
Other modules may label them the other way: if a 2-3 loopback on the
DB9 gives "no response" (0.2.0+: `no_data` instead of `loopback`), swap the two TTL wires.

MAX3232 modules differ on whether their DB9 is DTE or DCE. If nothing comes
back (the status page shows `no_data`), swap 2 and 3 first. See
[Troubleshooting the console link](#troubleshooting-the-console-link).

Don't use IO1/IO3 (UART0): those are the flashing and console pins. IO0 is
the Ethernet clock input on this board, so there's no usable BOOT button.
To force the setup hotspot, **power-cycle it three times, waiting under 10 s
between each**.

Olimex ESP32-POE-ISO: select it in `idf.py menuconfig` -> TLS Edge -> Board.
UART2 then defaults to RX=GPIO36 / TX=GPIO4 (UEXT), and BUT1 (GPIO34) held
for 5 s opens the hotspot.

## Build and flash

```bash
. $HOME/esp/esp-idf/export.sh          # ESP-IDF 5.3.x
cd firmware/esp32
idf.py set-target esp32
idf.py build
```

Flashing the WT32-ETH01: wire USB-TTL TX->RX0, RX->TX0, GND, and 5 V (or
3V3). Hold **IO0 to GND** while powering up, then:

```bash
idf.py -p /dev/ttyUSB0 flash monitor     # Windows: -p COM5
```

Remove the IO0 jumper and power-cycle it to run. The version number lives in
`version.txt`. Bump it for every release you publish.

## Provisioning a board

1. Cloud: **Admin -> Devices -> Create device**. Pick the station (for the
   Gardena side-by-side pilot, create a separate shadow station such as
   "Gardena (ESP32 pilot)" so its data can be compared with the PC's).
   Copy the device ID and token. The token is shown once.
2. Board, either way:
   - **USB serial** (115200): `cloud https://gasdash.stalkernas.ddns.net tlsd-xxxxxxxx <token>`
     and optionally `wifi "SSID" "password"`. Type `status` to check.
   - **Setup hotspot**: an unconfigured board opens it by itself. Join
     `TLS-Setup-XXXX` (password `tlsdecoded`, change it in menuconfig), and
     the setup page pops up (or open `http://192.168.4.1/`). Enter the
     cloud URL, device ID, token, and optional WiFi, then Save. The board
     reboots.
3. Within a minute the device shows **online** in Admin -> Devices, with
   readings on the station page.

The hotspot also opens if the board has no network for 2 minutes. It closes
itself 15 minutes after the network and cloud are working again.

## Ethernet addressing (static IP)

DHCP is the default. Two other modes, for a wired LAN without (or with
flaky) DHCP:

- **static**: always the address you enter.
- **fallback**: DHCP first; if no lease arrives within 30 s of link up, the
  static address. DHCP is tried again on every new link up.

Set it on the **setup hotspot** page (*Ethernet IP*, with IP / netmask /
gateway / DNS; DNS blank = gateway), over **USB serial**
(`ip static 192.168.0.69 255.255.255.0 192.168.0.1`, `ip fallback ...`,
`ip dhcp`), or from the cloud (Admin -> Devices -> Details -> *Ethernet
IP*). WiFi always uses DHCP.

A setting pushed from the cloud is **on trial**: if the board can't upload
over Ethernet within 3 minutes of link time, it reverts to the previous
settings and reports `ip_reverted` in its heartbeat. Settings entered on the
hotspot or the console are trusted as-is. The cloud only sends IP settings
an admin actually set, so it never overwrites a static IP entered on site.

**A static IP doesn't fix "no Ethernet link".** The status page's
*Ethernet* row says which layer is failing:

| Ethernet row | Meaning |
|---|---|
| `not started: driver install (PHY not answering?)` | The ESP32 can't talk to the LAN8720 at all: no 50 MHz clock, PHY unpowered, wrong PHY address. The board retries 5 times, 60 s apart, power-cycling the PHY clock and probing all PHY addresses |
| `no link (PHY 0x0007C0Fx at addr 1 answers ...)` | PHY is alive but reports no link: cable, switch port, or a wedged PHY. If it never links, the board restarts Ethernet (clock power-cycle) after 90 s, up to 5 times |
| `no link, PHY not answering on MDIO` | The PHY stopped answering after start |
| `link up, waiting for DHCP` | Wired link fine, no DHCP lease: use **fallback** or **static** |
| `up (dhcp)` / `up (static)` | Link and address are fine. Traffic is checked separately (next row) |
| `parked: had an IP but no traffic reached the cloud ...` | Ethernet had link + IP but no upload got through for 2 min. The board stops Ethernet, uses WiFi, and retries Ethernet (with a PHY reset) after 5 min, doubling up to 1 h. Without WiFi credentials it restarts Ethernet instead, at most every 10 min. A cloud outage looks the same from the board, which is harmless: readings stay buffered |

WT32-ETH01 note: a software reset (OTA reboot, Reboot button) doesn't
power-cycle the PHY. If Ethernet was fine before a reboot and isn't after,
unplug power for 10 s. From 0.2.1 the board also power-cycles the PHY's
oscillator itself (GPIO16) at every start and on each retry.

To open the setup hotspot on a board that's online (WiFi): power-cycle it
three times, waiting under 10 s between each, or type `setup` on USB serial.

## Settings from the cloud

Admin -> Devices -> Details: poll / upload / firmware-check intervals,
report commands (read-only `I` reports only; `S` setup commands are rejected
by the cloud and by the firmware), network mode (`auto` / `eth` / `wifi`),
and WiFi credentials. The board picks changes up on its next upload. A WiFi
network pushed from the cloud is on trial: if the board can't get an IP on
it within 90 s, it reverts to the previous one.

Cloud settings win: on first contact the board takes the cloud's config,
including the default `commands`. After an OTA to a different version the
cloud resends the full config, so the new image also gets keys the old one
didn't know (0.2.0: `serial_format`, `local_actions`).

Also settable (0.2.0+): `serial_baud` + `serial_format` (`8N1` / `7E1` /
`7O1`), applied at the next poll without a reboot, and `local_actions`
(LAN page buttons; default on for dev/pilot devices, off for stable).

## Troubleshooting the console link

Use **Poll now** on the board's LAN page (`http://<board-ip>/`) or in
Admin -> Devices -> Details -> Diagnostics, instead of waiting for the next
scheduled poll or rebooting. Each poll reports what happened:

| Result | Meaning | What to check |
|---|---|---|
| `ok` | Full report received | |
| `no_data` | Zero bytes, zero line errors: the console never answered (or its TX never reached us) | DB9 crossover (2/3), cable in the right console port, MAX3232 output level, handshake lines (below) |
| `line_noise` | Line activity (framing/break) but no valid bytes | Baud/format mismatch, weak RS-232 levels |
| `loopback` | We heard our own command echoed | Normal with a 2-3 loopback jumper (proves the ESP32 and MAX3232 path); otherwise a shorted cable |
| `garbled` | Bytes with framing errors | Baud/format, RS-232 levels |
| `no_etx` | Response ended without ETX | Partial or truncated reply, cable dropping out |

Each poll also records the exact bytes sent, bytes received, time from end
of TX to the first byte, framing/parity/break/overflow counts, the UART
settings and which of the 3 attempts produced the result. The LAN page and
the Diagnostics panel show the raw reply as hex + ASCII.

**Serial scan** (LAN page, Admin, or console `scan`) tries the first
configured command at 1200/2400/4800/9600/19200 baud in 8N1, 7E1 and 7O1
and reports which combinations got a clean reply (a whole report, SOH to
ETX, no framing errors). A combination with no first byte within 3 s is a
no; one that is answering cleanly may take up to 15 s (a long report at
1200 baud). It waits for the line to go quiet between combinations so the
tail of one reply can't be mistaken for the next. Usually about a
minute, up to two or three when many combinations get a reply; scheduled
polls pause meanwhile. It never changes settings by itself: apply the best one from
Admin -> Diagnostics -> **Apply**. The configured settings are restored
after every scan.

From Admin, Poll now and Serial scan turn on **fast check-in** for 15
minutes (the device uploads every 10 s instead of every 60 s), then the
interval goes back by itself. The first request still waits for the
device's next regular upload, up to one upload interval (60 s by default).

Bench checks: a 2-3 jumper on the MAX3232's DB9 shows `loopback`; no cable
shows `no_data`; a console at the wrong baud shows `garbled` or
`line_noise`, and a scan finds the right one.

### Handshake lines (hardware, no firmware change)

Most MAX3232 modules wire only DB9 pins 2, 3 and 5. A console port that
waits for DSR/CTS never answers (`no_data`). Workaround on the
**console-side** DB9: jumper **7 to 8** (RTS to CTS) and tie **1, 4 and 6**
together (DCD, DTR, DSR), so the port sees its own handshake outputs as
asserted.

### Measuring levels

- MAX3232 output: chip marking MAX3232/SP3232 is fine at 3.3 V (a MAX232 is
  5 V only). Its RS-232 TX pin to pin 5 at idle should read about -5 V or
  lower. A loopback test can't detect a weak output.
- Console port: pins 2 and 3 to pin 5 at idle. The console's TX sits at
  -5 V to -12 V. Connect console TX to the MAX3232 RX and vice versa.

## OTA updates

1. Bump `version.txt`, then `idf.py build`.
2. Admin -> Devices -> Firmware releases: upload `build/tls_edge.bin` on
   **dev**. The version is read from the image.
3. Devices on the dev channel pick it up within the hour, or immediately
   with **Check firmware now**.
4. Promote by changing the release's channel: `dev` -> `pilot` (Gardena) ->
   `stable`. dev devices see everything; pilot sees pilot + stable; stable
   sees stable only. **Withdraw** pulls a release.

On the device:

- The image streams into the inactive slot. Its size and sha256 must match
  what the cloud advertised, and its version must match the release.
- It reboots into the new image in "pending verify" state. Within 10
  minutes it must have network, one successful upload, and one successful
  serial read (the serial read is only required once this board has ever
  had one). Then it marks itself valid.
- If it crashes, hangs (watchdog), or misses that deadline, the bootloader
  goes back to the previous image. The device reports `rolled_back` in its
  next heartbeat (shown in Admin -> Devices), and scheduled checks skip that
  version from then on. "Check firmware now" retries it.
- If power is cut mid-download, the old image is untouched and it retries
  later.

### Required before any field deploy (handoff section 5)

- **Rollback test**: build once with menuconfig -> TLS Edge -> *TEST ONLY:
  never mark a new OTA image valid*, bump the version, and publish it to the
  bench board. It must come back on the previous version as `rolled_back`.
  Never ship that build.
- **Power-cut test**: pull power during a download. It must boot the old
  firmware and retry.

`test/qemu/run_e2e.py` automates the first one (and more) in the emulator.
See Tests below.

## Security

- Per-device token: stored hashed in the cloud, rotate or disable it in
  Admin -> Devices.
- HTTPS only. By default the server is validated against ESP-IDF's Mozilla
  CA bundle. To pin it instead, put the root CA PEM (e.g. ISRG Root X1 for
  Let's Encrypt) in `main/certs/server_ca.pem` and enable *Pin the cloud
  server's CA*. Pinning means a CA change needs a firmware update first.
- The LAN status page shows no secrets and changes no settings. Its only
  actions (Poll now, Serial scan) read the console with the configured
  `I` reports or the fixed scan list; no route accepts a command string.
  They need `local_actions` on (cloud setting; default off on `stable`) and
  the `X-TLS-Edge: 1` header, which blocks drive-by cross-site form posts
  from other pages on the LAN. Requested polls are rate-limited to one per
  10 s. The setup form only answers on the hotspot interface.

### Secure boot + flash encryption (phase 7: do NOT do this on the dev unit)

These burn one-time eFuses and are **irreversible**. Do them only after
OTA and rollback are proven, on a spare board first.

1. Generate the signing key **offline** and back it up in two places. If you
   lose it, these boards can never be updated again:
   `espsecure.py generate_signing_key --version 2 --scheme rsa3072 secure_boot_signing_key.pem`
   (keep it out of the repo; `firmware/esp32/secrets/` is gitignored).
2. menuconfig -> Security features: enable Secure Boot v2 (RSA-3072) and
   flash encryption in **Release** mode. Point it at the key.
3. Keep the `rbuf` partition **unencrypted** (it is by default; don't add
   the `encrypted` flag). The ring buffer flips single bytes to ack
   readings, which encrypted partitions can't do. It holds console
   readings, not secrets.
4. Flash the spare, confirm a signed OTA applies and an unsigned image is
   rejected, then do production units.

## Tests

```bash
# host unit tests (no hardware)
cd firmware/esp32/test
g++ -std=c++17 -fsanitize=address,undefined -I../main test_ringbuf.cpp ../main/ringbuf.cpp -o t && ./t
g++ -std=c++17 -fsanitize=address,undefined -I../main test_record.cpp ../main/record.cpp ../main/serial_diag.cpp -o t && ./t
g++ -std=c++17 -fsanitize=address,undefined -I../main test_netcfg.cpp ../main/netcfg.cpp -o t && ./t

# full end-to-end in QEMU: real firmware + real cloud-api + fake TLS-350
CLOUD_DATABASE_URL=postgresql://...throwaway... python3 test/qemu/run_e2e.py
```

The QEMU test covers: provisioning over the console, upload and decode,
cloud config push, Poll now from the cloud (fast check-in) and from the LAN
page (header guard, rate limit, `/diag.json`), the `loopback` error code
from a console that echoes, a serial scan (table, restore of the configured
settings, only the configured I-report sent), `local_actions` off,
Ethernet static IP (console, a bad cloud push reverting, fallback keeping
DHCP), the
cloud going down and coming back with no gaps in the data, a good OTA, a
bad OTA rolling back, and the bad version not being retried. QEMU's UART
ignores the baud rate, so "scan finds the right baud" is a bench test. It uses the QEMU board profile (emulated Ethernet, plain HTTP to
the host). Never flash that build to hardware.

## Console commands (USB serial, 115200)

```
status                              cloud / network / polling / buffer state
cloud <url> <device_id> <token>     cloud credentials
wifi "<ssid>" ["<password>"]        WiFi (backup in auto mode);  wifi off
net auto|eth|wifi                   network mode
ip dhcp | ip static|fallback <ip> <mask> <gw> [dns]   Ethernet addressing
poll <s> | upload <s>               intervals
cmds I20100 [I20200 ...]            report commands (I-reports only)
baud 9600                           console baud (applied at the next poll)
format 8N1|7E1|7O1                  console data format (applied at the next poll)
pollnow | uploadnow | ota           do it now (pollnow: at most one per 10 s)
diag                                last poll: result, line errors, bytes sent, hex dump
scan                                serial scan, about 1-3 minutes
setup | setup off                   setup hotspot on/off
reboot | factory                    restart / erase settings
```

## Open items (handoff section 9)

- **TLS-450 (Mobil):** not verified. Its serial port and command set may
  differ. The raw-capture design means a TLS-450 parser can be added
  cloud-side, but the commands and wiring need checking on site first.
- **Deliveries:** the cloud detects device-fed deliveries with a simple
  volume-jump rule (`EDGE_DELIVERY_JUMP_GALLONS`, default 200). The PC
  poller's sales-during-delivery adjustment isn't replicated yet.
- **Local dashboard / licensing:** a device-only station has no local
  dashboard. It's viewed in the cloud portal, plus the board's status page.
