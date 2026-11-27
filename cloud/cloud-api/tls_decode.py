"""
Server-side decoder for raw TLS-350 console responses uploaded by ESP32
edge devices (routers/devices.py).

The device is deliberately dumb: it sends SOH + command, captures the raw
bytes up to ETX, and uploads them base64-encoded. All parsing happens here
so a parser fix or a new report type is a cloud deploy, not a firmware
update.

Supported reports (display / "I" format):
  I20100  In-tank inventory. Columns:
          TANK PRODUCT  VOLUME  TC VOLUME  ULLAGE  HEIGHT  WATER  TEMP
  200     Short inventory the PC poller uses (poller/network_driver.py).
          Columns: TANK PRODUCT  GALLONS  INCHES  WATER  DEG F  ULLAGE

Rather than assuming one column order, the header line is read and each
numeric column is mapped by name. Values are right-aligned under their
header labels, but product names can contain digits ("ETHANOL 85") and
WATER can print blank on tanks without a water float, so rows are parsed
from the right using the header's column list, and a blank WATER is
detected by the decimal-point pattern (HEIGHT/WATER/TEMP always print with
a decimal, VOLUME/ULLAGE never do).

Station header (site name + address) is extracted the same way the PC
poller does it, for the cloud map pin auto-fill.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

SOH = "\x01"
ETX = "\x03"
UNSUPPORTED_MARKER = "9999FF1B"


@dataclass
class DecodedTank:
    tank_id: int
    product: str
    volume_gallons: Optional[float]
    tc_volume_gallons: Optional[float]
    ullage_gallons: Optional[float]
    height_inches: Optional[float]
    water_inches: Optional[float]
    temperature_f: Optional[float]


@dataclass
class DecodedReport:
    command: str
    ok: bool
    tanks: list[DecodedTank] = field(default_factory=list)
    station_name: Optional[str] = None
    station_address: Optional[str] = None
    console_time_text: Optional[str] = None
    error: Optional[str] = None


# Header label -> field name. Order matters for multi-word labels.
_COLUMN_ALIASES = [
    ("TC VOLUME", "tc_volume_gallons"),
    ("TC VOL", "tc_volume_gallons"),
    ("VOLUME", "volume_gallons"),
    ("GALLONS", "volume_gallons"),
    ("ULLAGE", "ullage_gallons"),
    ("HEIGHT", "height_inches"),
    ("INCHES", "height_inches"),
    ("WATER", "water_inches"),
    ("DEG F", "temperature_f"),
    ("TEMP", "temperature_f"),
]
_DECIMAL_FIELDS = {"height_inches", "water_inches", "temperature_f"}

_COLUMN_HEADER_RE = re.compile(r"^\s*TANK\s+PRODUCT", re.IGNORECASE)
_DATA_ROW_RE = re.compile(r"^\s{0,4}(\d{1,2})\s+\S")
_COMMAND_ECHO_RE = re.compile(r"^[A-Za-z]?\d{3,6}$")
_PHONE_LINE_RE = re.compile(r"^\(?\d{3}\)?[\s-]?\d{3}-\d{4}$")
_TIMESTAMP_LINE_RE = re.compile(
    r"^(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?\s+\d{1,2},?\s+\d{4}",
    re.IGNORECASE,
)
_REPORT_TITLE_RE = re.compile(r"^(IN-TANK INVENTORY|INVENTORY REPORT|TANK INVENTORY)\b", re.IGNORECASE)


def _clean(raw: bytes | str) -> str:
    text = raw.decode("ascii", errors="replace") if isinstance(raw, bytes) else raw
    if SOH in text:
        text = text[text.index(SOH) + 1:]
    if ETX in text:
        text = text[: text.index(ETX)]
    return text.replace("\r", "")


def _header_columns(header: str) -> list[str]:
    """'TANK PRODUCT VOLUME TC VOLUME ULLAGE ...' -> ordered field names
    for the numeric columns (everything after PRODUCT)."""
    rest = re.sub(r"^\s*TANK\s+PRODUCT", "", header, flags=re.IGNORECASE).upper()
    cols: list[str] = []
    pos = 0
    while pos < len(rest):
        if rest[pos].isspace():
            pos += 1
            continue
        for label, name in _COLUMN_ALIASES:
            if rest.startswith(label, pos):
                cols.append(name)
                pos += len(label)
                break
        else:
            # Unknown label: skip the word, keep a placeholder so counts align.
            m = re.match(r"\S+", rest[pos:])
            cols.append("_unknown")
            pos += m.end() if m else 1
    return cols


def _num(tok: str) -> float:
    return float(tok.replace(",", ""))


def _is_number(tok: str) -> bool:
    try:
        _num(tok)
        return True
    except ValueError:
        return False


def _mask(names: list[str]) -> list[bool]:
    return [n in _DECIMAL_FIELDS for n in names]


def _parse_row(line: str, cols: list[str]) -> Optional[DecodedTank]:
    """Map trailing numeric tokens onto the header's columns.

    Two candidate layouts: all columns, or all columns minus WATER (printed
    blank). Pick the one whose decimal pattern matches the trailing tokens
    (HEIGHT/WATER/TEMP always have a decimal point, VOLUME/ULLAGE never do).
    This also stops a product name ending in a number ("ETHANOL 85") from
    being read as a value.
    """
    tokens = line.split()
    if len(tokens) < 3:
        return None
    try:
        tank_id = int(tokens[0])
    except ValueError:
        return None
    body = tokens[1:]

    candidates = [cols]
    if "water_inches" in cols:
        candidates.append([c for c in cols if c != "water_inches"])

    chosen: Optional[list[str]] = None
    for names in candidates:
        k = len(names)
        if len(body) < k:
            continue
        tail = body[-k:]
        if not all(_is_number(t) for t in tail):
            continue
        if [("." in t) for t in tail] == _mask(names):
            chosen = names
            break
    if chosen is None:
        # No exact pattern match (odd formatting). Fall back to the longest
        # layout that has enough numeric tokens.
        for names in candidates:
            k = len(names)
            if len(body) >= k and all(_is_number(t) for t in body[-k:]):
                chosen = names
                break
    if chosen is None:
        return None

    k = len(chosen)
    values = {name: _num(tok) for name, tok in zip(chosen, body[-k:]) if name != "_unknown"}
    product = " ".join(body[:-k]).strip()
    return DecodedTank(
        tank_id=tank_id,
        product=product,
        volume_gallons=values.get("volume_gallons"),
        tc_volume_gallons=values.get("tc_volume_gallons"),
        ullage_gallons=values.get("ullage_gallons"),
        height_inches=values.get("height_inches"),
        water_inches=values.get("water_inches"),
        temperature_f=values.get("temperature_f"),
    )


def _parse_station_header(lines: list[str]) -> tuple[Optional[str], Optional[str], Optional[str]]:
    header: list[str] = []
    ts = None
    for line in lines:
        if _COLUMN_HEADER_RE.match(line):
            break
        s = line.strip()
        if not s:
            continue
        if _TIMESTAMP_LINE_RE.match(s):
            ts = s
            continue
        if _COMMAND_ECHO_RE.match(s) or _PHONE_LINE_RE.match(s) or _REPORT_TITLE_RE.match(s):
            continue
        header.append(s)
    if len(header) < 2:
        return None, None, ts
    return header[0], ", ".join(header[1:]), ts


def decode_inventory(raw: bytes | str, command: str = "I20100") -> DecodedReport:
    text = _clean(raw)
    if UNSUPPORTED_MARKER in text:
        return DecodedReport(command=command, ok=False, error="Console says this command is not supported (9999FF1B)")
    lines = text.split("\n")
    header_idx = next((i for i, l in enumerate(lines) if _COLUMN_HEADER_RE.match(l)), None)
    if header_idx is None:
        snippet = " | ".join(l.strip() for l in lines if l.strip())[:160]
        return DecodedReport(command=command, ok=False, error=f"No 'TANK PRODUCT' header found. Start: {snippet!r}")

    cols = _header_columns(lines[header_idx])
    name, address, ts = _parse_station_header(lines[:header_idx])
    tanks: list[DecodedTank] = []
    for line in lines[header_idx + 1:]:
        if not _DATA_ROW_RE.match(line):
            if line.strip() and tanks:
                break  # end of table
            continue
        t = _parse_row(line, cols)
        if t:
            tanks.append(t)
    if not tanks:
        return DecodedReport(command=command, ok=False, station_name=name, station_address=address,
                             console_time_text=ts, error="Header found but no tank rows")
    return DecodedReport(command=command, ok=True, tanks=tanks, station_name=name,
                         station_address=address, console_time_text=ts)


def decode(raw: bytes | str, command: str) -> DecodedReport:
    """Dispatch by command. Unknown commands are stored raw only."""
    cmd = command.upper().lstrip("\x01")
    if cmd in ("I20100", "200", "I20101", "I20102", "I20103", "I20104") or cmd.startswith("I201"):
        return decode_inventory(raw, command)
    return DecodedReport(command=command, ok=True, error=None)
