"""
T1 (station-scoped dashboard, reused by the cloud-served frontend for
whichever station is selected) + T2 (station picker list, combined stats
across a user's assigned stations). All reads come from the cloud DB's
mirrored copy — never from a station directly, per the Option B design.

Stats logic mirrors api/routers/insights.py's `_compute_tank_stats` /
`get_stats_summary` pattern, adapted to read from cloud_* tables scoped by
station_id, and to loop over stations (not just tanks) for the T2 combined
view — "same pattern one level up," as the design doc puts it.
"""
import csv
import io
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from auth import assigned_station_ids, get_current_user, require_admin, require_not_degraded, require_station_access
from database import get_db
from delivery import delivery_progress
from models import (
    CloudDeliveryEvent, CloudFuelPrice, CloudReading, CloudTank, DeliveryRun,
    DeliveryStop, DeliveryStopItem, FuelOrder, PendingPriceUpdate,
    PendingTankUpdate, Station, Tanker, TankerLoad, User,
)
from schemas import (
    PredictionOut, PriceUpdateRequest, ReadingOut, StationDashboardOut, StationOut,
    CloudLabelRequest, TankConfigUpdateOut, TankConfigUpdateRequest, TankOut, TankReorderRequest,
)
from weather import get_station_weather
from forecast import (
    FORECAST_RANGES, PROFILE_DAYS, build_hourly_profile, holiday_profile_for_dates,
    tank_series, window_grid,
)
from holidays import holidays_in_range, past_occurrences

# Every route here serves station data to T1/T2 — gated by license state, per
# the dev handoff doc's degraded-mode answer: non-admins lose ALL data
# access while degraded, admins are unaffected. See auth.require_not_degraded.
router = APIRouter(dependencies=[Depends(require_not_degraded)])


def _station_out(db: Session, s: Station) -> StationOut:
    from models import Customer
    cust = db.query(Customer).filter(Customer.id == s.customer_id).first()
    return StationOut(
        id=s.id, name=s.name, customer_id=s.customer_id,
        customer_name=cust.name if cust else None,
        sync_interval_minutes=s.sync_interval_minutes, last_sync_at=s.last_sync_at, active=s.active,
        zip_code=s.zip_code, timezone=s.timezone,
        address=s.address, lat=s.lat, lng=s.lng,
        brand_preset=s.brand_preset, brand_primary_color=s.brand_primary_color,
        brand_secondary_color=s.brand_secondary_color, brand_accent_color=s.brand_accent_color,
        brand_logo_data_url=s.brand_logo_data_url,
    )


# ── T2: station picker ───────────────────────────────────────────────────────

