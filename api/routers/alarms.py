"""
Alarm endpoints, backed by the alarm_events table that poller/alarm_watch.py
fills from the console's own alarm history (i20600 / i11100 / i11200).

Replaces an older router that referenced an Alarm model which never existed
and was never mounted.
"""
import re
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from database import engine, get_db

router = APIRouter()

# Kept identical to poller/alarm_watch.py's ALARM_EVENTS_DDL (either service
# can create the table, whichever starts first).
ALARM_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS alarm_events (
    id BIGSERIAL PRIMARY KEY,
    event_key TEXT NOT NULL UNIQUE,
    source_cmd TEXT NOT NULL,
    category INTEGER NOT NULL,
    sensor_category INTEGER NOT NULL DEFAULT 0,
    alarm_type INTEGER NOT NULL,
    number INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL,
    console_ts TEXT NOT NULL,
    occurred_at TIMESTAMPTZ,
    label TEXT,
    is_baseline BOOLEAN NOT NULL DEFAULT FALSE,
    detected_at TIMESTAMPTZ NOT NULL,
    detected_console_ts TEXT,
    acknowledged_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_alarm_events_occurred ON alarm_events (occurred_at DESC);
"""

DEFAULTS = {
    "alarm_watch_enabled": "true",
    "alarm_night_start": "18:00",
    "alarm_night_end": "06:00",
    "alarm_night_interval_minutes": "5",
    "alarm_day_interval_minutes": "60",
    "alarm_timezone": "America/Los_Angeles",
}


def ensure_alarm_table() -> None:
    with engine.begin() as conn:
        conn.execute(text(ALARM_EVENTS_DDL))


def _settings(db: Session) -> dict:
    rows = db.execute(text("SELECT key, value FROM settings WHERE key LIKE 'alarm_%'")).fetchall()
    v = dict(DEFAULTS)
    v.update({r[0]: r[1] for r in rows if r[1] is not None})
    return v


def _set(db: Session, key: str, value: str) -> None:
    db.execute(
        text("INSERT INTO settings (key, value) VALUES (:k, :v) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"),
        {"k": key, "v": value},
    )


def _row(r) -> dict:
    return {
        "id": r["id"],
        "label": r["label"],
        "category": r["category"],
        "sensor_category": r["sensor_category"],
        "alarm_type": r["alarm_type"],
        "number": r["number"],
        "state": r["state"],
        "console_ts": r["console_ts"],
        "occurred_at": r["occurred_at"].isoformat() if r["occurred_at"] else None,
        "detected_at": r["detected_at"].isoformat() if r["detected_at"] else None,
        "is_baseline": r["is_baseline"],
        "acknowledged_at": r["acknowledged_at"].isoformat() if r["acknowledged_at"] else None,
        "source_cmd": r["source_cmd"],
        "is_sudden_loss": r["category"] == 2 and r["alarm_type"] == 6,
    }


@router.get("/alarms")
def list_alarms(
    limit: int = Query(100, ge=1, le=1000),
    include_baseline: bool = Query(True),
    db: Session = Depends(get_db),
):
    """Most recent alarm events, newest first, plus a count of new alarms
    nobody has acknowledged yet."""
    where = "" if include_baseline else "WHERE NOT is_baseline"
    rows = db.execute(
        text(f"SELECT * FROM alarm_events {where} ORDER BY occurred_at DESC NULLS LAST, id DESC LIMIT :n"),
        {"n": limit},
    ).mappings().all()
    unacked = db.execute(text(
        "SELECT count(*) AS n, count(*) FILTER (WHERE category = 2 AND alarm_type = 6) AS sudden_loss "
        "FROM alarm_events WHERE NOT is_baseline AND state = 'occurred' AND acknowledged_at IS NULL"
    )).mappings().first()
    return {
        "events": [_row(r) for r in rows],
        "unacknowledged": unacked["n"],
        "unacknowledged_sudden_loss": unacked["sudden_loss"],
    }


@router.post("/alarms/{alarm_id}/ack")
def acknowledge(alarm_id: int, db: Session = Depends(get_db)):
    res = db.execute(
        text("UPDATE alarm_events SET acknowledged_at = COALESCE(acknowledged_at, :now) WHERE id = :id"),
        {"now": datetime.now(tz=timezone.utc), "id": alarm_id},
    )
    if res.rowcount == 0:
        raise HTTPException(status_code=404, detail="Alarm not found")
    db.commit()
    return {"ok": True}


@router.post("/alarms/ack-all")
def acknowledge_all(db: Session = Depends(get_db)):
    db.execute(
        text("UPDATE alarm_events SET acknowledged_at = :now WHERE acknowledged_at IS NULL AND NOT is_baseline"),
        {"now": datetime.now(tz=timezone.utc)},
    )
    db.commit()
    return {"ok": True}


# ── Watch status + settings ──────────────────────────────────────────────────

class AlarmSettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    night_start: Optional[str] = None
    night_end: Optional[str] = None
    night_interval_minutes: Optional[int] = None
    day_interval_minutes: Optional[int] = None
    timezone: Optional[str] = None


def _status(v: dict) -> dict:
    last = v.get("alarm_last_poll_at") or None
    return {
        "enabled": (v.get("alarm_watch_enabled") or "true").lower() == "true",
        "night_start": v.get("alarm_night_start"),
        "night_end": v.get("alarm_night_end"),
        "night_interval_minutes": int(v.get("alarm_night_interval_minutes") or 5),
        "day_interval_minutes": int(v.get("alarm_day_interval_minutes") or 60),
        "timezone": v.get("alarm_timezone"),
        "last_poll_at": last,
        "last_error": v.get("alarm_last_error") or "",
        "unsupported_commands": [c for c in (v.get("alarm_unsupported_cmds") or "").split(",") if c],
        "baseline_commands": [c for c in (v.get("alarm_baseline_cmds") or "").split(",") if c],
        "poll_now_pending": bool(v.get("alarm_poll_now_requested_at")),
    }


@router.get("/alarms/status")
def alarm_status(db: Session = Depends(get_db)):
    return _status(_settings(db))


_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@router.put("/alarms/settings")
def update_alarm_settings(body: AlarmSettingsUpdate, db: Session = Depends(get_db)):
    if body.enabled is not None:
        _set(db, "alarm_watch_enabled", "true" if body.enabled else "false")
    for field, key in (("night_start", "alarm_night_start"), ("night_end", "alarm_night_end")):
        val = getattr(body, field)
        if val is not None:
            if not _HHMM.match(val):
                raise HTTPException(status_code=400, detail=f"{field} must be HH:MM (24-hour)")
            _set(db, key, val)
    if body.night_interval_minutes is not None:
        if not 1 <= body.night_interval_minutes <= 60:
            raise HTTPException(status_code=400, detail="night_interval_minutes must be 1-60")
        _set(db, "alarm_night_interval_minutes", str(body.night_interval_minutes))
    if body.day_interval_minutes is not None:
        if not 1 <= body.day_interval_minutes <= 1440:
            raise HTTPException(status_code=400, detail="day_interval_minutes must be 1-1440")
        _set(db, "alarm_day_interval_minutes", str(body.day_interval_minutes))
    if body.timezone is not None:
        try:
            ZoneInfo(body.timezone)
        except Exception:
            raise HTTPException(status_code=400, detail="Unknown timezone (use e.g. America/Los_Angeles)")
        _set(db, "alarm_timezone", body.timezone)
    db.commit()
    return _status(_settings(db))


@router.post("/alarms/poll-now")
def alarm_poll_now(db: Session = Depends(get_db)):
    _set(db, "alarm_poll_now_requested_at", datetime.now(tz=timezone.utc).isoformat())
    db.commit()
    return {"ok": True}
