#!/usr/bin/env python3
"""
Build a checksum-valid computer-format i20600 reply containing a Sudden Loss
(or any other tank alarm), for testing the alarm watch on a MOCK stack
(network.mock: true). Writes config/mock_alarms/i20600.txt, which the mock
driver returns instead of its built-in Gardena sample.

    python3 tools/make_alarm_reply.py                 # sudden loss, tank 2, now
    python3 tools/make_alarm_reply.py --tank 1 --type 6 --minutes-ago 90
    python3 tools/make_alarm_reply.py --clear         # remove the override

Run it again with a different time to simulate a second event; the same
time twice is the same event and must NOT notify twice.
"""
import argparse
import os
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "..", "config", "mock_alarms")


def build(tank: int, alarm_type: int, when: datetime, now: datetime) -> str:
    body = (
        "\x01i20600" + now.strftime("%y%m%d%H%M")
        + f"{tank:02d}01" + when.strftime("%y%m%d%H%M") + f"{alarm_type:04X}"
        + "&&"
    )
    cks = (-sum(body.encode("ascii"))) & 0xFFFF
    return body + f"{cks:04X}" + "\x03"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tank", type=int, default=2)
    ap.add_argument("--type", type=int, default=6, help="tank alarm type (6 = sudden loss)")
    ap.add_argument("--minutes-ago", type=int, default=0)
    ap.add_argument("--clear", action="store_true")
    a = ap.parse_args()

    path = os.path.join(OUT_DIR, "i20600.txt")
    if a.clear:
        if os.path.exists(path):
            os.remove(path)
        print("Override removed; mock driver is back to the Gardena sample.")
        return
    os.makedirs(OUT_DIR, exist_ok=True)
    now = datetime.now()
    when = now - timedelta(minutes=a.minutes_ago)
    with open(path, "w", encoding="ascii") as f:
        f.write(build(a.tank, a.type, when, now))
    print(f"Wrote {os.path.normpath(path)}: tank {a.tank} type {a.type:02d} at {when:%Y-%m-%d %H:%M}")


if __name__ == "__main__":
    main()
