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
| `serial_poller` | UART2 9600-8-N-1. SOH + command, read to ETX (or 1.5 s idle / timeout), 3 attempts |
| `ringbuf` + `store` | Raw flash ring buffer (896 KB, about 3 days of readings at 5-minute polls). Each reading is written before upload and kept until the cloud acks it. Survives power cuts and torn writes. When full, the oldest readings are dropped |
| `uplink` | HTTPS POST of buffered readings + heartbeat, exponential backoff (5 s to 5 min), applies cloud config, handles cloud actions (check firmware, reboot) |
| `net` | Ethernet primary. WiFi backup: it connects after Ethernet has been down 15 s and disconnects once Ethernet has been back 30 s. Also runs the setup hotspot and SNTP. The cloud server's clock is used as a fallback if NTP is blocked |
| `ota` | Pull-based OTA into the inactive slot, sha256 check, self-test, rollback |
| `health` | Task watchdog (60 s), brownout, heartbeat fields, soft watchdog (restarts after 12 h with no upload, or if heap stays below 20 KB for 5 min) |
| `console` | USB-serial setup commands (`help`) |
| `webui` | Read-only status page on the LAN (`http://<board-ip>/`, `/status.json`), and the setup form on the hotspot only |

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
DB9 gives "no response", swap the two TTL wires.

MAX3232 modules differ on whether their DB9 is DTE or DCE. If nothing comes
back (`status` shows `polls fail`, and the error says "no response"), swap
2 and 3 first.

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

## Settings from the cloud

Admin -> Devices -> Details: poll / upload / firmware-check intervals,
report commands (read-only `I` reports only; `S` setup commands are rejected
by the cloud and by the firmware), network mode (`auto` / `eth` / `wifi`),
and WiFi credentials. The board picks changes up on its next upload. A WiFi
network pushed from the cloud is on trial: if the board can't get an IP on
it within 90 s, it reverts to the previous one.

Cloud settings win: on first contact the board takes the cloud's config,
including the default `commands`.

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
- The LAN status page is read-only and shows no secrets. The setup form only
  answers on the hotspot interface.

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
g++ -std=c++17 -fsanitize=address,undefined -I../main test_record.cpp ../main/record.cpp -o t && ./t

# full end-to-end in QEMU: real firmware + real cloud-api + fake TLS-350
CLOUD_DATABASE_URL=postgresql://...throwaway... python3 test/qemu/run_e2e.py
```

The QEMU test covers: provisioning over the console, upload and decode,
cloud config push, the cloud going down and coming back with no gaps in the
data, a good OTA, a bad OTA rolling back, and the bad version not being
retried. It uses the QEMU board profile (emulated Ethernet, plain HTTP to
the host). Never flash that build to hardware.

## Console commands (USB serial, 115200)

```
status                              cloud / network / polling / buffer state
cloud <url> <device_id> <token>     cloud credentials
wifi "<ssid>" ["<password>"]        WiFi (backup in auto mode);  wifi off
net auto|eth|wifi                   network mode
poll <s> | upload <s>               intervals
cmds I20100 [I20200 ...]            report commands (I-reports only)
baud 9600                           console baud (reboot to apply)
pollnow | uploadnow | ota           do it now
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
  dashboard. It's viewed in the cloud portal, plus the board's read-only
  status page.
