"""
Veeder-Root TLS-300/350 alarm code tables (Serial Interface Manual 576013-635).

Used to turn the numeric fields of the computer-format alarm reports
(i20600 in-tank alarm history, i11100/i11200 priority/non-priority alarm
history) into readable labels. Codes we don't have a name for still get a
usable label ("Tank alarm type 31"), so an unknown code is never dropped.

Verified against a live TLS-350 (Gardena, Dec 2026): tank types 04 Overfill,
07 High Product, 11 Delivery Needed, liquid sensor type 04 Sensor Out.
"""

# AA: alarm/warning category
CATEGORIES = {
    1: "System",
    2: "Tank",
    3: "Liquid sensor",
    4: "Vapor sensor",
    5: "Input",
    6: "Volumetric line leak",
    7: "Groundwater sensor",
    8: "Type A sensor",
    12: "Type B sensor",
    13: "Universal sensor",
    14: "Auto-dial fax",
    18: "Mechanical dispenser interface",
    19: "Electronic dispenser interface",
    20: "Product",
    21: "Pressure line leak",
    26: "Wireless PLLD",
    28: "Smart sensor",
    29: "Modbus",
    30: "ISD site",
    31: "ISD hose",
    32: "ISD vapor flow meter",
    33: "PMC",
    34: "Pump relay monitor",
    35: "VMCI dispenser interface",
    36: "VMC",
    99: "Externally detected",
}

# cc: sensor category (only meaningful for sensor alarm categories)
SENSOR_CATEGORIES = {
    0: "",
    1: "Annular",
    2: "Dispenser pan",
    3: "Monitoring well",
    4: "STP sump",
    5: "Piping sump",
}

SYSTEM = 1
TANK = 2
SUDDEN_LOSS = 6

# NN for category 01 (system). Confirmed against the Gardena console's own
# alarm history screen, Dec 9 2026.
SYSTEM_TYPES = {
    1: "Printer out of paper",
    2: "Printer error",
}

# NN for category 02 (tank)
TANK_TYPES = {
    1: "Tank setup data warning",
    2: "Tank leak alarm",
    3: "Tank high water alarm",
    4: "Tank overfill alarm",
    5: "Tank low product alarm",
    6: "Tank sudden loss alarm",
    7: "Tank high product alarm",
    8: "Tank invalid fuel level alarm",
    9: "Tank probe out alarm",
    10: "Tank high water warning",
    11: "Tank delivery needed warning",
    12: "Tank maximum product alarm",
    13: "Tank gross leak test fail alarm",
    14: "Tank periodic leak test fail alarm",
    15: "Tank annual leak test fail alarm",
    16: "Tank periodic test needed warning",
    17: "Tank annual test needed warning",
    18: "Tank periodic test needed alarm",
    19: "Tank annual test needed alarm",
    20: "Tank leak test active",
    21: "Tank no CSLD idle time warning",
}

# NN shared by sensor categories 03, 04, 07, 08, 12, 13
SENSOR_TYPES = {
    2: "Sensor setup data warning",
    3: "Sensor fuel alarm",
    4: "Sensor out alarm",
    5: "Sensor short alarm",
    6: "Sensor water alarm",
    7: "Sensor water out alarm",
    8: "Sensor high liquid alarm",
    9: "Sensor low liquid alarm",
    10: "Sensor liquid warning",
}
_SENSOR_CATS = {3, 4, 7, 8, 12, 13}

# ISD (in-station diagnostics, CARB vapor recovery). Names confirmed against
# a live console screen at Gardena (Dec 9 2026); other ISD codes still get
# the generic "ISD site alarm type NN" label until we see them named.
ISD_SITE = 30
ISD_HOSE = 31
ISD_SITE_TYPES = {
    2: "ISD gross pressure warning",
    4: "ISD degradation pressure warning",
}
ISD_HOSE_TYPES = {
    3: "ISD degradation collection warning",
}


def type_label(category: int, alarm_type: int) -> str:
    if category == TANK and alarm_type in TANK_TYPES:
        return TANK_TYPES[alarm_type]
    if category == SYSTEM and alarm_type in SYSTEM_TYPES:
        return SYSTEM_TYPES[alarm_type]
    if category in _SENSOR_CATS and alarm_type in SENSOR_TYPES:
        return SENSOR_TYPES[alarm_type]
    if category == ISD_SITE and alarm_type in ISD_SITE_TYPES:
        return ISD_SITE_TYPES[alarm_type]
    if category == ISD_HOSE and alarm_type in ISD_HOSE_TYPES:
        return ISD_HOSE_TYPES[alarm_type]
    return f"{CATEGORIES.get(category, f'Category {category:02d}')} alarm type {alarm_type:02d}"


def event_label(category: int, sensor_category: int, alarm_type: int, number: int) -> str:
    """Human label, e.g. 'Tank sudden loss alarm - Tank 2' or
    'Sensor out alarm - Dispenser pan sensor 4'."""
    base = type_label(category, alarm_type)
    if category == TANK:
        return f"{base} - Tank {number}"
    if category in _SENSOR_CATS:
        where = SENSOR_CATEGORIES.get(sensor_category, "")
        return f"{base} - {where + ' ' if where else ''}sensor {number}".replace("  ", " ")
    if category == SYSTEM:
        return base
    cat = CATEGORIES.get(category, f"Category {category:02d}")
    return f"{base} - {cat} {number}" if number else base


def catalog() -> list[dict]:
    """Every alarm type we can name, for settings pickers."""
    out = [{"category": TANK, "alarm_type": t, "label": n} for t, n in TANK_TYPES.items()]
    out += [{"category": 3, "alarm_type": t, "label": f"Liquid sensor: {n}"} for t, n in SENSOR_TYPES.items()]
    out += [{"category": SYSTEM, "alarm_type": t, "label": n} for t, n in SYSTEM_TYPES.items()]
    out += [{"category": ISD_SITE, "alarm_type": t, "label": n} for t, n in ISD_SITE_TYPES.items()]
    out += [{"category": ISD_HOSE, "alarm_type": t, "label": n} for t, n in ISD_HOSE_TYPES.items()]
    return out
