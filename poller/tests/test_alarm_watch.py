"""Alarm watch storage + scheduling. The storage tests need a real Postgres
(the table uses ON CONFLICT/RETURNING/TIMESTAMPTZ); they're skipped unless
TEST_DATABASE_URL is set, e.g.

    TEST_DATABASE_URL=postgresql://tls@localhost/tls_test python -m pytest tests -q
"""
import os
import sys
from datetime import datetime, time as dtime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from alarm_watch import (  # noqa: E402
    AlarmWatch, current_interval_minutes, ensure_alarm_schema, in_window, seed_alarm_settings,
)
from sample_replies import REPLIES, UNSUPPORTED  # noqa: E402

DB_URL = os.environ.get("TEST_DATABASE_URL")


def make_reply(tank, alarm_type, when, now):
    body = "\x01i20600" + now.strftime("%y%m%d%H%M") + f"{tank:02d}01" + when.strftime("%y%m%d%H%M") + f"{alarm_type:04X}" + "&&"
    return body + f"{(-sum(body.encode())) & 0xFFFF:04X}" + "\x03"


class FakeDriver:
    def __init__(self, replies):
        self.replies = dict(replies)
        self.calls = []

    def query(self, cmd):
        self.calls.append(cmd)
        return self.replies.get(cmd, UNSUPPORTED)


# ── Scheduling (no DB) ────────────────────────────────────────────────────────

def test_window_crossing_midnight():
    s, e = dtime(18, 0), dtime(6, 0)
    assert in_window(dtime(18, 0), s, e)
    assert in_window(dtime(23, 59), s, e)
    assert in_window(dtime(0, 0), s, e)
    assert in_window(dtime(5, 59), s, e)
    assert not in_window(dtime(6, 0), s, e)
    assert not in_window(dtime(12, 0), s, e)
    assert not in_window(dtime(17, 59), s, e)


def test_interval_switches_with_station_time():
    settings = {"alarm_timezone": "America/Los_Angeles", "alarm_night_start": "18:00", "alarm_night_end": "06:00",
                "alarm_night_interval_minutes": "5", "alarm_day_interval_minutes": "60"}
    # 7 PM PST = 03:00 UTC next day
    assert current_interval_minutes(settings, datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)) == (5, True)
    # 2 PM PST = 22:00 UTC
    assert current_interval_minutes(settings, datetime(2026, 12, 7, 22, 0, tzinfo=timezone.utc)) == (60, False)


# ── Storage (Postgres) ────────────────────────────────────────────────────────

@pytest.fixture
def engine():
    if not DB_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    import sqlalchemy
    from sqlalchemy import text
    eng = sqlalchemy.create_engine(DB_URL)
    with eng.begin() as c:
        c.execute(text("DROP TABLE IF EXISTS alarm_events"))
        c.execute(text("DROP TABLE IF EXISTS settings"))
        c.execute(text("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)"))
    ensure_alarm_schema(eng)
    seed_alarm_settings(eng)
    yield eng
    eng.dispose()


def settings_of(eng):
    from sqlalchemy import text
    with eng.connect() as c:
        return {r[0]: r[1] for r in c.execute(text("SELECT key, value FROM settings"))}


def rows(eng, where="TRUE"):
    from sqlalchemy import text
    with eng.connect() as c:
        return c.execute(text(f"SELECT * FROM alarm_events WHERE {where} ORDER BY id")).mappings().all()


def test_first_run_is_silent_baseline_then_nothing_repeats(engine):
    w = AlarmWatch(engine)
    drv = FakeDriver({k: v for k, v in REPLIES.items() if k != "i11200"})  # i11200 -> unsupported
    now = datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)
    w.run(drv, settings_of(engine), now)
    all_rows = rows(engine)
    assert len(all_rows) > 0
    assert all(r["is_baseline"] for r in all_rows), "old console history must never notify"
    # tank 1 overfill 11/10 09:21 is in BOTH reports -> stored once
    assert len(rows(engine, "event_key = '02:00:04:01:occurred:2611100921'")) == 1
    assert "i11200" in settings_of(engine)["alarm_unsupported_cmds"]

    # Poll again, and again: same history, zero new rows, i11200 not retried
    before = len(all_rows)
    drv.calls.clear()
    for i in range(3):
        assert w.run(drv, settings_of(engine), now + timedelta(minutes=5 * (i + 1))) == 0
    assert len(rows(engine)) == before
    assert "i11200" not in drv.calls


