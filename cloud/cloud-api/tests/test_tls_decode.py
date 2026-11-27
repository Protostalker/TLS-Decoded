import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tls_decode import decode, decode_inventory

I20100 = ("\x01\r\nI20100\r\r\nNOV 22, 2026  9:50 AM\r\r\n\r\r\n881283 SM SERVICE ST\r\r\n16435 S. FIGUEROA ST\r\r\n"
          "GARDENA CA 90248    \r\r\n310 532-5663        \r\r\n\r\r\nIN-TANK INVENTORY       \r\r\n\r\r\n"
          "TANK PRODUCT             VOLUME TC VOLUME   ULLAGE   HEIGHT    WATER     TEMP\r\r\n"
          "  1  UNLEADED              8924      8842     3108    66.48     0.00    73.13\r\r\n"
          "  2  SUPER                 3179      3146     8584    29.97     0.00    74.28\r\r\n"
          "  3  DIESEL               10368     10306     1664    76.93     0.00    73.28\r\n\r\n&&FA1C\x03")

SHORT_200 = """\x01200
881283 SM SERVICE ST
16435 S. FIGUEROA ST
GARDENA CA 90248
310 532-5663
JUL 31, 2026  6:12 PM
TANK  PRODUCT               GALLONS  INCHES   WATER  DEG F   ULLAGE
  1   UNLEADED                 4175   36.12     0.0   86.8     7857
  2   SUPER                    1394   16.61     0.0   83.2    10369
  3   ETHANOL 85               3960   34.72           81.8     8072
\x03"""

E85_I201 = ("I20100\nNOV 22, 2026  9:50 AM\n\nMOBIL\n23950 LYONS AVE\nNEWHALL CA\n\nIN-TANK INVENTORY\n\n"
            "TANK PRODUCT             VOLUME TC VOLUME   ULLAGE   HEIGHT    WATER     TEMP\n"
            "  1  87 UNLEADED           8924      8842     3108    66.48     0.31    73.13\n"
            "  3  ETHANOL 85            2100      2080     7900    20.10              70.02\n")

def test_i20100():
    r = decode(I20100.encode(), "I20100")
    assert r.ok, r.error
    assert [t.tank_id for t in r.tanks] == [1, 2, 3]
    t = r.tanks[0]
    assert (t.product, t.volume_gallons, t.tc_volume_gallons, t.ullage_gallons, t.height_inches, t.water_inches, t.temperature_f) == \
           ("UNLEADED", 8924, 8842, 3108, 66.48, 0.0, 73.13)
    assert r.tanks[2].volume_gallons == 10368 and r.tanks[2].ullage_gallons == 1664
    assert r.station_name == "881283 SM SERVICE ST"
    assert r.station_address == "16435 S. FIGUEROA ST, GARDENA CA 90248"
    assert r.console_time_text.startswith("NOV 22, 2026")

def test_short_200_with_blank_water():
    r = decode(SHORT_200, "200")
    assert r.ok, r.error
    t1, _, t3 = r.tanks
    assert (t1.volume_gallons, t1.height_inches, t1.water_inches, t1.temperature_f, t1.ullage_gallons) == (4175, 36.12, 0.0, 86.8, 7857)
    assert t3.product == "ETHANOL 85" and t3.volume_gallons == 3960 and t3.water_inches is None and t3.height_inches == 34.72

def test_i20100_blank_water_and_numeric_product():
    r = decode(E85_I201, "I20100")
    assert r.ok
    a, b = r.tanks
    assert a.product == "87 UNLEADED" and a.water_inches == 0.31
    assert b.product == "ETHANOL 85" and b.water_inches is None and b.volume_gallons == 2100 and b.temperature_f == 70.02
    assert r.station_name == "MOBIL"

def test_unsupported_and_garbage():
    assert not decode("\x01I20100 9999FF1B\x03", "I20100").ok
    r = decode("random noise", "I20100")
    assert not r.ok and "header" in r.error

def test_sweep_file_if_present():
    path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "sweep_output.txt")
    if not os.path.exists(path):
        return
    txt = open(path, encoding="utf-8").read()
    block = txt.split("I20100\n" + "=" * 70 + "\n", 1)[1].split("=" * 70, 1)[0]
    r = decode(block, "I20100")
    assert r.ok and len(r.tanks) == 3
