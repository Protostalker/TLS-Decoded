"""
ESP32 edge devices: ingest, remote config, and firmware (OTA) endpoints,
plus the admin API that provisions devices and publishes firmware.

Device-facing routes live under /ingest/ (already proxied by the portal's
nginx, no proxy change needed) and authenticate with two headers:

    X-Device-Id:    tlsd-xxxxxxxx
    X-Device-Token: <token shown once at provisioning>

The device is deliberately dumb (see firmware/esp32/README.md): it uploads
raw console bytes, and everything is decoded here by tls_decode.py, so a
parser change never needs a firmware update.

Device data lands in the same mirrored tables the PC sync path writes
(cloud_tanks / cloud_readings / cloud_poll_log / cloud_delivery_events), so
every existing dashboard works unchanged. Device rows use NEGATIVE local_id
values derived from (timestamp, tank), so they can never collide with a PC
station's positive ids and a retried upload is idempotent.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from auth import client_ip, hash_token, require_admin
from database import get_db
from geocoding import geocode_address
from models import EdgeDevice, EdgeRawReading, FirmwareRelease, Station
from tls_decode import decode

logger = logging.getLogger("cloud-api.devices")

FIRMWARE_DIR = os.environ.get("FIRMWARE_DIR", "/data/firmware")
DELIVERY_JUMP_GALLONS = float(os.environ.get("EDGE_DELIVERY_JUMP_GALLONS", "200"))
DELIVERY_MERGE_MINUTES = int(os.environ.get("EDGE_DELIVERY_MERGE_MINUTES", "120"))
RAW_RETENTION_DAYS = int(os.environ.get("EDGE_RAW_RETENTION_DAYS", "90"))
MAX_RAW_BYTES = 64 * 1024
MAX_BATCH = 50
CHANNELS = ("dev", "pilot", "stable")
CHANNEL_SEES = {"dev": ("dev", "pilot", "stable"), "pilot": ("pilot", "stable"), "stable": ("stable",)}

# Defaults the firmware also compiles in. The cloud only sends overrides
# when an admin changes something (config_version bump).
DEFAULT_CONFIG = {
    "poll_interval_s": 300,
    "upload_interval_s": 60,
    "ota_check_interval_s": 3600,
    "commands": ["I20100"],
    "serial_baud": 9600,
    "serial_timeout_ms": 8000,
    "serial_format": "8N1",
}
SECRET_CONFIG_KEYS = ("wifi_pass",)
# Ethernet addressing (firmware 0.2.1+). Only sent when an admin sets them,
# so a static IP entered on the board's setup hotspot isn't overwritten by a
# cloud default. A pushed change is on trial on the device: it reverts if it
# can't reach the cloud with the new settings within 3 minutes of link time.
IP_CONFIG_KEYS = ("eth_ip_mode", "static_ip", "static_mask", "static_gw", "static_dns")
ALLOWED_CONFIG_KEYS = set(DEFAULT_CONFIG) | {"wifi_ssid", "wifi_pass", "net_mode", "local_actions"} | set(IP_CONFIG_KEYS)
SERIAL_FORMATS = ("8N1", "7E1", "7O1")
SCAN_COMMAND = "scan"            # raw readings holding a serial-scan result (firmware 0.2.0+)
SCANS_KEPT = 20                  # per device
MAX_DIAG_JSON = 16000
FAST_CHECKIN_S = 10              # upload interval while an admin is debugging
FAST_CHECKIN_FOR = timedelta(minutes=15)

ingest_router = APIRouter()
admin_router = APIRouter(dependencies=[Depends(require_admin)])


# ── Helpers ──────────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _semver(v: str) -> tuple:
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+](.*))?$", (v or "").strip())
    if not m:
        return (0, 0, 0, "")
    # A pre-release suffix (1.2.0-rc1) sorts before the plain release.
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), "~" if m.group(4) is None else m.group(4))


def _fast_active(dev: EdgeDevice, now: Optional[datetime] = None) -> bool:
    return bool(dev.fast_until and dev.fast_until > (now or _now()))


def _config_for(dev: EdgeDevice, include_fast: bool = True) -> dict:
    """Effective config for a device. local_actions (LAN page Poll now /
    Serial scan) defaults to on for dev/pilot devices and off for stable,
    unless an admin set it explicitly. include_fast=False gives the stored
    config without the temporary fast check-in (what the admin UI edits)."""
    cfg = dict(DEFAULT_CONFIG)
    cfg["local_actions"] = dev.channel in ("dev", "pilot")
    if dev.config_json:
        try:
            cfg.update(json.loads(dev.config_json))
        except ValueError:
            pass
    if include_fast and _fast_active(dev):
        cfg["upload_interval_s"] = min(int(cfg.get("upload_interval_s") or 60), FAST_CHECKIN_S)
    return cfg


def _start_fast_checkin(dev: EdgeDevice) -> None:
    """Shorten the device's upload interval for FAST_CHECKIN_FOR so a queued
    action reaches it within seconds. The device only takes config with a
    newer config_version, so bump it when fast mode starts; the expiry bump
    happens in device_upload. Re-requesting just extends the window."""
    if not _fast_active(dev):
        dev.config_version = (dev.config_version or 1) + 1
    dev.fast_until = _now() + FAST_CHECKIN_FOR


def verify_edge_device(
    db: Session = Depends(get_db),
    x_device_id: Optional[str] = Header(None),
    x_device_token: Optional[str] = Header(None),
) -> EdgeDevice:
    if not x_device_id or not x_device_token:
        raise HTTPException(status_code=401, detail="Missing device credentials")
    dev = db.query(EdgeDevice).filter(EdgeDevice.device_id == x_device_id).first()
    if not dev or not dev.active:
        raise HTTPException(status_code=401, detail="Unknown or inactive device")
    if not secrets.compare_digest(hash_token(x_device_token), dev.token_hash):
        raise HTTPException(status_code=401, detail="Invalid device token")
    return dev


# ── Ingest ───────────────────────────────────────────────────────────────────

class DeviceReadingIn(BaseModel):
    boot: int = Field(..., description="device boot counter when this reading was taken")
    seq: int = Field(..., description="sequence number within that boot")
    ts: Optional[int] = Field(None, description="unix seconds UTC; omit/0 if the clock wasn't synced")
    uptime_ms: int = 0
    cmd: str
    ok: bool = True
    raw_b64: Optional[str] = None
    error: Optional[str] = None
    duration_ms: Optional[int] = None
    # firmware 0.2.0+ (absent from 0.1.0 devices)
    error_code: Optional[str] = None
    diag: Optional[dict] = None


class DeviceUploadIn(BaseModel):
    boot: int
    uptime_ms: int
    fw_version: str
    config_version: Optional[int] = None
    heartbeat: dict = Field(default_factory=dict)
    readings: list[DeviceReadingIn] = Field(default_factory=list)


@ingest_router.post("/ingest/device/{device_id}")
def device_upload(
    device_id: str,
    body: DeviceUploadIn,
    request: Request,
    db: Session = Depends(get_db),
    dev: EdgeDevice = Depends(verify_edge_device),
):
    if device_id != dev.device_id:
        raise HTTPException(status_code=403, detail="Path device_id doesn't match credentials")
    if len(body.readings) > MAX_BATCH:
        raise HTTPException(status_code=413, detail=f"At most {MAX_BATCH} readings per upload")

    now = _now()
    station = db.query(Station).filter(Station.id == dev.station_id).first() if dev.station_id else None
    acked: list[dict] = []
    any_reading = False
    scans_added = False

    for r in body.readings:
        boot_id = str(r.boot)
        exists = db.query(EdgeRawReading.id).filter(
            EdgeRawReading.device_pk == dev.id, EdgeRawReading.boot_id == boot_id, EdgeRawReading.seq == r.seq,
        ).first()
        if exists:
            acked.append({"boot": r.boot, "seq": r.seq})
            continue

        captured_at, estimated = _capture_time(r, body, now)
        raw_text = None
        if r.raw_b64:
            try:
                raw_bytes = base64.b64decode(r.raw_b64, validate=False)[:MAX_RAW_BYTES]
                raw_text = raw_bytes.decode("latin-1")
            except (ValueError, TypeError):
                raw_text = None

        is_scan = r.cmd == SCAN_COMMAND
        row = EdgeRawReading(
            device_pk=dev.id, station_id=dev.station_id, boot_id=boot_id, seq=r.seq,
            captured_at=captured_at, time_estimated=estimated, command=r.cmd[:16],
            serial_ok=r.ok and (raw_text is not None or is_scan), serial_error=(r.error or None) and r.error[:500],
            duration_ms=r.duration_ms, raw_text=raw_text, received_at=now,
            error_code=(r.error_code or None) and r.error_code[:32], diag_json=_diag_json(r.diag),
        )

        if is_scan:
            # Diagnostic only: never decoded into tanks, never a poll-log entry.
            db.add(row)
            acked.append({"boot": r.boot, "seq": r.seq})
            scans_added = True
            continue

        if station is not None:
            _apply_to_station(db, station, row)
        db.add(row)
        acked.append({"boot": r.boot, "seq": r.seq})
        any_reading = True
        if row.serial_ok and row.decode_ok is not False:
            dev.last_reading_at = captured_at
        if not row.serial_ok or row.decode_ok is False:
            dev.last_error = (row.serial_error or row.decode_error or "")[:500]

    # Heartbeat / registry. A firmware change (OTA) bumps config_version so
    # the new image receives the full effective config, including keys an
    # older image didn't know (e.g. serial_format, local_actions in 0.2.0).
    new_fw = body.fw_version[:32]
    if dev.fw_version and dev.fw_version != new_fw:
        dev.config_version = (dev.config_version or 1) + 1
    dev.fw_version = new_fw
    dev.last_seen_at = now
    dev.last_ip = client_ip(request)
    dev.last_heartbeat_json = json.dumps({**body.heartbeat, "boot": body.boot, "uptime_ms": body.uptime_ms})[:8000]
    if body.config_version is not None:
        dev.device_config_version = body.config_version
    ota = body.heartbeat.get("ota") if isinstance(body.heartbeat, dict) else None
    if isinstance(ota, dict) and ota.get("result"):
        dev.last_ota_result = json.dumps(ota)[:1000]

    actions: list[str] = []
    if dev.ota_check_requested_at:
        actions.append("ota_check")
    if dev.reboot_requested_at:
        actions.append("reboot")
        dev.reboot_requested_at = None  # one-shot: device reboots after this response
    if dev.poll_requested_at:
        actions.append("poll_now")
        dev.poll_requested_at = None    # one-shot (0.1.0 firmware ignores it)
    if dev.scan_requested_at:
        actions.append("serial_scan")
        dev.scan_requested_at = None    # one-shot
    if dev.fast_until and not _fast_active(dev, now):
        # Fast check-in window over: bump so the device takes the normal
        # upload interval back.
        dev.fast_until = None
        dev.config_version = (dev.config_version or 1) + 1

    if any_reading and station is not None:
        station.last_sync_at = now
    db.commit()
    if scans_added:
        _prune_scans(db, dev.id)
    _maybe_prune(db)

    resp = {
        "acked": acked,
        "server_time": int(now.timestamp()),
        "config_version": dev.config_version,
        "actions": actions,
    }
    if body.config_version is None or body.config_version < dev.config_version:
        resp["config"] = _config_for(dev)
    return resp


def _diag_json(diag: Optional[dict]) -> Optional[str]:
    if not diag:
        return None
    try:
        s = json.dumps(diag)
    except (TypeError, ValueError):
        return None
    if len(s) > MAX_DIAG_JSON:
        return json.dumps({"truncated": True, "size": len(s)})
    return s


def _prune_scans(db: Session, device_pk: int) -> None:
    """Keep the newest SCANS_KEPT scan results per device."""
    try:
        db.execute(text(
            """
            DELETE FROM edge_raw_readings WHERE device_pk = :d AND command = :c AND id NOT IN (
                SELECT id FROM edge_raw_readings WHERE device_pk = :d AND command = :c ORDER BY id DESC LIMIT :n)
            """
        ), {"d": device_pk, "c": SCAN_COMMAND, "n": SCANS_KEPT})
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Pruning scan results failed")


def _capture_time(r: DeviceReadingIn, body: DeviceUploadIn, now: datetime) -> tuple[datetime, bool]:
    if r.ts and r.ts > 1_600_000_000:
        ts = datetime.fromtimestamp(r.ts, tz=timezone.utc)
        # Clamp obviously wrong clocks (a reading "from the future").
        if ts <= now + timedelta(minutes=5):
            return ts, False
    if r.boot == body.boot and body.uptime_ms >= r.uptime_ms:
        return now - timedelta(milliseconds=body.uptime_ms - r.uptime_ms), True
    return now, True


def _apply_to_station(db: Session, station: Station, row: EdgeRawReading) -> None:
    """Decode one raw reading and write it into the station's mirrored
    tables. Never raises: a decode failure is recorded on the raw row."""
    epoch = int(row.captured_at.timestamp())
    log_local_id = -(epoch * 100 + (row.seq % 100))
    started = row.captured_at

    if not row.serial_ok:
        _poll_log(db, station.id, log_local_id, started, False, row.serial_error or "Serial read failed", row.duration_ms)
        return

    try:
        report = decode(row.raw_text or "", row.command)
    except Exception as exc:  # parser bug must never drop an upload
        logger.exception("Decoder crashed on device reading %s", row.seq)
        row.decode_ok, row.decode_error = False, f"decoder error: {exc}"[:500]
        _poll_log(db, station.id, log_local_id, started, False, row.decode_error, row.duration_ms)
        return

    row.decode_ok = report.ok
    row.decode_error = report.error
    if not report.tanks:
        if not report.ok:
            _poll_log(db, station.id, log_local_id, started, False, report.error, row.duration_ms)
        return

    for t in report.tanks:
        capacity = None
        if t.volume_gallons is not None and t.ullage_gallons is not None:
            capacity = round(t.volume_gallons + t.ullage_gallons)
        # Create the tank on first sight. Never overwrite name/product/
        # capacity afterwards: admins edit those, and for a PC-backed
        # station the PC owns them.
        db.execute(text(
            """
            INSERT INTO cloud_tanks (station_id, local_id, name, product, capacity_gallons, active, updated_at)
            VALUES (:sid, :lid, :name, :product, :cap, TRUE, :upd)
            ON CONFLICT (station_id, local_id) DO UPDATE SET
                capacity_gallons = COALESCE(cloud_tanks.capacity_gallons, EXCLUDED.capacity_gallons)
            """
        ), {"sid": station.id, "lid": t.tank_id, "name": (t.product or f"Tank {t.tank_id}").title(),
            "product": t.product or None, "cap": capacity, "upd": _now()})

        _detect_delivery(db, station.id, t.tank_id, row.captured_at, t.volume_gallons)

        db.execute(text(
            """
            INSERT INTO cloud_readings
                (station_id, local_id, tank_local_id, polled_at, volume_gallons,
                 ullage_gallons, height_inches, water_inches, temperature_f)
            VALUES (:sid, :lid, :tlid, :ts, :vol, :ull, :h, :w, :temp)
            ON CONFLICT (station_id, local_id) DO NOTHING
            """
        ), {"sid": station.id, "lid": -(epoch * 100 + t.tank_id), "tlid": t.tank_id, "ts": row.captured_at,
            "vol": t.volume_gallons, "ull": t.ullage_gallons, "h": t.height_inches,
            "w": t.water_inches, "temp": t.temperature_f})

    _poll_log(db, station.id, log_local_id, started, True, None, row.duration_ms)

    if report.station_address and not station.address:
        geo = None
        try:
            geo = geocode_address(report.station_address)
        except Exception:
            geo = None
        station.address = report.station_address
        if geo:
            station.lat, station.lng = geo["lat"], geo["lng"]


def _poll_log(db: Session, sid: int, lid: int, ts: datetime, ok: bool, err: Optional[str], dur: Optional[int]) -> None:
    db.execute(text(
        """
        INSERT INTO cloud_poll_log (station_id, local_id, polled_at, success, error_message, duration_ms)
        VALUES (:sid, :lid, :ts, :ok, :err, :dur)
        ON CONFLICT (station_id, local_id) DO NOTHING
        """
    ), {"sid": sid, "lid": lid, "ts": ts, "ok": ok, "err": (err or None) and err[:500], "dur": dur})


def _detect_delivery(db: Session, sid: int, tank: int, ts: datetime, volume: Optional[float]) -> None:
    """Simple jump detector for device-fed stations: a rise of at least
    DELIVERY_JUMP_GALLONS since the previous reading is a delivery; rises
    within DELIVERY_MERGE_MINUTES of an open device-detected delivery are
    merged into it. (The PC poller's sales-during-delivery adjustment is
    not replicated here yet; adjusted_gallons_received stays NULL.)"""
    if volume is None:
        return
    prev = db.execute(text(
        """
        SELECT polled_at, volume_gallons FROM cloud_readings
        WHERE station_id = :sid AND tank_local_id = :t AND polled_at < :ts AND volume_gallons IS NOT NULL
        ORDER BY polled_at DESC LIMIT 1
        """
    ), {"sid": sid, "t": tank, "ts": ts}).first()
    if not prev or volume - prev.volume_gallons < DELIVERY_JUMP_GALLONS:
        return
    open_evt = db.execute(text(
        """
        SELECT id, start_volume_gallons, merged_poll_count FROM cloud_delivery_events
        WHERE station_id = :sid AND tank_local_id = :t AND local_id < 0
          AND detected_at >= :since AND detected_at <= :ts
        ORDER BY detected_at DESC LIMIT 1
        """
    ), {"sid": sid, "t": tank, "since": ts - timedelta(minutes=DELIVERY_MERGE_MINUTES), "ts": ts}).first()
    now = _now()
    if open_evt:
        db.execute(text(
            """
            UPDATE cloud_delivery_events SET detected_at = :ts, end_volume_gallons = :end,
                gallons_received = :end - start_volume_gallons,
                merged_poll_count = COALESCE(merged_poll_count, 1) + 1, updated_at = :now
            WHERE id = :id
            """
        ), {"ts": ts, "end": volume, "id": open_evt.id, "now": now})
        return
    epoch = int(ts.timestamp())
    db.execute(text(
        """
        INSERT INTO cloud_delivery_events
            (station_id, local_id, tank_local_id, detected_at, start_volume_gallons, end_volume_gallons,
             gallons_received, confirmed, merged_poll_count, session_started_at, note, updated_at)
        VALUES (:sid, :lid, :t, :ts, :start, :end, :gal, FALSE, 1, :ts, :note, :now)
        ON CONFLICT (station_id, local_id) DO NOTHING
        """
    ), {"sid": sid, "lid": -(epoch * 100 + tank), "t": tank, "ts": ts, "start": prev.volume_gallons,
        "end": volume, "gal": volume - prev.volume_gallons, "note": "detected by edge device", "now": now})


_last_prune = {"at": None}


def _maybe_prune(db: Session) -> None:
    now = _now()
    if _last_prune["at"] and now - _last_prune["at"] < timedelta(hours=6):
        return
    _last_prune["at"] = now
    try:
        db.execute(text("DELETE FROM edge_raw_readings WHERE received_at < :cut"),
                   {"cut": now - timedelta(days=RAW_RETENTION_DAYS)})
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Pruning edge_raw_readings failed")


# ── Firmware (device side) ───────────────────────────────────────────────────

def _latest_for(db: Session, channel: str) -> Optional[FirmwareRelease]:
    rows = db.query(FirmwareRelease).filter(
        FirmwareRelease.active.is_(True), FirmwareRelease.channel.in_(CHANNEL_SEES.get(channel, ("stable",))),
    ).all()
    return max(rows, key=lambda r: _semver(r.version), default=None)


@ingest_router.get("/ingest/firmware/latest")
def firmware_latest(
    version: str = Query(..., description="version the device is running"),
    db: Session = Depends(get_db),
    dev: EdgeDevice = Depends(verify_edge_device),
):
    """Device asks 'is there something newer for me?'. Channel comes from
    the registry, not the request, so a device can't opt itself into dev
    builds. Clears a pending admin 'check now' request."""
    if dev.ota_check_requested_at:
        dev.ota_check_requested_at = None
        db.commit()
    rel = _latest_for(db, dev.channel)
    if not rel or _semver(rel.version) <= _semver(version):
        return {"update": False, "current": version, "channel": dev.channel}
    return {
        "update": True,
        "version": rel.version,
        "url": f"/ingest/firmware/{rel.id}/download",
        "sha256": rel.sha256,
        "size": rel.size,
        "channel": dev.channel,
    }


@ingest_router.get("/ingest/firmware/{release_id}/download")
def firmware_download(release_id: int, db: Session = Depends(get_db), dev: EdgeDevice = Depends(verify_edge_device)):
    rel = db.query(FirmwareRelease).filter(FirmwareRelease.id == release_id, FirmwareRelease.active.is_(True)).first()
    if not rel or rel.channel not in CHANNEL_SEES.get(dev.channel, ()):
        raise HTTPException(status_code=404, detail="Release not available on this device's channel")
    path = os.path.join(FIRMWARE_DIR, rel.filename)
    if not os.path.exists(path):
        raise HTTPException(status_code=410, detail="Firmware file missing on server")
    return FileResponse(path, media_type="application/octet-stream", filename=rel.filename)


# ── Admin: devices ───────────────────────────────────────────────────────────

class DeviceCreate(BaseModel):
    name: Optional[str] = None
    station_id: Optional[int] = None
    channel: str = "stable"


class DeviceUpdate(BaseModel):
    name: Optional[str] = None
    station_id: Optional[int] = None
    clear_station: bool = False
    channel: Optional[str] = None
    active: Optional[bool] = None
    config: Optional[dict] = None   # merged into existing overrides; null value removes a key


def _device_out(db: Session, d: EdgeDevice) -> dict:
    cfg = _config_for(d, include_fast=False)
    for k in SECRET_CONFIG_KEYS:
        if cfg.get(k):
            cfg[k] = "********"
    hb = None
    if d.last_heartbeat_json:
        try:
            hb = json.loads(d.last_heartbeat_json)
        except ValueError:
            hb = None
    station_name = None
    if d.station_id:
        s = db.query(Station).filter(Station.id == d.station_id).first()
        station_name = s.name if s else None
    return {
        "id": d.id, "device_id": d.device_id, "name": d.name, "station_id": d.station_id,
        "station_name": station_name, "channel": d.channel, "active": d.active,
        "fw_version": d.fw_version, "last_seen_at": d.last_seen_at, "last_ip": d.last_ip,
        "last_reading_at": d.last_reading_at, "last_error": d.last_error,
        "last_ota_result": json.loads(d.last_ota_result) if d.last_ota_result else None,
        "heartbeat": hb, "config": cfg, "config_version": d.config_version,
        "device_config_version": d.device_config_version,
        "ota_check_pending": bool(d.ota_check_requested_at),
        "poll_pending": bool(d.poll_requested_at),
        "scan_pending": bool(d.scan_requested_at),
        "fast_until": d.fast_until if _fast_active(d) else None,
        "created_at": d.created_at,
    }


def _check_channel(channel: str) -> str:
    if channel not in CHANNELS:
        raise HTTPException(status_code=400, detail=f"channel must be one of {', '.join(CHANNELS)}")
    return channel


@admin_router.get("/admin/devices")
def list_devices(db: Session = Depends(get_db)):
    return [_device_out(db, d) for d in db.query(EdgeDevice).order_by(EdgeDevice.id).all()]


@admin_router.post("/admin/devices")
def create_device(body: DeviceCreate, db: Session = Depends(get_db)):
    _check_channel(body.channel)
    if body.station_id and not db.query(Station).filter(Station.id == body.station_id).first():
        raise HTTPException(status_code=404, detail="Station not found")
    token = secrets.token_urlsafe(32)
    d = EdgeDevice(
        device_id=f"tlsd-{secrets.token_hex(4)}", token_hash=hash_token(token), name=body.name,
        station_id=body.station_id, channel=body.channel, active=True, config_version=1,
        created_at=_now(),
    )
    db.add(d)
    db.commit()
    db.refresh(d)
    return {"device": _device_out(db, d), "token": token}


@admin_router.patch("/admin/devices/{pk}")
def update_device(pk: int, body: DeviceUpdate, db: Session = Depends(get_db)):
    d = db.query(EdgeDevice).filter(EdgeDevice.id == pk).first()
    if not d:
        raise HTTPException(status_code=404, detail="Device not found")
    if body.name is not None:
        d.name = body.name.strip() or None
    if body.clear_station:
        d.station_id = None
    elif body.station_id is not None:
        if not db.query(Station).filter(Station.id == body.station_id).first():
            raise HTTPException(status_code=404, detail="Station not found")
        d.station_id = body.station_id
    if body.channel is not None:
        new_channel = _check_channel(body.channel)
        if new_channel != d.channel:
            d.channel = new_channel
            # local_actions' default depends on the channel
            d.config_version = (d.config_version or 1) + 1
    if body.active is not None:
        d.active = body.active
    if body.config is not None:
        bad = set(body.config) - ALLOWED_CONFIG_KEYS
        if bad:
            raise HTTPException(status_code=400, detail=f"Unknown config keys: {', '.join(sorted(bad))}")
        _validate_config(body.config)
        cur = json.loads(d.config_json) if d.config_json else {}
        for k, v in body.config.items():
            if v is None or v == "":
                cur.pop(k, None)
            elif k in SECRET_CONFIG_KEYS and v == "********":
                continue  # unchanged redacted value echoed back from the UI
            else:
                cur[k] = v
        _validate_ip_config(cur)   # on the merged result: a patch may change one field
        d.config_json = json.dumps(cur)
        d.config_version = (d.config_version or 1) + 1
    db.commit()
    db.refresh(d)
    return _device_out(db, d)


def _validate_config(cfg: dict) -> None:
    def rng(key, lo, hi):
        v = cfg.get(key)
        if v is not None and (not isinstance(v, int) or not lo <= v <= hi):
            raise HTTPException(status_code=400, detail=f"{key} must be an integer {lo}-{hi}")
    rng("poll_interval_s", 30, 86400)
    rng("upload_interval_s", 10, 86400)
    rng("ota_check_interval_s", 300, 7 * 86400)
    rng("serial_timeout_ms", 1000, 60000)
    if cfg.get("serial_baud") is not None and cfg["serial_baud"] not in (1200, 2400, 4800, 9600, 19200):
        raise HTTPException(status_code=400, detail="serial_baud must be 1200/2400/4800/9600/19200")
    cmds = cfg.get("commands")
    if cmds is not None:
        if not isinstance(cmds, list) or not 1 <= len(cmds) <= 8 or not all(
                isinstance(c, str) and re.fullmatch(r"[Ii]\d{5}|\d{3}", c) for c in cmds):
            raise HTTPException(status_code=400, detail="commands must be 1-8 inquiry codes like I20100 "
                                "(read-only 'I' reports only, never 'S' setup commands)")
    if cfg.get("net_mode") is not None and cfg["net_mode"] not in ("auto", "eth", "wifi"):
        raise HTTPException(status_code=400, detail="net_mode must be auto, eth or wifi")
    if cfg.get("serial_format") is not None and cfg["serial_format"] not in SERIAL_FORMATS:
        raise HTTPException(status_code=400, detail="serial_format must be 8N1, 7E1 or 7O1")
    if cfg.get("local_actions") is not None and not isinstance(cfg["local_actions"], bool):
        raise HTTPException(status_code=400, detail="local_actions must be true or false")


def _validate_ip_config(cfg: dict) -> None:
    """Same rules as the firmware (netcfg.cpp), so a bad value is refused
    here rather than silently ignored on the device."""
    import ipaddress
    mode = cfg.get("eth_ip_mode")
    if mode is not None and mode not in ("dhcp", "static", "fallback"):
        raise HTTPException(status_code=400, detail="eth_ip_mode must be dhcp, static or fallback")
    for k in ("static_ip", "static_gw", "static_dns"):
        v = cfg.get(k)
        if v not in (None, ""):
            try:
                ipaddress.IPv4Address(v)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"{k} must be an IPv4 address like 192.168.0.69")
    m = cfg.get("static_mask")
    if m not in (None, ""):
        try:
            ipaddress.IPv4Network(f"0.0.0.0/{str(m).lstrip('/')}")
        except ValueError:
            raise HTTPException(status_code=400, detail="static_mask must be like 255.255.255.0 or 24")
    if mode in ("static", "fallback"):
        missing = [k for k in ("static_ip", "static_mask", "static_gw") if not cfg.get(k)]
        if missing:
            raise HTTPException(status_code=400, detail=f"{mode} needs {', '.join(missing)}")
        net = ipaddress.IPv4Network(f"{cfg['static_ip']}/{str(cfg['static_mask']).lstrip('/')}", strict=False)
        ip, gw = ipaddress.IPv4Address(cfg["static_ip"]), ipaddress.IPv4Address(cfg["static_gw"])
        if net.prefixlen > 30:
            raise HTTPException(status_code=400, detail="static_mask leaves no room for a gateway (/30 at most)")
        if ip in (net.network_address, net.broadcast_address):
            raise HTTPException(status_code=400, detail="static_ip is the network or broadcast address")
        if gw not in net or gw == ip:
            raise HTTPException(status_code=400, detail="static_gw must be another address in static_ip's subnet")


@admin_router.post("/admin/devices/{pk}/rotate-token")
def rotate_device_token(pk: int, db: Session = Depends(get_db)):
    d = db.query(EdgeDevice).filter(EdgeDevice.id == pk).first()
    if not d:
        raise HTTPException(status_code=404, detail="Device not found")
    token = secrets.token_urlsafe(32)
    d.token_hash = hash_token(token)
    db.commit()
    return {"device_id": d.device_id, "token": token}


@admin_router.post("/admin/devices/{pk}/request-ota-check")
def request_device_ota_check(pk: int, db: Session = Depends(get_db)):
    d = db.query(EdgeDevice).filter(EdgeDevice.id == pk).first()
    if not d:
        raise HTTPException(status_code=404, detail="Device not found")
    d.ota_check_requested_at = _now()
    db.commit()
    return _device_out(db, d)


@admin_router.post("/admin/devices/{pk}/reboot")
def request_device_reboot(pk: int, db: Session = Depends(get_db)):
    d = db.query(EdgeDevice).filter(EdgeDevice.id == pk).first()
    if not d:
        raise HTTPException(status_code=404, detail="Device not found")
    d.reboot_requested_at = _now()
    db.commit()
    return _device_out(db, d)


@admin_router.post("/admin/devices/{pk}/poll-now")
def request_device_poll_now(pk: int, db: Session = Depends(get_db)):
    """Queue a one-shot poll_now for the device's next upload and turn on
    fast check-in, so the result is back in well under a minute. Needs
    firmware 0.2.0+ (older devices ignore the action)."""
    d = db.query(EdgeDevice).filter(EdgeDevice.id == pk).first()
    if not d:
        raise HTTPException(status_code=404, detail="Device not found")
    d.poll_requested_at = _now()
    _start_fast_checkin(d)
    db.commit()
    return _device_out(db, d)


@admin_router.post("/admin/devices/{pk}/serial-scan")
def request_device_serial_scan(pk: int, db: Session = Depends(get_db)):
    """Queue a serial scan (first configured command at every baud x format,
    1-3 minutes on the device). The result arrives as a raw reading with
    command "scan". The device never changes settings on its own: apply the
    best combination with PATCH config (serial_baud / serial_format)."""
    d = db.query(EdgeDevice).filter(EdgeDevice.id == pk).first()
    if not d:
        raise HTTPException(status_code=404, detail="Device not found")
    d.scan_requested_at = _now()
    _start_fast_checkin(d)
    db.commit()
    return _device_out(db, d)


def _raw_out(r: EdgeRawReading, with_text: bool = True) -> dict:
    diag = None
    if r.diag_json:
        try:
            diag = json.loads(r.diag_json)
        except ValueError:
            diag = None
    out = {
        "id": r.id, "captured_at": r.captured_at, "time_estimated": r.time_estimated, "command": r.command,
        "serial_ok": r.serial_ok, "serial_error": r.serial_error, "decode_ok": r.decode_ok,
        "decode_error": r.decode_error, "duration_ms": r.duration_ms, "received_at": r.received_at,
        "error_code": r.error_code, "diag": diag,
    }
    if with_text:
        out["raw_text"] = r.raw_text
    return out


@admin_router.get("/admin/devices/{pk}/raw")
def recent_raw(pk: int, limit: int = 20, include_scans: bool = True, after_id: Optional[int] = None,
               db: Session = Depends(get_db)):
    q = db.query(EdgeRawReading).filter(EdgeRawReading.device_pk == pk)
    if not include_scans:
        q = q.filter(EdgeRawReading.command != SCAN_COMMAND)
    if after_id is not None:
        q = q.filter(EdgeRawReading.id > after_id)
    rows = q.order_by(EdgeRawReading.id.desc()).limit(min(max(limit, 1), 200)).all()
    return [_raw_out(r) for r in rows]


@admin_router.get("/admin/devices/{pk}/scans")
def recent_scans(pk: int, db: Session = Depends(get_db)):
    rows = (db.query(EdgeRawReading)
            .filter(EdgeRawReading.device_pk == pk, EdgeRawReading.command == SCAN_COMMAND)
            .order_by(EdgeRawReading.id.desc()).limit(SCANS_KEPT).all())
    return [_raw_out(r) for r in rows]


@admin_router.post("/admin/devices/{pk}/redecode")
def redecode(pk: int, since_hours: int = 24, db: Session = Depends(get_db)):
    """Re-run the decoder over recent raw readings (after a parser fix).
    Idempotent: existing readings are left alone (ON CONFLICT DO NOTHING),
    so this only fills in rows that failed to decode the first time."""
    d = db.query(EdgeDevice).filter(EdgeDevice.id == pk).first()
    if not d or not d.station_id:
        raise HTTPException(status_code=400, detail="Device not found or not assigned to a station")
    station = db.query(Station).filter(Station.id == d.station_id).first()
    # Only rows that never decoded (decoder failed, or the device wasn't
    # assigned to a station yet). Re-applying already-decoded rows re-ran
    # delivery detection and inflated merged_poll_count on every click.
    rows = db.query(EdgeRawReading).filter(
        EdgeRawReading.device_pk == pk,
        EdgeRawReading.received_at >= _now() - timedelta(hours=since_hours),
        EdgeRawReading.serial_ok.is_(True),
        EdgeRawReading.decode_ok.isnot(True),
        EdgeRawReading.command != SCAN_COMMAND,
    ).order_by(EdgeRawReading.captured_at).all()
    for r in rows:
        r.station_id = d.station_id
        _apply_to_station(db, station, r)
    db.commit()
    return {"redecoded": len(rows), "ok": sum(1 for r in rows if r.decode_ok)}


# ── Admin: firmware releases ─────────────────────────────────────────────────

def _release_out(r: FirmwareRelease) -> dict:
    return {"id": r.id, "version": r.version, "channel": r.channel, "sha256": r.sha256, "size": r.size,
            "notes": r.notes, "active": r.active, "created_at": r.created_at, "filename": r.filename}


def _image_version(data: bytes) -> Optional[str]:
    """Read esp_app_desc_t.version from an ESP-IDF app image: image header
    (24 bytes) + first segment header (8 bytes), then the app descriptor
    (magic 0xABCD5432 little-endian, version string at +16, 32 bytes)."""
    if len(data) < 32 + 48 or data[0] != 0xE9:
        return None
    if int.from_bytes(data[32:36], "little") != 0xABCD5432:
        return None
    return data[48:80].split(b"\x00", 1)[0].decode("ascii", errors="replace") or None


class ReleaseUpdate(BaseModel):
    channel: Optional[str] = None
    active: Optional[bool] = None
    notes: Optional[str] = None


@admin_router.get("/admin/firmware")
def list_firmware(db: Session = Depends(get_db)):
    rows = db.query(FirmwareRelease).all()
    return [_release_out(r) for r in sorted(rows, key=lambda r: _semver(r.version), reverse=True)]


@admin_router.post("/admin/firmware")
async def upload_firmware(
    file: UploadFile = File(...),
    version: Optional[str] = Form(None),
    channel: str = Form("dev"),
    notes: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    _check_channel(channel)
    data = await file.read()
    if len(data) < 1024 or data[0] != 0xE9:
        raise HTTPException(status_code=400, detail="Not an ESP32 app image (expected the .bin from build/, magic 0xE9)")
    if len(data) > 0x180000:
        raise HTTPException(status_code=400, detail="Image larger than an OTA slot (1.5 MB, see firmware/esp32/partitions.csv)")
    embedded = _image_version(data)
    version = (version or embedded or "").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?", version):
        raise HTTPException(status_code=400, detail="Version must look like 1.2.3 (set PROJECT_VER in firmware)")
    if embedded and embedded != version:
        raise HTTPException(status_code=400, detail=f"Version mismatch: form says {version}, image says {embedded}")
    if db.query(FirmwareRelease).filter(FirmwareRelease.version == version).first():
        raise HTTPException(status_code=409, detail=f"Version {version} already uploaded")
    os.makedirs(FIRMWARE_DIR, exist_ok=True)
    sha = hashlib.sha256(data).hexdigest()
    fname = f"tls-edge-{version}-{sha[:8]}.bin"
    with open(os.path.join(FIRMWARE_DIR, fname), "wb") as f:
        f.write(data)
    rel = FirmwareRelease(version=version, channel=channel, filename=fname, sha256=sha, size=len(data),
                          notes=notes, active=True, created_at=_now())
    db.add(rel)
    db.commit()
    db.refresh(rel)
    return _release_out(rel)


@admin_router.patch("/admin/firmware/{rid}")
def update_firmware(rid: int, body: ReleaseUpdate, db: Session = Depends(get_db)):
    rel = db.query(FirmwareRelease).filter(FirmwareRelease.id == rid).first()
    if not rel:
        raise HTTPException(status_code=404, detail="Release not found")
    if body.channel is not None:
        rel.channel = _check_channel(body.channel)
    if body.active is not None:
        rel.active = body.active
    if body.notes is not None:
        rel.notes = body.notes
    db.commit()
    return _release_out(rel)
