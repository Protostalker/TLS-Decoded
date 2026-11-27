#!/usr/bin/env python3
"""
End-to-end test: real firmware in Espressif's ESP32 QEMU, real cloud-api
on Postgres, and a fake TLS-350 console on the emulated UART2.

Covers: provisioning over the USB console, polling + upload + server-side
decode, cloud config push, offline buffering (cloud down, then back: no
gaps), a good OTA update (0.1.0 -> 0.1.1, self-test, marked valid), and a
bad OTA (0.1.2 never validates -> automatic rollback to 0.1.1).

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
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
FW_DIR = os.path.abspath(os.path.join(HERE, "..", ".."))
REPO = os.path.abspath(os.path.join(FW_DIR, "..", ".."))
CLOUD_DIR = os.path.join(REPO, "cloud", "cloud-api")
WORK = os.environ.get("E2E_WORK", "/tmp/tls_edge_e2e")
API = "http://127.0.0.1:8100"
UART0_PORT, UART2_PORT = 5554, 5555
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
    """TLS-350 on UART2: answers SOH+I20100 with an inventory report."""
    def __init__(self):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", UART2_PORT))
        self.srv.listen(1)
        self.polls = 0
        self.volume = 8900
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
                buf += d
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
            "-nic", "user,model=open_eth",
            "-serial", f"tcp:127.0.0.1:{UART0_PORT}", "-serial", "null", "-serial", f"tcp:127.0.0.1:{UART2_PORT}",
            "-monitor", "none"]
    return subprocess.Popen(args, stdout=open(os.path.join(WORK, "qemu.log"), "a"), stderr=subprocess.STDOUT)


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

        # B. offline buffering: cloud down ~75 s (>= 2 polls), then back
        polls_before = con.polls
        cloud.stop()
        t_down = time.time()
        log("B: cloud stopped")
        wait(lambda: con.polls >= polls_before + 2, 120, "device keeps polling while offline")
        cloud.start()
        log(f"B: cloud back after {time.time() - t_down:.0f}s; device polled {con.polls - polls_before}x while offline")
        wait(lambda: device()["heartbeat"].get("buffer_depth") == 0 and
             device()["last_seen_at"] is not None, 120, "buffer drained after reconnect")
        raw = api.req("GET", f"/api/admin/devices/{dev['id']}/raw?limit=200")
        times = sorted(time.mktime(time.strptime(r["captured_at"][:19], "%Y-%m-%dT%H:%M:%S")) for r in raw if r["serial_ok"])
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