def test_new_sudden_loss_is_flagged_once(engine):
    w = AlarmWatch(engine)
    drv = FakeDriver(REPLIES)
    now_utc = datetime(2026, 12, 8, 10, 15, tzinfo=timezone.utc)  # 2:15 AM PST
    w.run(drv, settings_of(engine), now_utc)  # baseline

    console_now = datetime(2026, 12, 8, 2, 15)
    drv.replies["i20600"] = make_reply(2, 6, console_now - timedelta(minutes=3), console_now)
    assert w.run(drv, settings_of(engine), now_utc) == 1
    sl = rows(engine, "alarm_type = 6")
    assert len(sl) == 1 and not sl[0]["is_baseline"]
    assert sl[0]["label"] == "Tank sudden loss alarm - Tank 2"
    assert sl[0]["occurred_at"] == datetime(2026, 12, 8, 10, 12, tzinfo=timezone.utc)

    # The same alarm stays in the console history for days; every later
    # 5-minute poll must be a no-op.
    for i in range(1, 13):
        later = console_now + timedelta(minutes=5 * i)
        drv.replies["i20600"] = make_reply(2, 6, console_now - timedelta(minutes=3), later)
        w.run(drv, settings_of(engine), now_utc + timedelta(minutes=5 * i))
    assert len(rows(engine, "alarm_type = 6")) == 1


def test_fresh_alarm_during_very_first_run_is_not_baselined(engine):
    w = AlarmWatch(engine)
    console_now = datetime(2026, 12, 8, 2, 15)
    drv = FakeDriver({"i20600": make_reply(3, 6, console_now - timedelta(minutes=4), console_now)})
    w.run(drv, settings_of(engine), datetime(2026, 12, 8, 10, 15, tzinfo=timezone.utc))
    assert not rows(engine, "alarm_type = 6")[0]["is_baseline"]


def test_old_alarm_during_very_first_run_is_baselined(engine):
    w = AlarmWatch(engine)
    console_now = datetime(2026, 12, 8, 2, 15)
    drv = FakeDriver({"i20600": make_reply(3, 6, console_now - timedelta(hours=2), console_now)})
    w.run(drv, settings_of(engine), datetime(2026, 12, 8, 10, 15, tzinfo=timezone.utc))
    assert rows(engine, "alarm_type = 6")[0]["is_baseline"]


def test_corrupt_read_stores_nothing_and_reports_error(engine):
    w = AlarmWatch(engine)
    bad = REPLIES["i20600"].replace("0004260708", "0004260709")
    drv = FakeDriver({"i20600": bad, "i11100": REPLIES["i11100"]})
    w.run(drv, settings_of(engine), datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc))
    s = settings_of(engine)
    assert "checksum" in s["alarm_last_error"]
    assert "i20600" not in s["alarm_baseline_cmds"]  # retried as baseline next time
    assert not rows(engine, "source_cmd = 'i20600'")


def test_maybe_run_respects_interval_and_poll_now(engine):
    w = AlarmWatch(engine)
    drv = FakeDriver(REPLIES)
    t0 = datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)  # 7 PM PST, night
    assert w.maybe_run(drv, settings_of(engine), t0)
    assert not w.maybe_run(drv, settings_of(engine), t0 + timedelta(minutes=4))
    assert w.maybe_run(drv, settings_of(engine), t0 + timedelta(minutes=5))
    from alarm_watch import _set
    _set(engine, "alarm_poll_now_requested_at", "x")
    assert w.maybe_run(drv, settings_of(engine), t0 + timedelta(minutes=6))
    assert settings_of(engine)["alarm_poll_now_requested_at"] == ""
    _set(engine, "alarm_watch_enabled", "false")
    assert not w.maybe_run(drv, settings_of(engine), t0 + timedelta(hours=1))