@router.get("/me/stations", response_model=list[StationOut])
def my_stations(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ids = assigned_station_ids(db, user)
    stations = db.query(Station).filter(Station.id.in_(ids)).order_by(Station.name).all() if ids else []
    return [_station_out(db, s) for s in stations]


# ── Map (T2 + supplier) ──────────────────────────────────────────────────────
#
# Pins for whichever stations this user is allowed to see — assigned_station_ids
# is the SAME access-control helper every other T1/T2/supplier route uses, so
# a user assigned to 2 of a customer's 5 stations sees exactly those 2 pins,
# never the other 3, same as the station picker list. Admins see every active
# station with a pin set, same "sees everything" rule as elsewhere.

@router.get("/stations/map")
def stations_map(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ids = assigned_station_ids(db, user)
    stations = (
        db.query(Station)
        .filter(Station.id.in_(ids), Station.active == True, Station.lat.isnot(None), Station.lng.isnot(None))  # noqa: E712
        .all()
        if ids else []
    )

    out = []
    for s in stations:
        tanks = db.query(CloudTank).filter(CloudTank.station_id == s.id, CloudTank.active == True).all()  # noqa: E712
        min_pct: Optional[float] = None
        for tank in tanks:
            reading = (
                db.query(CloudReading)
                .filter(CloudReading.station_id == s.id, CloudReading.tank_local_id == tank.local_id)
                .order_by(CloudReading.polled_at.desc())
                .first()
            )
            if reading and reading.volume_gallons is not None and tank.capacity_gallons:
                pct = reading.volume_gallons / tank.capacity_gallons
                if min_pct is None or pct < min_pct:
                    min_pct = pct
        # Delivery in transit, if any. Two independent sources, checked in
        # order — a daisy-chain DeliveryStop (Phase 3's fleet system) wins
        # over the older single-station FuelOrder timer (Phase 2) if a
        # station somehow has both active at once, since the fleet system
        # is the richer/newer path. Both reduce to the same delivery.py
        # shape, so the frontend doesn't need to know which one it got.
        active_stop = (
            db.query(DeliveryStop)
            .filter(DeliveryStop.station_id == s.id, DeliveryStop.status == "in_transit")
            .order_by(DeliveryStop.started_at.desc())
            .first()
        )
        delivery = delivery_progress(active_stop) if active_stop else None
        if delivery is None:
            # Same notion of "active" as supplier.py's _active_snooze,
            # duplicated rather than cross-imported (routers don't import
            # each other in this codebase; see models.FuelOrder).
            active_order = (
                db.query(FuelOrder)
                .filter(FuelOrder.station_id == s.id, FuelOrder.snoozed_until > datetime.now(tz=timezone.utc))
                .order_by(FuelOrder.ordered_at.desc())
                .first()
            )
            delivery = delivery_progress(active_order)

        out.append({
            "id": s.id, "name": s.name, "lat": s.lat, "lng": s.lng, "address": s.address,
            "last_sync_at": s.last_sync_at,
            "urgency_pct": round(min_pct, 4) if min_pct is not None else None,
            "delivery": delivery,
        })
    return out


# ── Shared stats calc ────────────────────────────────────────────────────────

def _latest_reading(db: Session, station_id: int, tank_local_id: int) -> Optional[CloudReading]:
    return (
        db.query(CloudReading)
        .filter(CloudReading.station_id == station_id, CloudReading.tank_local_id == tank_local_id)
        .order_by(CloudReading.polled_at.desc())
        .first()
    )


def _consumed_since(db: Session, station_id: int, tank_local_id: int, since: datetime) -> Optional[float]:
    rows = (
        db.query(CloudReading)
        .filter(
            CloudReading.station_id == station_id, CloudReading.tank_local_id == tank_local_id,
            CloudReading.polled_at >= since, CloudReading.volume_gallons.isnot(None),
        )
        .order_by(CloudReading.polled_at.asc())
        .all()
    )
    if len(rows) < 2:
        return None
    total = 0.0
    for i in range(1, len(rows)):
        delta = rows[i - 1].volume_gallons - rows[i].volume_gallons
        if delta > 0:
            total += delta
    return round(total, 1)


def _effective_margin(db: Session, station_id: int, tank_local_id: int, at: datetime) -> Optional[float]:
    row = (
        db.query(CloudFuelPrice)
        .filter(
            CloudFuelPrice.station_id == station_id, CloudFuelPrice.tank_local_id == tank_local_id,
            CloudFuelPrice.effective_at <= at,
        )
        .order_by(CloudFuelPrice.effective_at.desc())
        .first()
    )
    if not row:
        return None
    cost = float(row.cost_per_gallon or 0)
    tax = float(row.tax_fees_per_gallon or 0)
    sale = float(row.sale_price_per_gallon or 0)
    return round(sale - cost - tax, 6)


def _consumption_rate_gal_per_hour(db: Session, station_id: int, tank_local_id: int, window_hours: int = 168) -> Optional[float]:
    rows = db.execute(
        text(
            """
            SELECT polled_at, volume_gallons FROM cloud_readings
            WHERE station_id = :sid AND tank_local_id = :tlid
              AND polled_at >= NOW() - (:hrs * INTERVAL '1 hour')
              AND volume_gallons IS NOT NULL
            ORDER BY polled_at ASC
            """
        ),
        {"sid": station_id, "tlid": tank_local_id, "hrs": window_hours},
    ).fetchall()
    total_consumed, total_hours = 0.0, 0.0
    for i in range(1, len(rows)):
        prev_t, prev_v = rows[i - 1]
        curr_t, curr_v = rows[i]
        hrs = (curr_t - prev_t).total_seconds() / 3600.0
        delta = prev_v - curr_v
        if hrs > 0 and delta > 0:
            total_consumed += delta
            total_hours += hrs
    return round(total_consumed / total_hours, 4) if total_hours > 0 else None


def station_tz(station: Station) -> ZoneInfo:
    """Station's calendar-day timezone for 'today'/day-by-day math — matches
    api/routers/insights.py's STATION_TZ on the station side. Falls back to
    Pacific (this codebase's original/only station) if unset; set explicitly
    from T3 (Admin -> Stations -> Timezone) for stations elsewhere."""
    try:
        return ZoneInfo(station.timezone) if station.timezone else ZoneInfo("America/Los_Angeles")
    except Exception:
        return ZoneInfo("America/Los_Angeles")


def _build_daily_breakdown(db: Session, station_id: int, tank_local_id: int, num_days: int, tz: ZoneInfo) -> list[dict]:
    """Port of api/routers/insights.py's _build_daily_breakdown, scoped to
    the cloud mirror's station_id/tank_local_id — day-by-day gallons valued
    at the price *in effect on that day*, not today's price applied
    retroactively. This is what total_margin_7d/30d must sum, or a
    mid-week price change silently over/under-values the whole window."""
    today_local = datetime.now(tz=tz).date()
    day_starts = [
        datetime(*(today_local - timedelta(days=num_days - 1 - i)).timetuple()[:3], tzinfo=tz)
        for i in range(num_days)
    ]
    window_start = day_starts[0] - timedelta(hours=2)
    window_end = day_starts[-1] + timedelta(days=1)

    rows = (
        db.query(CloudReading)
        .filter(
            CloudReading.station_id == station_id, CloudReading.tank_local_id == tank_local_id,
            CloudReading.polled_at >= window_start, CloudReading.polled_at < window_end,
            CloudReading.volume_gallons.isnot(None),
        )
        .order_by(CloudReading.polled_at.asc())
        .all()
    )

    day_gallons: dict = {ds.date(): 0.0 for ds in day_starts}
    for i in range(1, len(rows)):
        prev, curr = rows[i - 1], rows[i]
        delta = prev.volume_gallons - curr.volume_gallons
        if delta <= 0:
            continue
        curr_day = curr.polled_at.astimezone(tz).date()
        if curr_day in day_gallons:
            day_gallons[curr_day] = round(day_gallons[curr_day] + delta, 1)

    breakdown = []
    for ds in day_starts:
        d = ds.date()
        gallons = day_gallons.get(d, 0.0)
        mpg = _effective_margin(db, station_id, tank_local_id, ds)
        breakdown.append({
            "date": d.isoformat(), "gallons": gallons,
            "margin_per_gallon": mpg,
            "margin_dollars": round(gallons * mpg, 2) if mpg is not None else None,
        })
    return breakdown


def _safe_margin_sum(breakdown: list[dict]) -> Optional[float]:
    vals = [e["margin_dollars"] for e in breakdown if e["margin_dollars"] is not None]
    return round(sum(vals), 2) if vals else None


def _compute_tank_stats(db: Session, station: Station, tank: CloudTank) -> dict:
    station_id = station.id
    tz = station_tz(station)
    now = datetime.now(tz=timezone.utc)

    # "Today" = midnight in the STATION's own local timezone, not UTC — a
    # station well west of UTC (e.g. Pacific) would otherwise show a
    # truncated "today" for most of the afternoon/evening. Matches the
    # station's own local dashboard exactly (see insights.py).
    now_local = datetime.now(tz=tz)
    today_start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    today_consumed = _consumed_since(db, station_id, tank.local_id, today_start_local)

    # Rolling 7-day window — no calendar boundary involved, UTC is fine.
    week_consumed = _consumed_since(db, station_id, tank.local_id, now - timedelta(days=7))

    rate = _consumption_rate_gal_per_hour(db, station_id, tank.local_id, 720)  # 30d
    avg_daily = round(rate * 24, 1) if rate else None

    last_delivery = (
        db.query(CloudDeliveryEvent)
        .filter(CloudDeliveryEvent.station_id == station_id, CloudDeliveryEvent.tank_local_id == tank.local_id)
        .order_by(CloudDeliveryEvent.detected_at.desc())
        .first()
    )
    days_since_delivery = (
        round((now - last_delivery.detected_at).total_seconds() / 86400.0, 1) if last_delivery else None
    )

    latest = _latest_reading(db, station_id, tank.local_id)
    water = latest.water_inches if latest else None
    current_volume = latest.volume_gallons if latest and latest.volume_gallons else None

    # Day-by-day margin breakdown — each day's gallons valued at the price
    # that was actually in effect that day, then summed. Replaces the old
    # "week_consumed * today's current margin" shortcut, which overstates
    # (or understates) the week whenever a price changed mid-week.
    breakdown_7d = _build_daily_breakdown(db, station_id, tank.local_id, 7, tz)

    current_margin = _effective_margin(db, station_id, tank.local_id, now)
    today_profit = (
        round(today_consumed * current_margin, 2)
        if today_consumed is not None and current_margin is not None else None
    )
    week_margin = _safe_margin_sum(breakdown_7d)

    return {
        "tank_local_id": tank.local_id,
        # Effective labels: a cloud-only override wins over the mirrored
        # value so every consumer (supplier stats included) sees the
        # corrected grade. Flags + note let the UI mark it as temporary.
        "tank_name": tank.name_override or tank.name,
        "product": tank.product_override or tank.product,
        "name_overridden": tank.name_override is not None,
        "product_overridden": tank.product_override is not None,
        "override_note": tank.override_note,
        "capacity_gallons": tank.capacity_gallons,
        "today_consumed_gallons": today_consumed,
        "today_profit_dollars": today_profit,
        "week_consumed_gallons": week_consumed,
        "total_margin_7d": week_margin,
        "avg_daily_gallons_30d": avg_daily,
        "days_since_last_delivery": days_since_delivery,
        "water_inches_latest": round(water, 2) if water is not None else None,
        "water_alert": bool(water is not None and water >= 1.0),
        "current_volume_gallons": current_volume,
        "current_margin_per_gallon": current_margin,
    }


# ── T2: combined stats across all assigned stations ─────────────────────────

@router.get("/me/stats/summary")
def combined_stats(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Loop over the user's assigned stations, loop over each station's active
    tanks, reuse the same per-tank stats function, combine — same pattern the
    local /api/stats/summary already uses one level down (tanks within a
    station), just one level up (stations within an account)."""
    ids = assigned_station_ids(db, user)
    stations = db.query(Station).filter(Station.id.in_(ids)).order_by(Station.name).all() if ids else []

    per_station = []
    for s in stations:
        tanks = (
            db.query(CloudTank)
            .filter(CloudTank.station_id == s.id, CloudTank.active == True)  # noqa: E712
            .order_by(func.coalesce(CloudTank.display_order_override, CloudTank.display_order).asc().nullslast(), CloudTank.local_id)
            .all()
        )
        tank_stats = [_compute_tank_stats(db, s, t) for t in tanks]
        per_station.append((s, tank_stats))

    def _sum_across(tss_list: list[dict], key: str) -> Optional[float]:
        vals = [ts[key] for ts in tss_list if ts[key] is not None]
        return round(sum(vals), 2) if vals else None

    def _sum(key: str) -> Optional[float]:
        vals = [ts[key] for _, tss in per_station for ts in tss if ts[key] is not None]
        return round(sum(vals), 2) if vals else None

    return {
        "today_consumed_gallons": _sum("today_consumed_gallons"),
        "today_profit_dollars": _sum("today_profit_dollars"),
        "week_consumed_gallons": _sum("week_consumed_gallons"),
        "total_margin_7d": _sum("total_margin_7d"),
        "avg_daily_gallons_30d": _sum("avg_daily_gallons_30d"),
        "stations": [
            {
                "station_id": s.id,
                "station_name": s.name,
                "last_sync_at": s.last_sync_at,
                "today_consumed_gallons": _sum_across(tss, "today_consumed_gallons"),
                "today_profit_dollars": _sum_across(tss, "today_profit_dollars"),
                "week_consumed_gallons": _sum_across(tss, "week_consumed_gallons"),
                "total_margin_7d": _sum_across(tss, "total_margin_7d"),
                "avg_daily_gallons_30d": _sum_across(tss, "avg_daily_gallons_30d"),
                "tank_count": len(tss),
                "water_alert": any(t["water_alert"] for t in tss),
                "days_since_last_delivery": (
                    min((t["days_since_last_delivery"] for t in tss if t["days_since_last_delivery"] is not None), default=None)
                ),
                "tanks": tss,
            }
            for s, tss in per_station
        ],
    }


# ── Weather (T1 full panel, T2 condensed) ────────────────────────────────────
#
# Best-effort only — a station without a zip_code, or an upstream hiccup,
# just means the weather panel/chip is omitted; never blocks the dashboard
# or the ingest/sync pipeline. See weather.py for the upstreams + caching.

@router.get("/stations/{station_id}/weather")
def station_weather(station_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    station = require_station_access(station_id, db, user)
    if not station.zip_code:
        return {"configured": False}
    w = get_station_weather(station.zip_code)
    if w is None:
        return {"configured": True, "available": False}
    return {"configured": True, "available": True, **w}


@router.get("/me/weather-summary")
def weather_summary(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Condensed per-station weather for the T2 hub — current conditions plus
    the top recommendation (if any), not the full multi-day forecast. Reuses
    weather.py's cache, so this stays fast after each station's first hit."""
    ids = assigned_station_ids(db, user)
    stations = db.query(Station).filter(Station.id.in_(ids)).all() if ids else []
    out = {}
    for s in stations:
        if not s.zip_code:
            continue
        w = get_station_weather(s.zip_code)
        if not w:
            continue
        out[s.id] = {
            "location": w["location"],
            "current": w["current"],
            "recommendation_count": len(w["recommendations"]),
            "top_recommendation": w["recommendations"][0]["message"] if w["recommendations"] else None,
        }
    return out


# ── T1: single-station dashboard, served from the cloud mirror ──────────────

@router.get("/stations/{station_id}/dashboard", response_model=StationDashboardOut)
def station_dashboard(station_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    station = require_station_access(station_id, db, user)

    tanks = (
        db.query(CloudTank)
        .filter(CloudTank.station_id == station_id, CloudTank.active == True)  # noqa: E712
        .order_by(func.coalesce(CloudTank.display_order_override, CloudTank.display_order).asc().nullslast(), CloudTank.local_id)
        .all()
    )

    tank_outs: list[TankOut] = []
    predictions: list[PredictionOut] = []

    for tank in tanks:
        latest = _latest_reading(db, station_id, tank.local_id)
        tank_outs.append(TankOut(
            local_id=tank.local_id, name=tank.name, product=tank.product,
            capacity_gallons=tank.capacity_gallons, reorder_threshold_gallons=tank.reorder_threshold_gallons,
            active=tank.active,
            display_order=tank.display_order,
            name_override=tank.name_override,
            product_override=tank.product_override,
            display_order_override=tank.display_order_override,
            override_note=tank.override_note,
            latest_reading=ReadingOut.model_validate(latest, from_attributes=True) if latest else None,
        ))

        current_volume = latest.volume_gallons if latest and latest.volume_gallons else 0.0
        rate = _consumption_rate_gal_per_hour(db, station_id, tank.local_id, 168)

        age_row = db.execute(
            text(
                "SELECT EXTRACT(EPOCH FROM (MAX(polled_at) - MIN(polled_at))) / 3600.0 "
                "FROM cloud_readings WHERE station_id = :sid AND tank_local_id = :tlid"
            ),
            {"sid": station_id, "tlid": tank.local_id},
        ).scalar()
        data_hours = float(age_row) if age_row else 0.0
        confidence = "low" if data_hours < 48 else ("medium" if data_hours < 168 else "high")

        if rate and rate > 0:
            rate_per_day = rate * 24.0
            reorder_threshold = tank.reorder_threshold_gallons or 0.0
            now = datetime.now(tz=timezone.utc)
            days_until_reorder = None
            projected_reorder_date = None
            if current_volume > reorder_threshold:
                days_until_reorder = (current_volume - reorder_threshold) / rate_per_day
                projected_reorder_date = (now + timedelta(days=days_until_reorder)).isoformat()
            days_until_empty = current_volume / rate_per_day if rate_per_day > 0 else None
            predictions.append(PredictionOut(
                tank_local_id=tank.local_id,
                consumption_rate_gal_per_hour=round(rate, 4),
                consumption_rate_gal_per_day=round(rate_per_day, 2),
                days_until_reorder=round(days_until_reorder, 2) if days_until_reorder is not None else None,
                days_until_empty=round(days_until_empty, 2) if days_until_empty is not None else None,
                projected_reorder_date=projected_reorder_date,
                confidence=confidence,
            ))
        else:
            predictions.append(PredictionOut(
                tank_local_id=tank.local_id,
                consumption_rate_gal_per_hour=None, consumption_rate_gal_per_day=None,
                days_until_reorder=None, days_until_empty=None, projected_reorder_date=None,
                confidence="low", note="Insufficient data",
            ))

    last_poll_row = db.execute(
        text(
            "SELECT polled_at, success, error_message FROM cloud_poll_log "
            "WHERE station_id = :sid ORDER BY polled_at DESC LIMIT 1"
        ),
        {"sid": station_id},
    ).first()
    last_poll_at, last_poll_success, last_poll_error = last_poll_row if last_poll_row else (None, None, None)

    return StationDashboardOut(
        station_id=station.id, station_name=station.name, tanks=tank_outs, predictions=predictions,
        last_poll_at=last_poll_at, last_poll_success=last_poll_success, last_poll_error=last_poll_error,
        last_sync_at=station.last_sync_at,
        brand_preset=station.brand_preset, brand_primary_color=station.brand_primary_color,
        brand_secondary_color=station.brand_secondary_color, brand_accent_color=station.brand_accent_color,
        brand_logo_data_url=station.brand_logo_data_url,
    )


@router.get("/stations/{station_id}/tanks", response_model=list[TankOut])
def station_tanks(station_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_station_access(station_id, db, user)
    tanks = (
        db.query(CloudTank)
        .filter(CloudTank.station_id == station_id, CloudTank.active == True)  # noqa: E712
        .order_by(func.coalesce(CloudTank.display_order_override, CloudTank.display_order).asc().nullslast(), CloudTank.local_id)
        .all()
    )
    out = []
    for tank in tanks:
        latest = _latest_reading(db, station_id, tank.local_id)
        out.append(TankOut(
            local_id=tank.local_id, name=tank.name, product=tank.product,
            capacity_gallons=tank.capacity_gallons, reorder_threshold_gallons=tank.reorder_threshold_gallons,
            active=tank.active,
            display_order=tank.display_order,
            name_override=tank.name_override,
            product_override=tank.product_override,
            display_order_override=tank.display_order_override,
            override_note=tank.override_note,
            latest_reading=ReadingOut.model_validate(latest, from_attributes=True) if latest else None,
        ))
    return out


@router.get("/stations/{station_id}/tanks/{tank_local_id}/readings", response_model=list[ReadingOut])
def station_tank_readings(
    station_id: int, tank_local_id: int, limit: int = 500,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    require_station_access(station_id, db, user)
    rows = (
        db.query(CloudReading)
        .filter(CloudReading.station_id == station_id, CloudReading.tank_local_id == tank_local_id)
        .order_by(CloudReading.polled_at.desc())
        .limit(min(limit, 2000))
        .all()
    )
    return [ReadingOut.model_validate(r, from_attributes=True) for r in rows]


@router.get("/stations/{station_id}/tanks/{tank_local_id}/deliveries")
def station_tank_deliveries(
    station_id: int, tank_local_id: int,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    require_station_access(station_id, db, user)
    rows = (
        db.query(CloudDeliveryEvent)
        .filter(CloudDeliveryEvent.station_id == station_id, CloudDeliveryEvent.tank_local_id == tank_local_id)
        .order_by(CloudDeliveryEvent.detected_at.desc())
        .limit(200)
        .all()
    )
    return [
        {
            "local_id": r.local_id, "tank_local_id": r.tank_local_id, "detected_at": r.detected_at,
            "start_volume_gallons": r.start_volume_gallons, "end_volume_gallons": r.end_volume_gallons,
            "gallons_received": r.gallons_received, "adjusted_gallons_received": r.adjusted_gallons_received,
            "confirmed": r.confirmed, "manual_gallons_received": r.manual_gallons_received,
            "note": r.note,
            "effective_gallons_received": (
                r.manual_gallons_received if r.manual_gallons_received is not None
                else (r.adjusted_gallons_received if r.adjusted_gallons_received is not None else r.gallons_received)
            ),
        }
        for r in rows
    ]


@router.get("/stations/{station_id}/tanks/{tank_local_id}/prices")
def station_tank_prices(
    station_id: int, tank_local_id: int, limit: int = 10,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    if user.role == "supplier":
        raise HTTPException(status_code=403, detail="Suppliers do not have access to pricing data")
    require_station_access(station_id, db, user)
    rows = (
        db.query(CloudFuelPrice)
        .filter(CloudFuelPrice.station_id == station_id, CloudFuelPrice.tank_local_id == tank_local_id)
        .order_by(CloudFuelPrice.effective_at.desc())
        .limit(limit)
        .all()
    )
    out = []
    for r in rows:
        cost = float(r.cost_per_gallon or 0)
        tax = float(r.tax_fees_per_gallon or 0)
        sale = float(r.sale_price_per_gallon or 0)
        out.append({
            "local_id": r.local_id, "tank_local_id": r.tank_local_id, "effective_at": r.effective_at,
            "cost_per_gallon": cost, "tax_fees_per_gallon": tax, "sale_price_per_gallon": sale,
            "breakeven_per_gallon": round(cost + tax, 6), "margin_per_gallon": round(sale - cost - tax, 6),
            "source": r.source, "note": r.note,
        })
    return out


@router.get("/stations/{station_id}/tanks/{tank_local_id}/stats")
def station_tank_stats(
    station_id: int, tank_local_id: int,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    station = require_station_access(station_id, db, user)
    tank = db.query(CloudTank).filter(CloudTank.station_id == station_id, CloudTank.local_id == tank_local_id).first()
    if not tank:
        raise HTTPException(status_code=404, detail="Tank not found")
    stats = _compute_tank_stats(db, station, tank)
    # Suppliers see operational data (gallons, water, deliveries) but not
    # financial data (profit, margin).  Strip those fields before returning.
    if user.role == "supplier":
        for key in ("today_profit_dollars", "total_margin_7d", "current_margin_per_gallon"):
            stats.pop(key, None)
    return stats


# ── Price updates from the cloud side (T1) ───────────────────────────────────
#
# v1 sync is one-way (station -> cloud), so a price change entered here can't
# write straight to the station's DB. Instead it's queued as a
# PendingPriceUpdate; the station's own `sync` container polls for pending
# rows (see routers/ingest.py's device-credential endpoints + sync/main.py)
# and applies them locally, same as an operator typing it in at the station.

def _price_update_out(p: PendingPriceUpdate) -> dict:
    return {
        "id": p.id, "station_id": p.station_id, "tank_local_id": p.tank_local_id,
        "cost_per_gallon": float(p.cost_per_gallon) if p.cost_per_gallon is not None else None,
        "tax_rate_percent": float(p.tax_rate_percent) if p.tax_rate_percent is not None else None,
        "tax_fees_per_gallon": float(p.tax_fees_per_gallon) if p.tax_fees_per_gallon is not None else None,
        "sale_price_per_gallon": float(p.sale_price_per_gallon) if p.sale_price_per_gallon is not None else None,
        "effective_at": p.effective_at, "note": p.note, "created_at": p.created_at, "applied_at": p.applied_at,
    }


@router.post("/stations/{station_id}/tanks/{tank_local_id}/price-updates")
def submit_price_update(
    station_id: int, tank_local_id: int, body: PriceUpdateRequest,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    if user.role == "supplier":
        raise HTTPException(status_code=403, detail="Suppliers do not have access to pricing data")
    require_station_access(station_id, db, user)
    if not db.query(CloudTank).filter(CloudTank.station_id == station_id, CloudTank.local_id == tank_local_id).first():
        raise HTTPException(status_code=404, detail="Tank not found")
    if body.cost_per_gallon < 0 or body.sale_price_per_gallon < 0:
        raise HTTPException(status_code=400, detail="Prices must be >= 0")

    tax_fees = body.tax_fees_per_gallon
    if body.tax_rate_percent is not None:
        tax_fees = round(body.cost_per_gallon * body.tax_rate_percent / 100, 6)

    row = PendingPriceUpdate(
        station_id=station_id, tank_local_id=tank_local_id,
        cost_per_gallon=body.cost_per_gallon, tax_rate_percent=body.tax_rate_percent,
        tax_fees_per_gallon=tax_fees, sale_price_per_gallon=body.sale_price_per_gallon,
        effective_at=body.effective_at or datetime.now(tz=timezone.utc),
        note=body.note, created_by_user_id=user.id, created_at=datetime.now(tz=timezone.utc),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _price_update_out(row)


@router.get("/stations/{station_id}/price-updates")
def list_price_updates(
    station_id: int, limit: int = 20,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    """Recent price-update requests for this station (pending and applied),
    so the UI can show 'submitted, waiting for the station to pick it up'
    vs. 'applied at {time}' — the station polls on its own sync interval, so
    this isn't instant, same honesty-about-latency as the staleness badges."""
    if user.role == "supplier":
        raise HTTPException(status_code=403, detail="Suppliers do not have access to pricing data")
    require_station_access(station_id, db, user)
    rows = (
        db.query(PendingPriceUpdate)
        .filter(PendingPriceUpdate.station_id == station_id)
        .order_by(PendingPriceUpdate.created_at.desc())
        .limit(min(limit, 100))
        .all()
    )
    return [_price_update_out(r) for r in rows]


# ── Cloud-ONLY temporary label override (does NOT touch the station) ────────
#
# Separate from the drive-to-station queue above: when a grade is mislabeled
# on the station and there's no way to push the correction down yet, an admin
# can override how the tank is LABELED in the cloud only, so the supplier (and
# everyone on T1/T2) sees the right grade immediately. It writes to cloud_tanks
# columns the Ingest API never touches, so the next station push can't wipe it,
# and it never reaches the station. The UI renders an overridden label in red
# with an asterisk + note until the real station name catches up, at which
# point an admin clears the override.

@router.put("/stations/{station_id}/tanks/{tank_local_id}/cloud-label", response_model=TankOut)
def set_cloud_label(
    station_id: int, tank_local_id: int, body: CloudLabelRequest,
    user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    require_station_access(station_id, db, user)
    tank = db.query(CloudTank).filter(
        CloudTank.station_id == station_id, CloudTank.local_id == tank_local_id,
    ).first()
    if not tank:
        raise HTTPException(status_code=404, detail="Tank not found")

    fields_set = body.model_fields_set
    # Empty string clears; a real value sets. Omitted key leaves it alone.
    if "name_override" in fields_set:
        tank.name_override = (body.name_override or None) and body.name_override.strip() or None
    if "product_override" in fields_set:
        tank.product_override = (body.product_override or None) and body.product_override.strip() or None
    if "note" in fields_set:
        tank.override_note = (body.note or None) and body.note.strip() or None

    tank.override_set_at = (
        datetime.now(tz=timezone.utc)
        if (tank.name_override or tank.product_override) else None
    )
    db.commit()
    db.refresh(tank)
    latest = _latest_reading(db, station_id, tank.local_id)
    return TankOut(
        local_id=tank.local_id, name=tank.name, product=tank.product,
        capacity_gallons=tank.capacity_gallons, reorder_threshold_gallons=tank.reorder_threshold_gallons,
        active=tank.active, display_order=tank.display_order,
        name_override=tank.name_override, product_override=tank.product_override,
        display_order_override=tank.display_order_override,
        override_note=tank.override_note,
        latest_reading=ReadingOut.model_validate(latest, from_attributes=True) if latest else None,
    )


@router.delete("/stations/{station_id}/tanks/{tank_local_id}/cloud-label")
def clear_cloud_label(
    station_id: int, tank_local_id: int,
    user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    require_station_access(station_id, db, user)
    tank = db.query(CloudTank).filter(
        CloudTank.station_id == station_id, CloudTank.local_id == tank_local_id,
    ).first()
    if not tank:
        raise HTTPException(status_code=404, detail="Tank not found")
    tank.name_override = None
    tank.product_override = None
    tank.override_note = None
    tank.override_set_at = None
    db.commit()
    return {"ok": True}


@router.post("/stations/{station_id}/tanks/cloud-reorder")
def cloud_reorder_tanks(
    station_id: int, body: TankReorderRequest,
    user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    """Cloud-ONLY reorder: set each listed tank's display_order_override to its
    position. Wins over the mirrored display_order for sorting in the cloud
    view (and the supplier's list) without touching the station. Clear it with
    DELETE .../tanks/cloud-order once the station's own order is corrected."""
    require_station_access(station_id, db, user)
    tanks = db.query(CloudTank).filter(CloudTank.station_id == station_id).all()
    known = {t.local_id: t for t in tanks}
    ids = body.ordered_tank_local_ids
    if not ids:
        raise HTTPException(status_code=400, detail="ordered_tank_local_ids is empty")
    if len(set(ids)) != len(ids):
        raise HTTPException(status_code=400, detail="Duplicate tank ids in order")
    unknown = [i for i in ids if i not in known]
    if unknown:
        raise HTTPException(status_code=404, detail=f"Unknown tank ids: {unknown}")
    for position, tlid in enumerate(ids):
        known[tlid].display_order_override = position
    db.commit()
    return {"ok": True, "ordered": ids}


@router.delete("/stations/{station_id}/tanks/cloud-order")
def clear_cloud_order(
    station_id: int,
    user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    require_station_access(station_id, db, user)
    db.query(CloudTank).filter(CloudTank.station_id == station_id).update(
        {CloudTank.display_order_override: None}, synchronize_session=False
    )
    db.commit()
    return {"ok": True}


# ── Tank config / grade correction from the cloud side (T1 Grades panel) ────
#
# Admin-only (grade/order corrections touch how every number on the station
# is labeled, so this is a tighter gate than pricing, which any assigned
# non-supplier can submit). v1 sync is one-way, so like pricing this queues a
# PendingTankUpdate rather than writing to the station; the station's sync
# container applies it locally and it mirrors back up. See routers/ingest.py.

def _tank_update_out(r: PendingTankUpdate) -> dict:
    return {
        "id": r.id, "station_id": r.station_id, "tank_local_id": r.tank_local_id,
        "set_name": r.set_name, "name": r.name,
        "set_product": r.set_product, "product": r.product,
        "set_active": r.set_active, "active": r.active,
        "set_display_order": r.set_display_order, "display_order": r.display_order,
        "note": r.note, "created_at": r.created_at, "applied_at": r.applied_at,
    }


@router.post("/stations/{station_id}/tanks/{tank_local_id}/config-updates", response_model=TankConfigUpdateOut)
def submit_tank_config_update(
    station_id: int, tank_local_id: int, body: TankConfigUpdateRequest,
    user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    require_station_access(station_id, db, user)
    if not db.query(CloudTank).filter(CloudTank.station_id == station_id, CloudTank.local_id == tank_local_id).first():
        raise HTTPException(status_code=404, detail="Tank not found")

    fields_set = body.model_fields_set
    set_name = "name" in fields_set
    set_product = "product" in fields_set
    set_active = "active" in fields_set
    set_display_order = "display_order" in fields_set
    if not (set_name or set_product or set_active or set_display_order):
        raise HTTPException(status_code=400, detail="No fields to update")
    if set_name and (body.name is None or not body.name.strip()):
        raise HTTPException(status_code=400, detail="name cannot be blank")
    if set_display_order and body.display_order is not None and body.display_order < 0:
        raise HTTPException(status_code=400, detail="display_order must be >= 0")

    row = PendingTankUpdate(
        station_id=station_id, tank_local_id=tank_local_id,
        set_name=set_name, name=body.name if set_name else None,
        set_product=set_product, product=body.product if set_product else None,
        set_active=set_active, active=body.active if set_active else None,
        set_display_order=set_display_order, display_order=body.display_order if set_display_order else None,
        note=body.note, created_by_user_id=user.id, created_at=datetime.now(tz=timezone.utc),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _tank_update_out(row)


@router.post("/stations/{station_id}/tanks/reorder")
def reorder_tanks(
    station_id: int, body: TankReorderRequest,
    user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    require_station_access(station_id, db, user)
    known = {
        t.local_id for t in
        db.query(CloudTank).filter(CloudTank.station_id == station_id).all()
    }
    ids = body.ordered_tank_local_ids
    if not ids:
        raise HTTPException(status_code=400, detail="ordered_tank_local_ids is empty")
    if len(set(ids)) != len(ids):
        raise HTTPException(status_code=400, detail="Duplicate tank ids in order")
    unknown = [i for i in ids if i not in known]
    if unknown:
        raise HTTPException(status_code=404, detail=f"Unknown tank ids: {unknown}")

    now = datetime.now(tz=timezone.utc)
    queued = []
    for position, tlid in enumerate(ids):
        row = PendingTankUpdate(
            station_id=station_id, tank_local_id=tlid,
            set_display_order=True, display_order=position,
            note=body.note, created_by_user_id=user.id, created_at=now,
        )
        db.add(row)
        queued.append(row)
    db.commit()
    for r in queued:
        db.refresh(r)
    return {"queued": [_tank_update_out(r) for r in queued]}


@router.get("/stations/{station_id}/tank-updates")
def list_tank_updates(
    station_id: int, limit: int = 30,
    user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    """Recent tank-config update requests (pending + applied), so the Grades
    panel can show 'queued, waiting for the station to apply' vs 'applied at
    {time}', same latency honesty as the price-update list."""
    require_station_access(station_id, db, user)
    rows = (
        db.query(PendingTankUpdate)
        .filter(PendingTankUpdate.station_id == station_id)
        .order_by(PendingTankUpdate.created_at.desc())
        .limit(min(limit, 200))
        .all()
    )
    return [_tank_update_out(r) for r in rows]


# ── Fuel depletion forecast graph (cloud T1 only) ───────────────────────────
#
# Every active tank on one shared time grid: actual gallons up to each tank's
# latest synced reading, then a predicted line built from that tank's own
# hour-of-day selling pattern (last 28 days, station-local time). See
# forecast.py for the math. Operational data only (gallons, no money), so
# suppliers, station owners and admins all get the same response.

@router.get("/stations/{station_id}/forecast")
def station_forecast(
    station_id: int,
    range_key: str = Query("24h", alias="range", pattern="^(" + "|".join(FORECAST_RANGES) + ")$"),
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    station = require_station_access(station_id, db, user)
    tz = station_tz(station)
    now = datetime.now(tz=timezone.utc)
    past_h, future_h, step_h = FORECAST_RANGES[range_key]
    anchor, grid = window_grid(now, range_key, tz)
    since = min(grid[0], now - timedelta(days=PROFILE_DAYS)) - timedelta(hours=3)

    # Holiday tagging (see holidays.py / forecast.py's module docstring).
    # Station-level, not per-tank — which calendar dates are holidays
    # doesn't depend on the tank. Cheap no-op on the (usual) grid that
    # doesn't cross one.
    future_dates = {t.astimezone(tz).date() for t in grid if t > now}
    holiday_tags = (
        {d: n for d, n in holidays_in_range(min(future_dates), max(future_dates)).items() if d in future_dates}
        if future_dates else {}
    )

    tanks = (
        db.query(CloudTank)
        .filter(CloudTank.station_id == station_id, CloudTank.active == True)  # noqa: E712
        .order_by(func.coalesce(CloudTank.display_order_override, CloudTank.display_order).asc().nullslast(), CloudTank.local_id)
        .all()
    )

    tank_outs = []
    for tank in tanks:
        rows = [
            (r[0] if r[0].tzinfo else r[0].replace(tzinfo=timezone.utc), float(r[1])) for r in db.execute(
                text(
                    "SELECT polled_at, volume_gallons FROM cloud_readings "
                    "WHERE station_id = :sid AND tank_local_id = :tlid "
                    "AND polled_at >= :since AND volume_gallons IS NOT NULL "
                    "ORDER BY polled_at ASC"
                ),
                {"sid": station_id, "tlid": tank.local_id, "since": since},
            ).fetchall()
        ]
        profile = build_hourly_profile(rows, tz)

        # Only hits the DB again when this request's window actually crosses
        # a holiday (rare) — and only once per distinct holiday name, not per
        # grid point. See holidays.py / forecast.py's module docstring for
        # why this looks for the station's OWN history instead of applying a
        # generic guess.
        holiday_rates: dict = {}
        for name in set(holiday_tags.values()):
            candidates = past_occurrences(name, before=now.astimezone(tz).date())
            if not candidates:
                continue
            placeholders = ", ".join(f":d{i}" for i in range(len(candidates)))
            hist = db.execute(
                text(
                    f"SELECT polled_at, volume_gallons FROM cloud_readings "
                    f"WHERE station_id = :sid AND tank_local_id = :tlid "
                    f"AND volume_gallons IS NOT NULL "
                    f"AND (polled_at AT TIME ZONE :tz)::date IN ({placeholders}) "
                    f"ORDER BY polled_at ASC"
                ),
                {"sid": station_id, "tlid": tank.local_id, "tz": str(tz),
                 **{f"d{i}": d for i, d in enumerate(candidates)}},
            ).fetchall()
            hist_rows = [(r[0] if r[0].tzinfo else r[0].replace(tzinfo=timezone.utc), float(r[1])) for r in hist]
            holiday_profile = holiday_profile_for_dates(hist_rows, tz, set(candidates))
            if holiday_profile:
                for d, n in holiday_tags.items():
                    if n == name:
                        holiday_rates[d] = holiday_profile["rates"]

        series = tank_series(rows, grid, profile, tz, step_h, tank.reorder_threshold_gallons,
                              holiday_tags=holiday_tags, holiday_rates=holiday_rates)
        tank_outs.append({
            "tank_local_id": tank.local_id,
            "name": tank.name_override or tank.name,
            "product": tank.product_override or tank.product,
            "name_overridden": tank.name_override is not None,
            "capacity_gallons": tank.capacity_gallons,
            "reorder_threshold_gallons": tank.reorder_threshold_gallons,
            "profile_source": profile["source"] if profile else None,
            "profile_observed_hours": profile["observed_hours"] if profile else None,
            "avg_rate_gal_per_hour": round(profile["avg_rate"], 2) if profile else None,
            "note": None if profile else "Not enough recent data to predict",
            **series,
        })

    return {
        "station_id": station.id,
        "range": range_key,
        "past_hours": past_h,
        "future_hours": future_h,
        "step_hours": step_h,
        "timezone": str(tz),
        "now": now.isoformat(),
        "anchor": anchor.isoformat(),
        "last_sync_at": station.last_sync_at,
        "times": [t.isoformat() for t in grid],
        "ranges": list(FORECAST_RANGES),
        "tanks": tank_outs,
    }


@router.get("/stations/{station_id}/stats/summary")
def station_stats_summary(station_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    station = require_station_access(station_id, db, user)
    tanks = (
        db.query(CloudTank)
        .filter(CloudTank.station_id == station_id, CloudTank.active == True)  # noqa: E712
        .order_by(func.coalesce(CloudTank.display_order_override, CloudTank.display_order).asc().nullslast(), CloudTank.local_id)
        .all()
    )
    tank_stats = [_compute_tank_stats(db, station, t) for t in tanks]

    # Strip financial fields for supplier role before building the summary.
    is_supplier = user.role == "supplier"
    if is_supplier:
        financial_keys = ("today_profit_dollars", "total_margin_7d", "current_margin_per_gallon")
        for ts in tank_stats:
            for k in financial_keys:
                ts.pop(k, None)

    def _sum(key: str) -> Optional[float]:
        vals = [t[key] for t in tank_stats if t.get(key) is not None]
        return round(sum(vals), 2) if vals else None

    out: dict = {
        "today_consumed_gallons": _sum("today_consumed_gallons"),
        "week_consumed_gallons": _sum("week_consumed_gallons"),
        "avg_daily_gallons_30d": _sum("avg_daily_gallons_30d"),
        "tanks": tank_stats,
    }
    if not is_supplier:
        out["today_profit_dollars"] = _sum("today_profit_dollars")
        out["total_margin_7d"] = _sum("total_margin_7d")
    return out


# ── Delivery report download (station side) ─────────────────────────────────
#
# A station owner gets notified when a delivery run reaches them (see
# routers/fleet.py's create_run/arrive_stop_core, which fire a Notification
# through the same _station_recipients/_fire_push helpers supplier.py's
# fuel-ordered flow uses) and once that stop is delivered, the notification
# links here so they can pull a CSV confirming what actually arrived.
# Station-scoped the same way every other station endpoint is
# (require_station_access) — no fleet-management access implied.

@router.get("/stations/{station_id}/deliveries/{run_id}/report")
def download_delivery_report(
    station_id: int, run_id: int,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    require_station_access(station_id, db, user)

    stop = (
        db.query(DeliveryStop)
        .filter(DeliveryStop.delivery_run_id == run_id, DeliveryStop.station_id == station_id)
        .first()
    )
    if not stop:
        raise HTTPException(status_code=404, detail="No delivery for this station on that run")
    if stop.status != "delivered":
        raise HTTPException(status_code=400, detail="This delivery hasn't been confirmed as delivered yet")

    run = db.query(DeliveryRun).filter(DeliveryRun.id == run_id).first()
    load = db.query(TankerLoad).filter(TankerLoad.id == run.tanker_load_id).first() if run else None
    tanker = db.query(Tanker).filter(Tanker.id == load.tanker_id).first() if load else None
    station = db.query(Station).filter(Station.id == station_id).first()
    items = db.query(DeliveryStopItem).filter(DeliveryStopItem.delivery_stop_id == stop.id).all()

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Station", "Delivery Run", "Tanker", "Arrived At", "Product", "Gallons Planned", "Gallons Delivered", "Variance"])
    for it in items:
        delivered = it.gallons_delivered if it.gallons_delivered is not None else it.gallons_planned
        w.writerow([
            station.name if station else "?",
            run_id,
            tanker.label if tanker else "?",
            stop.arrived_at.isoformat() if stop.arrived_at else "",
            it.product,
            f"{it.gallons_planned:.1f}",
            f"{delivered:.1f}",
            f"{delivered - it.gallons_planned:.1f}",
        ])

    filename = f"delivery-report-run{run_id}-station{station_id}.csv"
    return Response(
        content=buf.getvalue(), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
