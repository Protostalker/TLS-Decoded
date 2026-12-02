#!/usr/bin/env python3
"""
End-to-end test: real firmware in Espressif's ESP32 QEMU, real cloud-api
on Postgres, and a fake TLS-350 console on the emulated UART2.

Covers: provisioning over the USB console, polling + upload + server-side
decode, cloud config push, serial diagnostics (Poll now from the cloud with
fast check-in, Serial scan, the loopback error code from a console that
echoes, the LAN page's /poll /scan /diag.json routes and their guards),
Ethernet static IP (console static, a bad cloud push that reverts, fallback
keeping DHCP when it works),
offline buffering (cloud down, then back: no gaps), a good OTA update
(0.1.0 -> 0.1.1, self-test, marked valid), and a bad OTA (0.1.2 never
validates -> automatic rollback to 0.1.1).

QEMU's UART model ignores the baud rate, so every scan combination answers
here: the scan case checks the table, the restore of the configured
settings and that only the configured I-report was sent. Finding the right
baud on real hardware is a bench test (see firmware/esp32/README.md).

Needs: ESP-IDF 5.3 environment active (idf.py, esptool.py, qemu-system-xtensa),
a throwaway Postgres DB, and cloud-api's Python deps (set CLOUD_PYTHON to the
interpreter that has them if the IDF venv is first on PATH).

  CLOUD_DATABASE_URL=postgresql://tls_cloud@127.0.0.1:55432/tls_decoded_cloud \
  python3 firmware/esp32/test/qemu/run_e2e.py
"""
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
FW_DIR = os.path.abspath(os.path.join(HERE, "..", ".."))
REPO = os.path.abspath(os.path.join(FW_DIR, "..", ".."))
CLOUD_DIR = os.path.join(REPO, "cloud", "cloud-api")
WORK = os.environ.get("E2E_WORK", "/tmp/tls_edge_e2e")
API = "http://127.0.0.1:8100"
UART0_PORT, UART2_PORT = 5554, 5555
LAN_PORT = 8181   # host port forwarded to the device's web UI (port 80)
EFUSE = bytes.fromhex(
    "00000000000000000000000000800000000000000000100000000000000000000000000000000000"
    "00000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "00000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "00000000")

REPORT = ("\x01\r\nI20100\r\r\nNOV 24, 2026  3:00 PM\r\r\n\r\r\n881283 SM SERVICE ST\r\r\n16435 S. FIGUEROA ST\r\r\n"
          "GARDENA CA 90248    \r\r\n310 532-5663        \r\r\n\r\r\nIN-TANK INVENTORY       \r\r\n\r\r\n"
          "TANK PRODUCT             VOLUME TC VOLUME   ULLAGE   HEIGHT    WATER     TEMP\r\r\n"
          "  1  UNLEADED              {v:4d}      8842     3108    66.48     0.00    73.13\r\r\n"
          "  2  SUPER                 3179      3146     8584    29.97     0.00    74.28\r\r\n"
          "  3  DIESEL               10368     10306     1664    76.93     0.00    73.28\r\n\r\n&&FA1C\x03")


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def build(version, extra=None):
    d = os.path.join(WORK, f"fw_{version}")
    if os.path.exists(os.path.join(d, "build", "tls_edge.bin")):
        return d
    shutil.copytree(FW_DIR, d, ignore=shutil.ignore_patterns("build", "sdkconfig", "test"), dirs_exist_ok=True)
    with open(os.path.join(d, "version.txt"), "w") as f:
        f.write(version + "\n")
    defaults = open(os.path.join(HERE, "qemu.defaults")).read() + (extra or "")
    with open(os.path.join(d, "qemu.defaults"), "w") as f:
        f.write(defaults)
    env = dict(os.environ, IDF_COMPONENT_MANAGER="0")
    log(f"building firmware {version}{' (never-validate)' if extra else ''}...")
    subprocess.run(["idf.py", "-D", "SDKCONFIG_DEFAULTS=sdkconfig.defaults;qemu.defaults", "set-target", "esp32"],
                   cwd=d, env=env, check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["idf.py", "build"], cwd=d, env=env, check=True, stdout=subprocess.DEVNULL)
    return d


def merged_flash(build_dir, out):
    bdir = os.path.join(build_dir, "build")
    subprocess.run(["esptool.py", "--chip", "esp32", "merge_bin", "--fill-flash-size", "4MB", "-o", out,
                    "@flash_args"], cwd=bdir, check=True, stdout=subprocess.DEVNULL)


