"""
End-to-end test of the ESP32 edge-device endpoints against a real Postgres.

    CLOUD_DATABASE_URL=postgresql://tls_cloud@127.0.0.1:55432/tls_decoded_cloud \
    FIRMWARE_DIR=/tmp/fw pytest -q tests/test_devices_integration.py

Skipped when CLOUD_DATABASE_URL isn't set. Uses a throwaway database:
it creates customers/stations/devices/firmware and doesn't clean up,
so drop and recreate the database between runs.
"""
import base64
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if not os.environ.get("CLOUD_DATABASE_URL"):
    pytest.skip("CLOUD_DATABASE_URL not set", allow_module_level=True)

os.environ.setdefault("ADMIN_EMAIL", "admin@example.com")
os.environ.setdefault("ADMIN_PASSWORD", "test-password-123")
os.environ.setdefault("LICENSE_SERVER_URL", "http://127.0.0.1:9")  # unreachable on purpose

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402

I20100 = ("\x01\r\nI20100\r\r\nNOV 22, 2026  9:50 AM\r\r\n\r\r\n881283 SM SERVICE ST\r\r\n16435 S. FIGUEROA ST\r\r\n"
          "GARDENA CA 90248    \r\r\n310 532-5663        \r\r\n\r\r\nIN-TANK INVENTORY       \r\r\n\r\r\n"
          "TANK PRODUCT             VOLUME TC VOLUME   ULLAGE   HEIGHT    WATER     TEMP\r\r\n"
          "  1  UNLEADED              {v1}      8842     3108    66.48     0.00    73.13\r\r\n"
          "  2  SUPER                 3179      3146     8584    29.97     0.00    74.28\r\r\n"
          "  3  DIESEL               10368     10306     1664    76.93     0.00    73.28\r\n\r\n&&FA1C\x03")


def _b64(s: str) -> str:
    return base64.b64encode(s.encode("latin-1")).decode()


def _fake_image(version: str) -> bytes:
    img = bytearray(4096)
    img[0] = 0xE9
    img[32:36] = (0xABCD5432).to_bytes(4, "little")
    img[48:48 + len(version)] = version.encode()
    return bytes(img)


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        r = c.post("/api/auth/login", json={"email": os.environ["ADMIN_EMAIL"], "password": os.environ["ADMIN_PASSWORD"]})
        assert r.status_code == 200, r.text
        token = r.json().get("token") or r.json().get("session_token")
        if token:
            c.headers["Authorization"] = f"Bearer {token}"
        yield c


def _station(client) -> int:
    cust = client.post("/api/admin/customers", json={"name": f"EdgeTest {time.time()}"}).json()
    st = client.post("/api/admin/stations", json={"customer_id": cust["id"], "name": "ESP32 shadow"}).json()
    return st["station_id"]


