"""Alarm report parsing, against real replies captured from the Gardena
TLS-350 on Dec 7, 2026. Run from poller/:  python -m pytest tests -q"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from alarm_parser import (  # noqa: E402
    CLEARED, OCCURRED, AlarmReportError, looks_unsupported, parse_i111, parse_i206,
)
from sample_replies import I11100, I11200, I20600  # noqa: E402




def test_i206_real_gardena_reply():
    r = parse_i206(I20600)
    assert r.console_now == "2612071413"
    assert len(r.events) == 13  # 3 + 3 + 7, empty preset tanks 5-16 contribute none
    by_tank = {}
    for e in r.events:
        by_tank.setdefault(e.number, []).append(e)
    assert sorted(by_tank) == [1, 2, 3]
    t1 = by_tank[1]
    assert {e.alarm_type for e in t1} == {4}
    assert t1[0].console_ts == "2611100921"
    assert t1[0].label == "Tank overfill alarm - Tank 1"
    assert {e.alarm_type for e in by_tank[2]} == {11}
    assert [e.alarm_type for e in by_tank[3]].count(7) == 1  # high product NOV 30 2025
    assert all(e.state == OCCURRED for e in r.events)
    assert not any(e.alarm_type == 6 for e in r.events)  # Gardena never had a sudden loss


def test_i111_real_gardena_reply():
    r = parse_i111(I11100, "i11100")
    assert r.console_now == "2612071419"
    assert len(r.events) == 50
    first = r.events[0]
    assert (first.category, first.sensor_category, first.alarm_type, first.number) == (31, 0, 4, 8)
    assert first.state == CLEARED
    # Tank 1 overfill occurred 11/10 09:21 and cleared 09:25
    t1 = [e for e in r.events if e.category == 2 and e.number == 1]
    assert {(e.state, e.console_ts) for e in t1} == {(CLEARED, "2611100925"), (OCCURRED, "2611100921")}
    # Dispenser pan sensor 7 fuel alarm on Jul 16
    fuel = [e for e in r.events if e.category == 3 and e.alarm_type == 3]
    assert fuel and fuel[0].label == "Sensor fuel alarm - Dispenser pan sensor 7"


def test_same_alarm_from_both_reports_has_same_key():
    """Tank 1 overfill on 11/10 09:21 appears in i20600 AND i11100; it must
    be one event, not two."""
    a = [e for e in parse_i206(I20600).events if e.number == 1 and e.console_ts == "2611100921"][0]
    b = [e for e in parse_i111(I11100, "i11100").events
         if e.category == 2 and e.number == 1 and e.state == OCCURRED][0]
    assert a.event_key == b.event_key


def test_sudden_loss_entry_is_recognized():
    # Tank 2 with one type-06 entry; checksum computed for the synthetic body.
    body = "\x01i2060026120802150201" + "2612080212" + "0006" + "&&"
    cks = (-sum(body.encode())) & 0xFFFF
    raw = body + f"{cks:04X}" + "\x03"
    r = parse_i206(raw)
    assert len(r.events) == 1
    e = r.events[0]
    assert (e.category, e.alarm_type, e.number, e.console_ts) == (2, 6, 2, "2612080212")
    assert e.label == "Tank sudden loss alarm - Tank 2"


def test_corrupt_reply_is_rejected():
    bad = I20600.replace("0004260708", "0004260709")
    with pytest.raises(AlarmReportError, match="checksum"):
        parse_i206(bad)


def test_truncated_reply_is_rejected():
    with pytest.raises(AlarmReportError):
        parse_i206(I20600[:120])


def test_unsupported_command_detected():
    assert looks_unsupported("\x019999FF1B\x03")
    assert not looks_unsupported(I20600)


def test_i112_real_gardena_warnings():
    """Non-priority history (warnings), captured while the console showed
    ISD GROSS PRESSURE WARN and H08 DEGRD COLLECT WARN."""
    r = parse_i111(I11200, "i11200")
    assert r.console_now == "2612091430"
    assert len(r.events) == 50
    gross = r.events[0]
    assert (gross.category, gross.alarm_type, gross.number, gross.state, gross.console_ts) == (30, 2, 1, OCCURRED, "2612090002")
    assert gross.label == "ISD gross pressure warning - ISD site 1"
    hose = r.events[1]
    assert (hose.category, hose.alarm_type, hose.number, hose.state, hose.console_ts) == (31, 3, 8, OCCURRED, "2612080004")
    assert hose.label == "ISD degradation collection warning - ISD hose 8"
    # delivery needed warnings live here too
    assert any(e.category == 2 and e.alarm_type == 11 for e in r.events)


# The console's own screen for the same moment the I11200 reply was taken
# (Gardena, Dec 9 2026). Every record we decode must match it.
GARDENA_SCREEN_I112 = """
ISD GROSS PRES WARN  ALARM  12-09-26 12:02AM
DEGRD COLLECT WARN   ALARM  12-08-26 12:04AM
ISD GROSS PRES WARN  CLEAR  12-02-26 12:22PM
ISD GROSS PRES WARN  ALARM  12-02-26 12:00AM
PRINTER ERROR        CLEAR  12-01-26 11:57AM
PAPER OUT            CLEAR  12-01-26 11:57AM
PAPER OUT            ALARM  12-01-26 11:57AM
PRINTER ERROR        ALARM  12-01-26 11:57AM
PRINTER ERROR        CLEAR  12-01-26 11:57AM
PAPER OUT            CLEAR  12-01-26 11:57AM
PRINTER ERROR        ALARM  12-01-26 11:54AM
PAPER OUT            ALARM  12-01-26 11:54AM
PRINTER ERROR        CLEAR  12-01-26 11:53AM
PRINTER ERROR        ALARM  12-01-26 11:53AM
PRINTER ERROR        CLEAR  12-01-26 11:51AM
PRINTER ERROR        ALARM  12-01-26 11:51AM
PRINTER ERROR        CLEAR  12-01-26 11:50AM
PAPER OUT            CLEAR  12-01-26 11:50AM
PAPER OUT            ALARM  12-01-26 11:50AM
PRINTER ERROR        ALARM  12-01-26 11:50AM
PRINTER ERROR        CLEAR  12-01-26 11:49AM
PRINTER ERROR        ALARM  12-01-26 11:49AM
DEGRD COLLECT WARN   CLEAR  11-23-26 11:59PM
ISD DEGRD PRES WARN  CLEAR  11-22-26 10:19AM
ISD GROSS PRES WARN  CLEAR  11-21-26 11:59PM
PRINTER ERROR        CLEAR  11-20-26  6:12AM
PRINTER ERROR        ALARM  11-20-26  6:12AM
ISD DEGRD PRES WARN  ALARM  11-20-26 12:01AM
DEGRD COLLECT WARN   ALARM  11-17-26 12:02AM
ISD GROSS PRES WARN  ALARM  11-15-26 12:04AM
DELIVERY NEEDED      CLEAR  10-29-26  3:47PM
DELIVERY NEEDED      ALARM  10-29-26 12:06PM
DEGRD COLLECT WARN   CLEAR  10-08-26 11:59PM
DEGRD COLLECT WARN   ALARM  10-08-26 12:05AM
DEGRD COLLECT WARN   CLEAR   9-30-26 11:46AM
DEGRD COLLECT WARN   ALARM   9-30-26 12:03AM
DEGRD COLLECT WARN   CLEAR   9-28-26 11:59PM
DEGRD COLLECT WARN   ALARM   9-28-26 12:02AM
DEGRD COLLECT WARN   CLEAR   9-25-26 11:59PM
DEGRD COLLECT WARN   ALARM   9-25-26 12:03AM
DEGRD COLLECT WARN   CLEAR   9-21-26 11:59PM
DEGRD COLLECT WARN   ALARM   9-19-26 12:03AM
PRINTER ERROR        CLEAR   9-12-26  5:07PM
PAPER OUT            CLEAR   9-12-26  5:07PM
PRINTER ERROR        ALARM   9-12-26  5:07PM
PAPER OUT            ALARM   9-12-26  5:07PM
PRINTER ERROR        CLEAR   9-12-26  5:07PM
PAPER OUT            CLEAR   9-12-26  5:07PM
PAPER OUT            ALARM   9-12-26  5:07PM
PRINTER ERROR        ALARM   9-12-26  5:07PM
"""

SCREEN_NAMES = {
    "ISD GROSS PRES WARN": "ISD gross pressure warning",
    "ISD DEGRD PRES WARN": "ISD degradation pressure warning",
    "DEGRD COLLECT WARN": "ISD degradation collection warning",
    "PRINTER ERROR": "Printer error",
    "PAPER OUT": "Printer out of paper",
    "DELIVERY NEEDED": "Tank delivery needed warning",
}


def test_i112_matches_the_console_screen_line_for_line():
    from datetime import datetime
    screen = []
    for line in GARDENA_SCREEN_I112.strip().splitlines():
        name, rest = line[:21].strip(), line[21:].split()
        state = OCCURRED if rest[0] == "ALARM" else CLEARED
        when = datetime.strptime(f"{rest[1]} {rest[2]}", "%m-%d-%y %I:%M%p")
        screen.append((SCREEN_NAMES[name], state, when))
    events = parse_i111(I11200, "i11200").events
    assert len(events) == len(screen) == 50
    for ev, (name, state, when) in zip(events, screen):
        assert ev.label.startswith(name), (ev.label, name)
        assert ev.state == state
        assert ev.console_time == when