class Api:
    def __init__(self):
        self.token = None

    def req(self, method, path, body=None, headers=None, raw=None, ctype="application/json"):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        h = {"Content-Type": ctype} if data is not None else {}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        h.update(headers or {})
        r = urllib.request.Request(API + path, data=data, method=method, headers=h)
        with urllib.request.urlopen(r, timeout=30) as resp:
            return json.loads(resp.read() or b"null")

    def upload_fw(self, path, channel="dev"):
        boundary = "----e2eboundary"
        data = open(path, "rb").read()
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"channel\"\r\n\r\n{channel}\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"fw.bin\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n".encode() + data + b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
        return self.req("POST", "/api/admin/firmware", raw=b"".join(parts), ctype=f"multipart/form-data; boundary={boundary}")


class CloudProc:
    def __init__(self, db_url):
        self.db_url = db_url
        self.p = None

    def start(self):
        env = dict(os.environ, CLOUD_DATABASE_URL=self.db_url, FIRMWARE_DIR=os.path.join(WORK, "fw_store"),
                   ADMIN_EMAIL="admin@example.com", ADMIN_PASSWORD="e2e-password-1",
                   LICENSE_SERVER_URL="http://127.0.0.1:9")
        py = os.environ.get("CLOUD_PYTHON", sys.executable)   # cloud-api deps, not the IDF venv
        self.p = subprocess.Popen([py, "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8100",
                                   "--log-level", "warning"], cwd=CLOUD_DIR, env=env,
                                  stdout=open(os.path.join(WORK, "cloud.log"), "a"), stderr=subprocess.STDOUT)
        for _ in range(60):
            try:
                urllib.request.urlopen(API + "/api/health", timeout=2)
                return
            except Exception:
                time.sleep(0.5)
        raise RuntimeError("cloud-api did not start (see cloud.log)")

    def stop(self):
        if self.p:
            self.p.terminate()
            self.p.wait(10)
            self.p = None


class Uart0:
    """Device console: collect log lines, send commands."""
    def __init__(self):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", UART0_PORT))
        self.srv.listen(1)
        self.conn = None
        self.buf = ""
        self.lock = threading.Lock()
        self.logf = open(os.path.join(WORK, "device.log"), "a")
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            c, _ = self.srv.accept()
            self.conn = c
            while True:
                try:
                    d = c.recv(4096)
                except OSError:
                    break
                if not d:
                    break
                s = d.decode("latin-1")
                self.logf.write(s)
                self.logf.flush()
                with self.lock:
                    self.buf += s

    def send(self, line):
        for ch in line + "\r":
            self.conn.sendall(ch.encode())
            time.sleep(0.01)

    def wait_for(self, text, timeout):
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                if text in self.buf:
                    return True
            time.sleep(0.2)
        return False

    def clear(self):
        with self.lock:
            self.buf = ""


class FakeConsole:
    """TLS-350 on UART2: answers SOH+I20100 with an inventory report.
    mode "echo" behaves like a 2-3 loopback jumper (sends every byte back).
    Every command received is logged in `commands`."""
    def __init__(self):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", UART2_PORT))
        self.srv.listen(1)
        self.polls = 0
        self.volume = 8900
        self.mode = "normal"
        self.commands = []
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            c, _ = self.srv.accept()
            buf = b""
            while True:
                try:
                    d = c.recv(256)
                except OSError:
                    break
                if not d:
                    break
                if self.mode == "echo":
                    c.sendall(d)
                    if b"\x01" in d:
                        self.commands.append(d[d.index(b"\x01") + 1:].decode("latin-1"))
                    continue
                buf += d
                if b"\x01" in buf and len(buf) - buf.rindex(b"\x01") >= 7:
                    self.commands.append(buf[buf.rindex(b"\x01") + 1:].decode("latin-1"))
                if b"\x01" in buf and buf.endswith(b"I20100"):
                    self.polls += 1
                    self.volume -= 7   # slow sales
                    c.sendall(REPORT.format(v=self.volume).encode("latin-1"))
                    buf = b""
                elif len(buf) > 64:
                    buf = b""


REBOOT_MARKERS = ("rebooting into", "rolling back", "Reboot requested by the cloud", "Rebooting...")