def test_full_flow(client):
    sid = _station(client)

    r = client.post("/api/admin/devices", json={"name": "bench", "station_id": sid, "channel": "dev"})
    assert r.status_code == 200, r.text
    dev, token = r.json()["device"], r.json()["token"]
    h = {"X-Device-Id": dev["device_id"], "X-Device-Token": token}

    # bad token
    assert client.post(f"/ingest/device/{dev['device_id']}", headers={**h, "X-Device-Token": "nope"},
                       json={"boot": 1, "uptime_ms": 1, "fw_version": "0.1.0"}).status_code == 401

    now = int(time.time())
    body = {
        "boot": 3, "uptime_ms": 600_000, "fw_version": "0.1.0", "config_version": 0,
        "heartbeat": {"free_heap": 123456, "net": "eth"},
        "readings": [
            {"boot": 3, "seq": 1, "ts": now - 600, "uptime_ms": 0, "cmd": "I20100", "raw_b64": _b64(I20100.format(v1=" 8924")), "duration_ms": 900},
            # unsynced clock: time from uptime
            {"boot": 3, "seq": 2, "ts": 0, "uptime_ms": 300_000, "cmd": "I20100", "raw_b64": _b64(I20100.format(v1=" 8800"))},
            # delivery: +2500 gal
            {"boot": 3, "seq": 3, "ts": now - 60, "uptime_ms": 540_000, "cmd": "I20100", "raw_b64": _b64(I20100.format(v1="11300"))},
            # serial failure
            {"boot": 3, "seq": 4, "ts": now - 30, "uptime_ms": 570_000, "cmd": "I20100", "ok": False, "error": "timeout waiting for ETX"},
        ],
    }
    r = client.post(f"/ingest/device/{dev['device_id']}", headers=h, json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert len(out["acked"]) == 4
    assert out["config"]["commands"] == ["I20100"]  # device was behind on config

    # retry same batch: idempotent
    r2 = client.post(f"/ingest/device/{dev['device_id']}", headers=h, json=body)
    assert len(r2.json()["acked"]) == 4

    from database import SessionLocal
    from sqlalchemy import text
    db = SessionLocal()
    n = db.execute(text("SELECT count(*) FROM cloud_readings WHERE station_id=:s"), {"s": sid}).scalar()
    assert n == 9, n  # 3 good reports x 3 tanks
    tanks = db.execute(text("SELECT local_id, name, capacity_gallons FROM cloud_tanks WHERE station_id=:s ORDER BY local_id"), {"s": sid}).fetchall()
    assert [t.local_id for t in tanks] == [1, 2, 3] and tanks[0].name == "Unleaded" and tanks[0].capacity_gallons == 12032
    deliv = db.execute(text("SELECT gallons_received FROM cloud_delivery_events WHERE station_id=:s"), {"s": sid}).fetchall()
    assert len(deliv) == 1 and abs(deliv[0][0] - 2500) < 1
    logs = db.execute(text("SELECT success FROM cloud_poll_log WHERE station_id=:s"), {"s": sid}).fetchall()
    assert sorted(x[0] for x in logs) == [False, True, True, True]
    addr = db.execute(text("SELECT address FROM stations WHERE id=:s"), {"s": sid}).scalar()
    assert addr and "FIGUEROA" in addr
    db.close()

    # config push: admin changes poll interval -> device gets it on next upload
    r = client.patch(f"/api/admin/devices/{dev['id']}", json={"config": {"poll_interval_s": 120, "wifi_ssid": "Station", "wifi_pass": "secret"}})
    assert r.status_code == 200 and r.json()["config"]["wifi_pass"] == "********"
    r = client.post(f"/ingest/device/{dev['device_id']}", headers=h,
                    json={"boot": 3, "uptime_ms": 700_000, "fw_version": "0.1.0", "config_version": out["config_version"]})
    cfg = r.json()["config"]
    assert cfg["poll_interval_s"] == 120 and cfg["wifi_pass"] == "secret"
    assert client.patch(f"/api/admin/devices/{dev['id']}", json={"config": {"commands": ["S60200"]}}).status_code == 400

    # firmware: upload a new version on dev, device sees it, downloads, sha matches
    V = f"0.2.{int(time.time()) % 100000}"
    r = client.post("/api/admin/firmware", files={"file": ("x.bin", _fake_image(V))}, data={"channel": "dev"})
    assert r.status_code == 200, r.text
    rel = r.json()
    assert rel["version"] == V
    assert client.post("/api/admin/firmware", files={"file": ("x.bin", _fake_image(V))},
                       data={"version": "9.9.9"}).status_code == 400  # mismatch
    r = client.get("/ingest/firmware/latest", params={"version": "0.1.0"}, headers=h)
    assert r.json()["update"] is True and r.json()["version"] == V
    dl = client.get(r.json()["url"], headers=h)
    import hashlib
    assert dl.status_code == 200 and hashlib.sha256(dl.content).hexdigest() == rel["sha256"]
    assert client.get("/ingest/firmware/latest", params={"version": V}, headers=h).json()["update"] is False

    # a stable-channel device does not see a dev release until promoted
    r = client.patch(f"/api/admin/devices/{dev['id']}", json={"channel": "stable"})
    assert client.get("/ingest/firmware/latest", params={"version": "0.1.0"}, headers=h).json()["update"] is False
    client.patch(f"/api/admin/firmware/{rel['id']}", json={"channel": "stable"})
    assert client.get("/ingest/firmware/latest", params={"version": "0.1.0"}, headers=h).json()["update"] is True

    # admin "check now" + reboot actions
    client.post(f"/api/admin/devices/{dev['id']}/request-ota-check")
    client.post(f"/api/admin/devices/{dev['id']}/reboot")
    r = client.post(f"/ingest/device/{dev['device_id']}", headers=h, json={"boot": 3, "uptime_ms": 800_000, "fw_version": "0.1.0"})
    assert set(r.json()["actions"]) == {"ota_check", "reboot"}

    # listing + raw view
    devs = client.get("/api/admin/devices").json()
    mine = next(d for d in devs if d["id"] == dev["id"])
    assert mine["fw_version"] == "0.1.0" and mine["station_name"] == "ESP32 shadow"
    raw = client.get(f"/api/admin/devices/{dev['id']}/raw").json()
    assert len(raw) == 4 and any(not x["serial_ok"] for x in raw)

    # station update-status relay endpoint (used by sync for the PC updater)
    st_list = client.get("/api/admin/stations").json()
    assert any("update_status" in s for s in st_list)


def test_station_update_status_relay(client):
    cust = client.post("/api/admin/customers", json={"name": f"UpdTest {time.time()}"}).json()
    cred = client.post("/api/admin/stations", json={"customer_id": cust["id"], "name": "PC station"}).json()
    h = {"X-Station-Device-Id": cred["device_id"], "X-Station-Device-Secret": cred["device_secret"]}
    r = client.post("/ingest/update-status", headers=h, json={
        "update_state": "idle", "update_current_version": "v1.4-3-gabc1234", "update_agent_mode": "daemon",
        "not_an_update_key": "dropped"})
    assert r.status_code == 200, r.text
    # cloud force request round trip
    client.post(f"/api/admin/stations/{cred['station_id']}/request-update-check")
    assert client.get("/ingest/update-check-request", headers=h).json()["pending"] is True
    client.post("/ingest/update-check-request/ack", headers=h)
    assert client.get("/ingest/update-check-request", headers=h).json()["pending"] is False
    st = next(s for s in client.get("/api/admin/stations").json() if s["id"] == cred["station_id"])
    assert st["update_status"]["update_current_version"] == "v1.4-3-gabc1234"
    assert "not_an_update_key" not in st["update_status"]


def test_diagnostics_flow(client):
    """Firmware 0.2.0: diag fields, Poll now / Serial scan actions, fast
    check-in, scan storage, local_actions/serial_format config."""
    from database import SessionLocal
    from sqlalchemy import text

    sid = _station(client)
    r = client.post("/api/admin/devices", json={"name": "diag bench", "station_id": sid, "channel": "dev"})
    dev, token = r.json()["device"], r.json()["token"]
    h = {"X-Device-Id": dev["device_id"], "X-Device-Token": token}
    url = f"/ingest/device/{dev['device_id']}"

    def up(fw="0.2.0", cv=None, readings=(), uptime=1000):
        body = {"boot": 9, "uptime_ms": uptime, "fw_version": fw, "readings": list(readings)}
        if cv is not None:
            body["config_version"] = cv
        r = client.post(url, headers=h, json=body)
        assert r.status_code == 200, r.text
        return r.json()

    # 0.1.0 device first: gets the effective config incl. the new keys (ignored by it)
    out = up(fw="0.1.0", cv=0)
    assert out["config"]["local_actions"] is True and out["config"]["serial_format"] == "8N1"
    cv = out["config_version"]
    assert "config" not in up(fw="0.1.0", cv=cv)

    # OTA to 0.2.0: firmware change bumps config_version so the new image gets the full config
    out = up(fw="0.2.0", cv=cv)
    assert out["config_version"] == cv + 1 and out["config"]["local_actions"] is True
    cv = out["config_version"]

    # a 0.2.0 reading with diagnostics (loopback jumper on the bench)
    diag = {"tx_hex": "01 49 32 30 31 30 30", "rx_len": 7, "rx_head_hex": "01 49 32 30 31 30 30", "first_byte_ms": 0,
            "frame_err": 0, "parity_err": 0, "break_cnt": 0, "fifo_ovf": 0, "buf_full": 0, "echo": True,
            "uart": "9600-8-N-1", "attempt": 3}
    now = int(time.time())
    out = up(cv=cv, readings=[{"boot": 9, "seq": 1, "ts": now - 5, "uptime_ms": 900, "cmd": "I20100", "ok": False,
                               "raw_b64": _b64("\x01I20100"), "error": "Heard our own command echoed",
                               "error_code": "loopback", "diag": diag, "duration_ms": 9000}])
    assert len(out["acked"]) == 1
    raw = client.get(f"/api/admin/devices/{dev['id']}/raw").json()
    assert raw[0]["error_code"] == "loopback" and raw[0]["diag"]["echo"] is True and raw[0]["diag"]["uart"] == "9600-8-N-1"
    assert raw[0]["serial_ok"] is False

    # Poll now: one-shot action + fast check-in (config bump, upload every 10 s)
    d = client.post(f"/api/admin/devices/{dev['id']}/poll-now").json()
    assert d["poll_pending"] is True and d["fast_until"]
    assert d["config"]["upload_interval_s"] == 60          # admin view is the stored config, not the fast one
    out = up(cv=cv)
    assert "poll_now" in out["actions"] and out["config_version"] == cv + 1
    assert out["config"]["upload_interval_s"] == 10
    cv = out["config_version"]
    out = up(cv=cv)
    assert "poll_now" not in out["actions"] and "config" not in out   # one-shot, no re-bump while fast
    # a second request inside the window extends it without another bump
    client.post(f"/api/admin/devices/{dev['id']}/poll-now")
    out = up(cv=cv)
    assert out["actions"] == ["poll_now"] and "config" not in out

    # Serial scan
    client.post(f"/api/admin/devices/{dev['id']}/serial-scan")
    assert client.get("/api/admin/devices").json()[-1]["scan_pending"] in (True, False)  # listing works
    out = up(cv=cv)
    assert out["actions"] == ["serial_scan"]
    n_before = SessionLocal().execute(text("SELECT count(*) FROM cloud_readings WHERE station_id=:s"), {"s": sid}).scalar()
    rows = [{"uart": f"{b}-{f[0]}-{f[1]}-{f[2]}", "baud": b, "format": f, "rx_len": 0, "error_code": "no_data", "frame_err": 0}
            for b in (1200, 2400, 4800, 9600, 19200) for f in ("8N1", "7E1", "7O1")]
    rows[9].update(rx_len=1200, error_code="ok")   # 9600 8N1
    scan = {"boot": 9, "seq": 2, "ts": now, "uptime_ms": 950, "cmd": "scan", "ok": True,
            "raw_b64": _b64(I20100.format(v1=" 8924")), "error_code": "ok",
            "diag": {**diag, "echo": False, "scan": rows, "best": "9600-8-N-1", "best_baud": 9600, "best_format": "8N1"}}
    up(cv=cv, readings=[scan])
    db = SessionLocal()
    n_after = db.execute(text("SELECT count(*) FROM cloud_readings WHERE station_id=:s"), {"s": sid}).scalar()
    assert n_after == n_before, "a scan result must never be decoded into tank readings"
    assert db.execute(text("SELECT count(*) FROM cloud_poll_log WHERE station_id=:s"), {"s": sid}).scalar() == 1  # only the loopback poll
    db.close()
    scans = client.get(f"/api/admin/devices/{dev['id']}/scans").json()
    assert len(scans) == 1 and scans[0]["diag"]["best"] == "9600-8-N-1" and len(scans[0]["diag"]["scan"]) == 15
    assert all(x["command"] != "scan" for x in client.get(f"/api/admin/devices/{dev['id']}/raw?include_scans=false").json())
    assert client.post(f"/api/admin/devices/{dev['id']}/redecode").json()["redecoded"] == 0  # scan rows excluded

    # keep only the newest 20 scans
    up(cv=cv, readings=[{**scan, "seq": 100 + i} for i in range(22)])
    assert len(client.get(f"/api/admin/devices/{dev['id']}/scans").json()) == 20

    # fast check-in expiry reverts the device (config bump, normal interval)
    db = SessionLocal()
    db.execute(text("UPDATE edge_devices SET fast_until = now() - interval '1 minute' WHERE id=:i"), {"i": dev["id"]})
    db.commit()
    db.close()
    out = up(cv=cv)
    assert out["config_version"] == cv + 1 and out["config"]["upload_interval_s"] == 60
    cv = out["config_version"]
    assert client.get("/api/admin/devices").json() and \
        next(x for x in client.get("/api/admin/devices").json() if x["id"] == dev["id"])["fast_until"] is None

    # config: apply a scan result, local_actions override, validation
    r = client.patch(f"/api/admin/devices/{dev['id']}", json={"config": {"serial_baud": 4800, "serial_format": "7E1", "local_actions": False}})
    assert r.status_code == 200, r.text
    assert r.json()["config"]["serial_format"] == "7E1" and r.json()["config"]["local_actions"] is False
    out = up(cv=cv)
    assert out["config"]["serial_baud"] == 4800 and out["config"]["serial_format"] == "7E1" and out["config"]["local_actions"] is False
    assert client.patch(f"/api/admin/devices/{dev['id']}", json={"config": {"serial_format": "8N2"}}).status_code == 400
    assert client.patch(f"/api/admin/devices/{dev['id']}", json={"config": {"local_actions": "yes"}}).status_code == 400
    # reset the override -> channel default; moving to stable turns LAN actions off and bumps config
    client.patch(f"/api/admin/devices/{dev['id']}", json={"config": {"local_actions": None}})
    before = next(x for x in client.get("/api/admin/devices").json() if x["id"] == dev["id"])
    assert before["config"]["local_actions"] is True
    after = client.patch(f"/api/admin/devices/{dev['id']}", json={"channel": "stable"}).json()
    assert after["config"]["local_actions"] is False and after["config_version"] == before["config_version"] + 1


def test_ethernet_ip_config(client):
    """Firmware 0.2.1: Ethernet static IP settings are only sent when an admin
    sets them, and are validated like the firmware does."""
    r = client.post("/api/admin/devices", json={"name": "ip bench", "channel": "dev"})
    dev, token = r.json()["device"], r.json()["token"]
    h = {"X-Device-Id": dev["device_id"], "X-Device-Token": token}
    url = f"/ingest/device/{dev['device_id']}"
    out = client.post(url, headers=h, json={"boot": 1, "uptime_ms": 1, "fw_version": "0.2.1", "config_version": 0}).json()
    assert "eth_ip_mode" not in out["config"]   # not set -> never overrides a hotspot-entered static IP

    p = lambda cfg: client.patch(f"/api/admin/devices/{dev['id']}", json={"config": cfg})
    assert p({"eth_ip_mode": "static", "static_ip": "192.168.0.69", "static_mask": "24"}).status_code == 400   # no gateway
    assert p({"eth_ip_mode": "static", "static_ip": "192.168.0.69", "static_mask": "24", "static_gw": "192.168.1.1"}).status_code == 400
    assert p({"eth_ip_mode": "static", "static_ip": "192.168.0.255", "static_mask": "24", "static_gw": "192.168.0.1"}).status_code == 400
    assert p({"eth_ip_mode": "manual"}).status_code == 400
    assert p({"static_ip": "192.168.0.300"}).status_code == 400
    r = p({"eth_ip_mode": "fallback", "static_ip": "192.168.0.69", "static_mask": "255.255.255.0", "static_gw": "192.168.0.1"})
    assert r.status_code == 200, r.text
    # a patch changing one field is validated against the merged settings
    assert p({"static_gw": "10.0.0.1"}).status_code == 400
    assert p({"static_ip": "192.168.0.70"}).status_code == 200
    out = client.post(url, headers=h, json={"boot": 1, "uptime_ms": 2, "fw_version": "0.2.1", "config_version": out["config_version"]}).json()
    assert out["config"]["eth_ip_mode"] == "fallback" and out["config"]["static_ip"] == "192.168.0.70"
    # remove the override
    assert p({k: None for k in ("eth_ip_mode", "static_ip", "static_mask", "static_gw", "static_dns")}).status_code == 200
    d = next(x for x in client.get("/api/admin/devices").json() if x["id"] == dev["id"])
    assert "eth_ip_mode" not in d["config"]
