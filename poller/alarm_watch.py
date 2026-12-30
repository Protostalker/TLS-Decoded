"""
Alarm watch: polls the TLS console's own alarm history and records every
alarm/warning it reports, once.

Schedule (all live-editable from the dashboard's Alarms panel, stored in the
`settings` table like everything else):
  - inside the night window (default 18:00-06:00 station time): every
    alarm_night_interval_minutes (default 5)
  - outside it: every alarm_day_interval_minutes (default 60)

Commands, in order: i20600 (in-tank alarm history; Sudden Loss lives here,
3 most recent per type per tank, so sensor noise can never push one out),
i11100 (priority alarm history: every category, occurred + cleared) and
i11200 (non-priority: warnings). A console that answers 9999FF1B to one of
them gets that command remembered as unsupported and skipped afterwards.

No re-flagging: every event is stored under a key built from the console's
own fields and timestamp (see alarm_parser.AlarmEvent.event_key) with a
UNIQUE constraint, so an alarm from an hour ago that shows up again on the
next poll is a no-op insert. The very first successful read of each command
records the console's existing history as baseline (is_baseline=TRUE, never
notified), except anything that occurred in the last BASELINE_FRESH_MINUTES,
which is treated as new.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import sqlalchemy
from sqlalchemy import text

from alarm_parser import (
    OCCURRED, AlarmEvent, AlarmReport, AlarmReportError, looks_unsupported, parse_console_ts, parse_report,
)

logger = logging.getLogger("poller.alarm_watch")

COMMANDS = ("i20600", "i11100", "i11200")
BASELINE_FRESH_MINUTES = 15
DEFAULT_TZ = "America/Los_Angeles"

# Same DDL lives in api/routers/alarms.py and sync/main.py so whichever
# container starts first brings the table up (the repo's either-service-
# migrates pattern).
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

SETTING_DEFAULTS = {
    "alarm_watch_enabled": "true",
    "alarm_night_start": "18:00",
    "alarm_night_end": "06:00",
    "alarm_night_interval_minutes": "5",
    "alarm_day_interval_minutes": "60",
    "alarm_timezone": os.environ.get("TZ") or DEFAULT_TZ,
    "alarm_poll_now_requested_at": "",
    "alarm_last_poll_at": "",
    "alarm_last_error": "",
    "alarm_unsupported_cmds": "",
    "alarm_baseline_cmds": "",
}


def ensure_alarm_schema(engine: sqlalchemy.Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text(ALARM_EVENTS_DDL))


def seed_alarm_settings(engine: sqlalchemy.Engine) -> None:
    with engine.begin() as conn:
        for k, v in SETTING_DEFAULTS.items():
            conn.execute(
                text("INSERT INTO settings (key, value) VALUES (:k, :v) ON CONFLICT (key) DO NOTHING"),
                {"k": k, "v": v},
            )


def _set(engine: sqlalchemy.Engine, key: str, value: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO settings (key, value) VALUES (:k, :v) "
                 "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"),
            {"k": key, "v": value},
        )


def _csv(v: Optional[str]) -> set[str]:
    return {x.strip() for x in (v or "").split(",") if x.strip()}


def _hhmm(v: Optional[str], fallback: str) -> dtime:
    for raw in (v, fallback):
        try:
            h, m = (raw or "").split(":")
            return dtime(int(h), int(m))
        except (ValueError, AttributeError):
            continue
    return dtime(0, 0)


def _int(v: Optional[str], fallback: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(v or fallback)))
    except (TypeError, ValueError):
        return fallback


def station_tz(settings: dict) -> ZoneInfo:
    try:
        return ZoneInfo(settings.get("alarm_timezone") or DEFAULT_TZ)
    except Exception:
        logger.warning("Bad alarm_timezone %r, using %s", settings.get("alarm_timezone"), DEFAULT_TZ)
        return ZoneInfo(DEFAULT_TZ)


def in_window(local: dtime, start: dtime, end: dtime) -> bool:
    """True if `local` is inside [start, end). Handles windows that cross
    midnight (18:00-06:00) as well as same-day ones."""
    if start == end:
        return True
    if start < end:
        return start <= local < end
    return local >= start or local < end


def current_interval_minutes(settings: dict, now_utc: datetime) -> tuple[int, bool]:
    local = now_utc.astimezone(station_tz(settings)).time()
    night = in_window(
        local,
        _hhmm(settings.get("alarm_night_start"), "18:00"),
        _hhmm(settings.get("alarm_night_end"), "06:00"),
    )
    if night:
        return _int(settings.get("alarm_night_interval_minutes"), 5, 1, 60), True
    return _int(settings.get("alarm_day_interval_minutes"), 60, 1, 1440), False


def console_to_utc(console_ts: str, tz: ZoneInfo) -> datetime:
    return parse_console_ts(console_ts).replace(tzinfo=tz).astimezone(timezone.utc)


class AlarmWatch:
    def __init__(self, engine: sqlalchemy.Engine):
        self._engine = engine
        self._last_run: Optional[datetime] = None

    # ── Scheduling ────────────────────────────────────────────────────────────

    def maybe_run(self, driver, settings: dict, now_utc: datetime) -> bool:
        if (settings.get("alarm_watch_enabled") or "true").lower() != "true":
            return False
        if not hasattr(driver, "query"):
            return False
        poll_now = bool(settings.get("alarm_poll_now_requested_at"))
        interval, _night = current_interval_minutes(settings, now_utc)
        due = poll_now or self._last_run is None or (now_utc - self._last_run) >= timedelta(minutes=interval)
        if not due:
            return False
        if poll_now:
            _set(self._engine, "alarm_poll_now_requested_at", "")
        self.run(driver, settings, now_utc)
        self._last_run = now_utc
        return True

    # ── One pass ──────────────────────────────────────────────────────────────

    def run(self, driver, settings: dict, now_utc: datetime) -> int:
        tz = station_tz(settings)
        unsupported = _csv(settings.get("alarm_unsupported_cmds"))
        baselined = _csv(settings.get("alarm_baseline_cmds"))
        errors: list[str] = []
        new_total = 0

        for cmd in COMMANDS:
            if cmd in unsupported:
                continue
            try:
                raw = driver.query(cmd)
                if looks_unsupported(raw):
                    unsupported.add(cmd)
                    _set(self._engine, "alarm_unsupported_cmds", ",".join(sorted(unsupported)))
                    logger.info("Console doesn't support %s, skipping it from now on", cmd)
                    continue
                report = parse_report(cmd, raw)
            except (AlarmReportError, ValueError, IOError, OSError) as exc:
                errors.append(f"{cmd}: {exc}")
                logger.warning("Alarm poll %s failed: %s", cmd, exc)
                continue

            is_baseline = cmd not in baselined
            new = self.store(report, tz, now_utc, baseline=is_baseline)
            new_total += new
            if is_baseline:
                baselined.add(cmd)
                _set(self._engine, "alarm_baseline_cmds", ",".join(sorted(baselined)))
                logger.info("%s baseline recorded (%d events from console history)", cmd, len(report.events))
            elif new:
                logger.warning("%s: %d NEW alarm event(s)", cmd, new)

        _set(self._engine, "alarm_last_poll_at", now_utc.isoformat())
        _set(self._engine, "alarm_last_error", "; ".join(errors)[:500])
        return new_total

    def store(self, report: AlarmReport, tz: ZoneInfo, now_utc: datetime, baseline: bool) -> int:
        """Insert events, ignoring ones already stored. Returns how many
        rows were actually new."""
        console_now = parse_console_ts(report.console_now)
        fresh_cutoff = console_now - timedelta(minutes=BASELINE_FRESH_MINUTES)
        inserted = 0
        with self._engine.begin() as conn:
            for ev in report.events:
                ev_baseline = baseline and not (ev.state == OCCURRED and ev.console_time >= fresh_cutoff)
                row = conn.execute(
                    text(
                        """
                        INSERT INTO alarm_events
                            (event_key, source_cmd, category, sensor_category, alarm_type, number,
                             state, console_ts, occurred_at, label, is_baseline, detected_at,
                             detected_console_ts)
                        VALUES
                            (:key, :src, :cat, :scat, :typ, :num, :state, :cts, :occ, :label,
                             :base, :det, :dcts)
                        ON CONFLICT (event_key) DO NOTHING
                        RETURNING id
                        """
                    ),
                    {
                        "key": ev.event_key, "src": ev.source_cmd, "cat": ev.category,
                        "scat": ev.sensor_category, "typ": ev.alarm_type, "num": ev.number,
                        "state": ev.state, "cts": ev.console_ts,
                        "occ": console_to_utc(ev.console_ts, tz), "label": ev.label,
                        "base": ev_baseline, "det": now_utc, "dcts": report.console_now,
                    },
                ).first()
                if row:
                    inserted += 1
                    if not ev_baseline:
                        logger.warning("ALARM %s: %s at %s", ev.state.upper(), ev.label, ev.console_ts)
        return inserted
