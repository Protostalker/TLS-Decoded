"""
Parsers for the TLS-300/350 computer-format alarm reports.

All three share the same envelope:

    <SOH> iCCCCC YYMMDDHHmm  ...data...  && CCCC <ETX>

where iCCCCC echoes the command, YYMMDDHHmm is the console's current local
time, && marks the end of data and CCCC is a 16-bit checksum: the sum of
every byte from SOH through the second '&', plus CCCC, is 0 (mod 65536).

  i20600  In-tank alarm history, all tanks. Per tank:
              TT  (tank number, decimal)
              NN  (entry count, hex)
              NN x [ YYMMDDHHmm  TTTT (alarm type, 4 hex digits) ]
          The console keeps the 3 most recent of each alarm type per tank.
          Every entry is an "alarm occurred" event.

  i11100  Priority alarm history (alarms), and
  i11200  Non-priority alarm history (warnings). Fixed 20-char records:
              AA cc NN TT SS YYMMDDHHmm
          AA category, cc sensor category, NN alarm type (decimal),
          TT tank/sensor number, SS state (01 cleared, 02 occurred).

Every event gets a stable key built only from what the console reported,
so the same alarm seen on any later poll (or from both i20600 and i11100)
maps to the same key and is stored once. That's what stops an alarm from
an hour ago from being flagged again on the next 5-minute poll.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from alarm_codes import event_label

SOH = "\x01"
ETX = "\x03"

OCCURRED = "occurred"
CLEARED = "cleared"
_STATES = {1: CLEARED, 2: OCCURRED}


class AlarmReportError(ValueError):
    pass


@dataclass
class AlarmEvent:
    source_cmd: str
    category: int
    sensor_category: int
    alarm_type: int
    number: int          # tank or sensor number
    state: str           # "occurred" | "cleared"
    console_ts: str      # YYMMDDHHmm, console local time
    label: str

    @property
    def event_key(self) -> str:
        return (
            f"{self.category:02d}:{self.sensor_category:02d}:{self.alarm_type:02d}:"
            f"{self.number:02d}:{self.state}:{self.console_ts}"
        )

    @property
    def console_time(self) -> datetime:
        return parse_console_ts(self.console_ts)


@dataclass
class AlarmReport:
    command: str
    console_now: str          # YYMMDDHHmm from the reply header
    events: list[AlarmEvent]


def parse_console_ts(ts: str) -> datetime:
    """YYMMDDHHmm -> naive datetime in the console's local time."""
    return datetime.strptime(ts, "%y%m%d%H%M")


def _envelope(raw: str, command: str) -> tuple[str, str]:
    """Validate the envelope and checksum. Returns (console_now, data)."""
    start = raw.find(command)
    if start < 0:
        snippet = raw.strip()[:80]
        raise AlarmReportError(f"No {command} echo in reply (got {snippet!r})")
    end = raw.find("&&", start)
    if end < 0:
        raise AlarmReportError(f"{command} reply has no && terminator (incomplete read?)")
    body = raw[start:end]
    cks_txt = raw[end + 2:end + 6]
    if len(cks_txt) == 4:
        try:
            cks = int(cks_txt, 16)
        except ValueError:
            raise AlarmReportError(f"{command} checksum field {cks_txt!r} isn't hex")
        total = sum((SOH + body + "&&").encode("ascii", errors="replace")) + cks
        if total & 0xFFFF:
            raise AlarmReportError(f"{command} checksum mismatch (corrupt read)")
    else:
        raise AlarmReportError(f"{command} reply is missing its checksum")

    header = body[len(command):]
    if len(header) < 10 or not header[:10].isdigit():
        raise AlarmReportError(f"{command} reply has no timestamp header")
    console_now = header[:10]
    parse_console_ts(console_now)  # raises ValueError if garbage
    return console_now, header[10:]


def parse_i206(raw: str, command: str = "i20600") -> AlarmReport:
    console_now, data = _envelope(raw, command)
    events: list[AlarmEvent] = []
    pos = 0
    while pos < len(data):
        if pos + 4 > len(data):
            raise AlarmReportError(f"{command}: truncated tank block at {pos}")
        try:
            tank = int(data[pos:pos + 2])
            count = int(data[pos + 2:pos + 4], 16)
        except ValueError:
            raise AlarmReportError(f"{command}: bad tank block {data[pos:pos + 4]!r}")
        pos += 4
        for _ in range(count):
            rec = data[pos:pos + 14]
            if len(rec) < 14:
                raise AlarmReportError(f"{command}: truncated entry for tank {tank}")
            ts, typ = rec[:10], rec[10:]
            try:
                parse_console_ts(ts)
                alarm_type = int(typ, 16)
            except ValueError:
                raise AlarmReportError(f"{command}: bad entry {rec!r} for tank {tank}")
            events.append(AlarmEvent(
                source_cmd=command, category=2, sensor_category=0, alarm_type=alarm_type,
                number=tank, state=OCCURRED, console_ts=ts,
                label=event_label(2, 0, alarm_type, tank),
            ))
            pos += 14
    return AlarmReport(command=command, console_now=console_now, events=events)


def parse_i111(raw: str, command: str = "i11100") -> AlarmReport:
    """Also handles i11200 (same record layout)."""
    console_now, data = _envelope(raw, command)
    if len(data) % 20:
        raise AlarmReportError(f"{command}: data length {len(data)} isn't a multiple of 20")
    events: list[AlarmEvent] = []
    for pos in range(0, len(data), 20):
        rec = data[pos:pos + 20]
        try:
            aa, cc, nn, tt, ss = (int(rec[i:i + 2]) for i in range(0, 10, 2))
            ts = rec[10:]
            parse_console_ts(ts)
        except ValueError:
            raise AlarmReportError(f"{command}: bad record {rec!r}")
        state = _STATES.get(ss)
        if state is None:
            continue  # unknown state code; skip rather than guess
        events.append(AlarmEvent(
            source_cmd=command, category=aa, sensor_category=cc, alarm_type=nn,
            number=tt, state=state, console_ts=ts,
            label=event_label(aa, cc, nn, tt),
        ))
    return AlarmReport(command=command, console_now=console_now, events=events)


PARSERS = {
    "i20600": parse_i206,
    "i11100": parse_i111,
    "i11200": parse_i111,
}


def parse_report(command: str, raw: str) -> AlarmReport:
    return PARSERS[command](raw, command)


def looks_unsupported(raw: str) -> bool:
    """The console answers an unknown/unsupported function code with
    9999FF1B instead of an echo."""
    return "9999FF1B" in raw