class Qemu:
    """QEMU process. A firmware-initiated reboot is turned into a full
    emulator restart (a power-on reset): on real silicon esp_restart() resets
    every digital peripheral including the Ethernet MAC, but QEMU's openeth
    model keeps in-flight DMA state across a soft reset and the next boot
    can hang in Ethernet init (seen right after an OTA download)."""
    def __init__(self, flash, uart0):
        self.flash, self.uart0, self.p, self.restarts = flash, uart0, None, 0
        threading.Thread(target=self._watch, daemon=True).start()

    def start(self):
        self.uart0.clear()
        self.p = qemu(self.flash)

    def stop(self):
        if self.p:
            self.p.terminate()
            self.p.wait(10)
            self.p = None

    def _watch(self):
        # Cut power the moment the firmware announces a reboot: every marker
        # is logged after its flash writes (otadata / NVS) and before the
        # esp_restart() call, so nothing is lost, and the emulator never
        # takes the soft-reset path that hangs.
        while True:
            time.sleep(0.05)
            if not self.p:
                continue
            with self.uart0.lock:
                hit = any(m in self.uart0.buf for m in REBOOT_MARKERS)
            if hit:
                log("  (device rebooting: power-cycling the emulator)")
                self.stop()
                self.restarts += 1
                self.start()


def qemu(flash):
    efuse = os.path.join(WORK, "efuse.bin")
    with open(efuse, "wb") as f:
        f.write(EFUSE)
    args = ["qemu-system-xtensa", "-M", "esp32", "-m", "4M", "-nographic",
            "-drive", f"file={flash},if=mtd,format=raw",
            "-drive", f"file={efuse},if=none,format=raw,id=efuse",
            "-global", "driver=nvram.esp32.efuse,property=drive,value=efuse",
            "-global", "driver=timer.esp32.timg,property=wdt_disable,value=true",
            "-nic", f"user,model=open_eth,hostfwd=tcp:127.0.0.1:{LAN_PORT}-:80",
            "-serial", f"tcp:127.0.0.1:{UART0_PORT}", "-serial", "null", "-serial", f"tcp:127.0.0.1:{UART2_PORT}",
            "-monitor", "none"]
    return subprocess.Popen(args, stdout=open(os.path.join(WORK, "qemu.log"), "a"), stderr=subprocess.STDOUT)


def lan(method, path, headers=None):
    """Request to the device's LAN web UI; returns (status, parsed JSON or None)."""
    r = urllib.request.Request(f"http://127.0.0.1:{LAN_PORT}{path}", method=method, headers=headers or {},
                               data=b"" if method == "POST" else None)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            body = resp.read()
            return resp.status, (json.loads(body) if body[:1] in (b"{", b"[") else None)
    except urllib.error.HTTPError as e:
        return e.code, None


def wait(cond, timeout, what, every=2):
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(every)
    raise AssertionError(f"timed out waiting for: {what}")


def main():
    db_url = os.environ["CLOUD_DATABASE_URL"]
    os.makedirs(WORK, exist_ok=True)
    for f in ("device.log", "cloud.log", "qemu.log"):
        open(os.path.join(WORK, f), "w").close()

    base = build("0.1.0")
    good = build("0.1.1")
    bad = build("0.1.2", "CONFIG_TLS_EDGE_TEST_NEVER_VALIDATE=y\n")
    flash = os.path.join(WORK, "flash.bin")
    merged_flash(base, flash)

    cloud = CloudProc(db_url)
    cloud.start()
    api = Api()
    api.token = api.req("POST", "/api/auth/login", {"email": "admin@example.com", "password": "e2e-password-1"})["token"]
    cust = api.req("POST", "/api/admin/customers", {"name": f"E2E {time.time():.0f}"})
    sid = api.req("POST", "/api/admin/stations", {"customer_id": cust["id"], "name": "QEMU station"})["station_id"]
    created = api.req("POST", "/api/admin/devices", {"name": "qemu", "station_id": sid, "channel": "dev"})
    dev, token = created["device"], created["token"]
    api.req("PATCH", f"/api/admin/devices/{dev['id']}", {"config": {"poll_interval_s": 30, "upload_interval_s": 10}})
    log(f"provisioned {dev['device_id']} on station {sid}")

    def device():
        return next(d for d in api.req("GET", "/api/admin/devices") if d["id"] == dev["id"])

    con = FakeConsole()
    u0 = Uart0()
    q = Qemu(flash, u0)
    q.start()
    try:
        assert u0.wait_for("Type 'help'", 90), "device did not boot (see device.log)"
        log("device booted 0.1.0; provisioning over the USB console")
        u0.send(f"cloud http://10.0.2.2:8100 {dev['device_id']} {token}")
        assert u0.wait_for("Saved cloud settings", 20)

        # A. upload + decode + config push
        d = wait(lambda: (lambda x: x if x["fw_version"] == "0.1.0" and x["last_reading_at"] else None)(device()),
                 180, "first decoded reading from the device")
        log(f"A ok: readings arriving, net={d['heartbeat'].get('net')} buffer={d['heartbeat'].get('buffer_depth')}")
        wait(lambda: device()["device_config_version"] == device()["config_version"], 60, "config push applied")
        log("A ok: cloud config (poll 30 s / upload 10 s) applied on the device")

        # A2. Poll now from the cloud: one-shot action + fast check-in
        def newest_raw(after, include_scans=False):
            rows = api.req("GET", f"/api/admin/devices/{dev['id']}/raw?limit=20&include_scans={str(include_scans).lower()}")
            return [r for r in rows if r["id"] > after]
        base_id = max(r["id"] for r in api.req("GET", f"/api/admin/devices/{dev['id']}/raw?limit=1"))
        t0 = time.time()
        d = api.req("POST", f"/api/admin/devices/{dev['id']}/poll-now")
        assert d["poll_pending"] and d["fast_until"], d
        fresh = wait(lambda: newest_raw(base_id), 60, "Poll now result from the cloud", every=1)
        r0 = fresh[-1]
        assert r0["error_code"] == "ok" and r0["diag"]["uart"] == "9600-8-N-1" and r0["diag"]["tx_hex"] == "01 49 32 30 31 30 30", r0
        assert r0["diag"]["rx_len"] > 400 and r0["diag"]["frame_err"] == 0 and r0["diag"]["echo"] is False
        log(f"A2 ok: Poll now from the cloud -> result in Admin after {time.time() - t0:.0f}s ({r0['diag']['rx_len']} bytes)")

        # A3. LAN page routes and guards (local_actions is on for dev devices)
        st, dj = lan("GET", "/diag.json")
        assert st == 200 and dj["local_actions"] is True and dj["last_poll"]["error_code"] == "ok", (st, dj and dj.get("last_poll"))
        assert dj["last_poll"]["raw_hex"].startswith("01 0D 0A") and "IN-TANK INVENTORY" in dj["last_poll"]["raw_text"]
        assert "uart_errs_total" in dj and len(dj["recent"]) >= 1
        assert lan("POST", "/poll")[0] == 403, "POST without X-TLS-Edge must be refused"
        st, _ = lan("POST", "/poll", {"X-TLS-Edge": "1"})
        if st == 429:   # the cloud Poll now above may be < 10 s ago
            time.sleep(10)
            st, _ = lan("POST", "/poll", {"X-TLS-Edge": "1"})
        assert st == 202, st
        t0 = time.time()
        assert lan("POST", "/poll", {"X-TLS-Edge": "1"})[0] == 429, "second poll within 10 s must be rate-limited"
        polls_before = len(dj["recent"])
        wait(lambda: len(lan("GET", "/diag.json")[1]["recent"]) > polls_before, 20, "LAN Poll now result on /diag.json", every=1)
        log(f"A3 ok: LAN Poll now visible on /diag.json after {time.time() - t0:.0f}s; header guard and rate limit work")

        # A4. loopback: a console that echoes -> error_code loopback
        con.mode = "echo"
        base_id = max(r["id"] for r in api.req("GET", f"/api/admin/devices/{dev['id']}/raw?limit=1"))
        time.sleep(10)   # stay clear of the poll rate limit
        api.req("POST", f"/api/admin/devices/{dev['id']}/poll-now")
        fresh = wait(lambda: [r for r in newest_raw(base_id) if r["error_code"] == "loopback"], 90, "loopback reading", every=1)
        lb = fresh[0]
        assert lb["diag"]["echo"] is True and lb["serial_ok"] is False and "echoed" in (lb["serial_error"] or ""), lb
        con.mode = "normal"
        log(f"A4 ok: echoing console classified as loopback ({lb['diag']['rx_len']} bytes, attempt {lb['diag']['attempt']})")

        # A5. serial scan from the cloud
        con.commands.clear()
        api.req("POST", f"/api/admin/devices/{dev['id']}/serial-scan")
        t0 = time.time()
        scans = wait(lambda: api.req("GET", f"/api/admin/devices/{dev['id']}/scans"), 300, "serial scan result", every=3)
        sc = scans[0]
        table = sc["diag"]["scan"]
        assert len(table) == 15 and {x["uart"] for x in table} >= {"1200-8-N-1", "9600-7-E-1", "19200-7-O-1"}, table
        assert sc["diag"]["best"] and sc["serial_ok"], sc
        # QEMU models UART timing but never corrupts data, so with the line
        # settled between combinations every one must get the whole report
        # (at 1200 baud it takes ~4 s, longer than the 3 s first-byte limit).
        not_clean = [x for x in table if x["error_code"] != "ok" or x["rx_len"] != 492]
        assert not not_clean, f"spill-over or truncation between scan combinations: {not_clean}"
        scan_cmds = [c for c in con.commands]
        assert scan_cmds and set(scan_cmds) == {"I20100"}, f"scan sent something other than the configured I-report: {set(scan_cmds)}"
        # settings restored: the next poll runs at the configured 9600-8-N-1
        base_id = max(r["id"] for r in api.req("GET", f"/api/admin/devices/{dev['id']}/raw?limit=1&include_scans=false"))
        time.sleep(10)
        api.req("POST", f"/api/admin/devices/{dev['id']}/poll-now")
        after = wait(lambda: newest_raw(base_id), 90, "poll after scan", every=1)
        assert after[-1]["diag"]["uart"] == "9600-8-N-1" and after[-1]["error_code"] == "ok", after[-1]
        log(f"A5 ok: scan of 15 combinations in {time.time() - t0:.0f}s, best {sc['diag']['best']}, "
            f"{len(scan_cmds)} commands all I20100, settings restored to 9600-8-N-1")

        # A6. local_actions off -> LAN POST routes 403, buttons hidden
        api.req("PATCH", f"/api/admin/devices/{dev['id']}", {"config": {"local_actions": False}})
        wait(lambda: lan("GET", "/diag.json")[1]["local_actions"] is False, 60, "local_actions off applied")
        assert lan("POST", "/poll", {"X-TLS-Edge": "1"})[0] == 403 and lan("POST", "/scan", {"X-TLS-Edge": "1"})[0] == 403
        page = urllib.request.urlopen(f"http://127.0.0.1:{LAN_PORT}/", timeout=20).read().decode()
        assert "id=actions style='margin:14px 0;display:none'" in page
        api.req("PATCH", f"/api/admin/devices/{dev['id']}", {"config": {"local_actions": None}})
        log("A6 ok: with local_actions off the LAN POST routes return 403 and the buttons are hidden")

        # A7. Ethernet static IP (0.2.1): console static, a bad cloud push
        # that reverts by itself, and fallback keeping DHCP when it works.
        def hb():
            return device()["heartbeat"] or {}

        def eth_is(src, ip):
            h = hb()
            return h.get("ip") == ip and (h.get("eth") or {}).get("ip_source") == src and h.get("net") == "eth"
        u0.send("ip static 10.0.2.20 255.255.255.0 10.0.2.2")
        assert u0.wait_for("Ethernet IP: static 10.0.2.20", 10)
        wait(lambda: eth_is("static", "10.0.2.20"), 60, "uploads over the static address")
        log("A7 ok: static 10.0.2.20 set over the console; uploads continue")
        api.req("PATCH", f"/api/admin/devices/{dev['id']}", {"config": {
            # a different subnet: the cloud (10.0.2.2) is unreachable from it
            "eth_ip_mode": "static", "static_ip": "192.168.77.20", "static_mask": "24", "static_gw": "192.168.77.1"}})
        t0 = time.time()
        assert u0.wait_for("Ethernet static IP 192.168.77.20", 60), "cloud-pushed static IP not applied"
        assert u0.wait_for("never reached the cloud; reverting", 300), "bad cloud-pushed IP was not reverted"
        # a fresh heartbeat (sent after the revert) shows both
        wait(lambda: eth_is("static", "10.0.2.20") and "192.168.77.20" in ((hb().get("eth") or {}).get("ip_reverted") or ""),
             90, "back on the previous static address, revert reported")
        # drop the cloud override so later config pushes don't re-try it
        api.req("PATCH", f"/api/admin/devices/{dev['id']}", {"config": {k: None for k in (
            "eth_ip_mode", "static_ip", "static_mask", "static_gw", "static_dns")}})
        log(f"A7 ok: unreachable cloud-pushed static IP reverted after {time.time() - t0:.0f}s, uploads back")
        u0.send("ip fallback 10.0.2.21 255.255.255.0 10.0.2.2")
        assert u0.wait_for("Ethernet IP: fallback", 10)
        time.sleep(40)   # longer than the 30 s fallback window: DHCP answers here, so DHCP must stay
        wait(lambda: eth_is("dhcp", "10.0.2.15"), 60, "fallback mode keeps the DHCP lease")
        u0.send("ip dhcp")
        assert u0.wait_for("Ethernet IP: dhcp", 10)
        log("A7 ok: fallback mode keeps DHCP when DHCP works; back to plain DHCP")

        # B. offline buffering: cloud down ~75 s (>= 2 polls), then back
        polls_before = con.polls
        # gaps are checked from here on (the scan above pauses scheduled polls on purpose)
        id_before_b = max(r["id"] for r in api.req("GET", f"/api/admin/devices/{dev['id']}/raw?limit=1&include_scans=false"))
        cloud.stop()
        t_down = time.time()
        log("B: cloud stopped")
        wait(lambda: con.polls >= polls_before + 2, 120, "device keeps polling while offline")
        cloud.start()
        log(f"B: cloud back after {time.time() - t_down:.0f}s; device polled {con.polls - polls_before}x while offline")
        offline_polls = con.polls - polls_before

        def drained():
            rows = api.req("GET", f"/api/admin/devices/{dev['id']}/raw?limit=50&include_scans=false")
            n = sum(1 for r in rows if r["id"] > id_before_b and r["serial_ok"])
            return n >= offline_polls and device()["heartbeat"].get("buffer_depth") == 0
        wait(drained, 120, "buffered readings uploaded after reconnect")
        raw = api.req("GET", f"/api/admin/devices/{dev['id']}/raw?limit=200&include_scans=false")
        times = sorted(time.mktime(time.strptime(r["captured_at"][:19], "%Y-%m-%dT%H:%M:%S"))
                       for r in raw if r["serial_ok"] and r["id"] >= id_before_b)
        gaps = [b - a for a, b in zip(times, times[1:])]
        assert all(r["decode_ok"] for r in raw if r["serial_ok"]), "some readings failed to decode"
        assert max(gaps) < 50, f"gap in data during outage: {max(gaps):.0f}s"
        log(f"B ok: {len(times)} readings, largest gap {max(gaps):.0f}s (poll interval 30s), all decoded")

        # C. good OTA 0.1.0 -> 0.1.1
        api.upload_fw(os.path.join(good, "build", "tls_edge.bin"), "dev")
        api.req("POST", f"/api/admin/devices/{dev['id']}/request-ota-check")
        log("C: published 0.1.1 on dev, requested check")
        d = wait(lambda: (lambda x: x if x["fw_version"] == "0.1.1" and (x["last_ota_result"] or {}).get("result") == "updated" else None)(device()),
                 400, "device updated to 0.1.1 and passed self-test", every=5)
        log(f"C ok: OTA result {d['last_ota_result']}")

        # D. bad OTA 0.1.1 -> 0.1.2 (never validates) -> rollback to 0.1.1
        api.upload_fw(os.path.join(bad, "build", "tls_edge.bin"), "dev")
        api.req("POST", f"/api/admin/devices/{dev['id']}/request-ota-check")
        log("D: published 0.1.2 (never-validate build), requested check")
        assert u0.wait_for("Running 0.1.2", 400), "device never booted 0.1.2"
        log("D: device is running 0.1.2 pending verify; waiting for the self-test deadline")
        d = wait(lambda: (lambda x: x if x["fw_version"] == "0.1.1" and (x["last_ota_result"] or {}).get("result") == "rolled_back" else None)(device()),
                 400, "automatic rollback to 0.1.1", every=5)
        log(f"D ok: rolled back, OTA result {d['last_ota_result']}")

        # E. the rolled-back release must not be retried on scheduled checks
        u0.send("reboot")   # scheduled check runs ~2 min after boot
        assert u0.wait_for("Skipping 0.1.2", 300), "device retried the rolled-back release on a scheduled check"
        assert device()["fw_version"] == "0.1.1"
        log("E ok: scheduled check skips the rolled-back 0.1.2")
        log("ALL E2E CHECKS PASSED")
    finally:
        q.stop()
        cloud.stop()


if __name__ == "__main__":
    main()
