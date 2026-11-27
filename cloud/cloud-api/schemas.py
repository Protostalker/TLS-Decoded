"""Pydantic schemas for the cloud API (Ingest + T1/T2/T3 app API)."""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, EmailStr


# ── Ingest (station -> cloud) ────────────────────────────────────────────────

class IngestTank(BaseModel):
    local_id: int
    name: str
    product: Optional[str] = None
    capacity_gallons: Optional[float] = None
    reorder_threshold_gallons: Optional[float] = None
    active: bool = True
    display_order: Optional[int] = None
    updated_at: Optional[datetime] = None


class IngestReading(BaseModel):
    local_id: int
    tank_local_id: int
    polled_at: datetime
    volume_gallons: Optional[float] = None
    ullage_gallons: Optional[float] = None
    height_inches: Optional[float] = None
    water_inches: Optional[float] = None
    temperature_f: Optional[float] = None


class IngestDeliveryEvent(BaseModel):
    local_id: int
    tank_local_id: int
    detected_at: datetime
    start_volume_gallons: Optional[float] = None
    end_volume_gallons: Optional[float] = None
    gallons_received: Optional[float] = None
    adjusted_gallons_received: Optional[float] = None
    confirmed: Optional[bool] = None
    manual_gallons_received: Optional[float] = None
    manually_confirmed_at: Optional[datetime] = None
    merged_poll_count: Optional[int] = None
    session_started_at: Optional[datetime] = None
    note: Optional[str] = None
    updated_at: Optional[datetime] = None


class IngestFuelPrice(BaseModel):
    local_id: int
    tank_local_id: int
    effective_at: datetime
    cost_per_gallon: Optional[float] = None
    tax_fees_per_gallon: Optional[float] = None
    tax_rate_percent: Optional[float] = None
    sale_price_per_gallon: Optional[float] = None
    source: Optional[str] = "manual"
    note: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class IngestPollLog(BaseModel):
    local_id: int
    polled_at: datetime
    success: Optional[bool] = None
    error_message: Optional[str] = None
    duration_ms: Optional[int] = None


class IngestStationInfo(BaseModel):
    """Mirrored FROM the station, not editable from the cloud side — see
    cloud/README.md's Branding section. All optional; sync only sends what
    it has.

    detected_station_name/detected_station_address come from the Veeder-Root
    gauge's own response text (see poller/network_driver.py's
    _parse_station_header) — NOT every station's console has an address
    configured into it, so these are frequently both None. Unlike branding,
    these never overwrite anything an admin has already set on the Station
    row (manually or from an earlier detection) — see routers/ingest.py."""
    brand_preset: Optional[str] = None
    brand_primary_color: Optional[str] = None
    brand_secondary_color: Optional[str] = None
    brand_accent_color: Optional[str] = None
    brand_logo_data_url: Optional[str] = None
    detected_station_name: Optional[str] = None
    detected_station_address: Optional[str] = None


class IngestBatch(BaseModel):
    tanks: list[IngestTank] = []
    readings: list[IngestReading] = []
    delivery_events: list[IngestDeliveryEvent] = []
    fuel_prices: list[IngestFuelPrice] = []
    poll_log: list[IngestPollLog] = []
    station_info: Optional[IngestStationInfo] = None


class IngestResult(BaseModel):
    received: dict[str, int]
    synced_at: datetime


# ── Auth (T2) ─────────────────────────────────────────────────────────────────

class LoginRequest(BaseModel):
    email: EmailStr
    password: str
    duration: str = "short"  # "short" | "90d" | "never"


class LoginResponse(BaseModel):
    token: str
    user: "MeOut"


class MagicLoginRequest(BaseModel):
    token: str


class MagicLinkOut(BaseModel):
    """The raw token + a ready-to-share path. No SMTP yet — an admin copies
    this and sends it however they like (text, email, carrier pigeon)."""
    token: str
    path: str
    expires_at: datetime


class MeOut(BaseModel):
    id: int
    email: str
    role: str
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None


class SessionOut(BaseModel):
    id: int
    created_at: datetime
    expires_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    last_used_at: Optional[datetime] = None
    user_agent: Optional[str] = None
    ip_address: Optional[str] = None
    is_current: bool = False


# ── Stations (T2 picker, T3 admin) ───────────────────────────────────────────

class StationOut(BaseModel):
    id: int
    name: str
    customer_id: int
    customer_name: Optional[str] = None
    sync_interval_minutes: int
    last_sync_at: Optional[datetime] = None
    active: bool
    zip_code: Optional[str] = None
    timezone: Optional[str] = None
    address: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    brand_preset: Optional[str] = None
    brand_primary_color: Optional[str] = None
    brand_secondary_color: Optional[str] = None
    brand_accent_color: Optional[str] = None
    brand_logo_data_url: Optional[str] = None
    update_check_requested_at: Optional[datetime] = None
    update_check_acked_at: Optional[datetime] = None
    update_status: Optional[dict] = None
    update_status_at: Optional[datetime] = None


class StationCreate(BaseModel):
    customer_id: int
    name: str
    sync_interval_minutes: int = 30
    zip_code: Optional[str] = None
    timezone: Optional[str] = None
    address: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None


class StationUpdate(BaseModel):
    name: Optional[str] = None
    sync_interval_minutes: Optional[int] = None
    active: Optional[bool] = None
    zip_code: Optional[str] = None
    timezone: Optional[str] = None
    address: Optional[str] = None
    # Explicit nullable-clear semantics: a client must send lat/lng as a
    # number to set the pin, or omit both fields to leave it unchanged.
    # There's no clean way to "clear the pin" distinct from "unchanged" in
    # this simple request shape — dropping a pin always re-geocodes/re-sets
    # both together in practice, so this hasn't needed one yet.
    lat: Optional[float] = None
    lng: Optional[float] = None


class GeocodeRequest(BaseModel):
    address: str


class GeocodeResponse(BaseModel):
    lat: float
    lng: float
    display_name: str


class StationCredentialOut(BaseModel):
    """Only ever returned once — at provisioning or explicit rotation."""
    station_id: int
    device_id: str
    device_secret: str


# ── T3 admin: customers/users/assignments ────────────────────────────────────

class CustomerOut(BaseModel):
    id: int
    name: str
    plan: Optional[str] = None
    created_at: datetime
    station_count: int = 0
    user_count: int = 0


class CustomerCreate(BaseModel):
    name: str
    plan: Optional[str] = None


class UserOut(BaseModel):
    id: int
    email: str
    role: str
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None
    active: bool
    created_at: datetime
    assigned_station_ids: list[int] = []


class UserCreate(BaseModel):
    email: EmailStr
    password: str
    role: str = "user"
    customer_id: Optional[int] = None


class UserUpdate(BaseModel):
    role: Optional[str] = None
    active: Optional[bool] = None
    customer_id: Optional[int] = None
    password: Optional[str] = None


class AssignmentCreate(BaseModel):
    user_id: int
    station_id: int


class SetPasswordRequest(BaseModel):
    """Admin-only — set a user's password without knowing the old one."""
    password: str


#  ── Fleet: loading racks, tankers, daisy-chain delivery runs (Phase 3) ──────

class LoadingRackCreate(BaseModel):
    name: str
    address: str
    lat: Optional[float] = None
    lng: Optional[float] = None


class LoadingRackUpdate(BaseModel):
    name: Optional[str] = None
    address: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    active: Optional[bool] = None


class LoadingRackOut(BaseModel):
    id: int
    name: str
    address: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    active: bool


class TankerCompartmentIn(BaseModel):
    label: str
    capacity_gallons: float


class TankerCompartmentOut(BaseModel):
    id: int
    label: str
    capacity_gallons: float
    display_order: Optional[int] = None


class TankerCreate(BaseModel):
    label: str
    compartments: list[TankerCompartmentIn] = []


class TankerOut(BaseModel):
    id: int
    label: str
    active: bool
    compartments: list[TankerCompartmentOut] = []


class TankerLoadItemIn(BaseModel):
    """
    One product/gallons line for one compartment. The %-split + "max"
    button UI (see cloud-frontend's LoadBuilder) resolves everything down
    to a final gallons number client-side before this ever reaches the
    server — the server's only job is to check each compartment's lines
    sum to (approximately) its capacity, not to re-derive percentages.
    """
    tanker_compartment_id: int
    product: str
    gallons: float


class TankerLoadCreate(BaseModel):
    tanker_id: int
    loading_rack_id: int
    loaded_at: Optional[datetime] = None  # defaults to now
    note: Optional[str] = None
    items: list[TankerLoadItemIn]


class TankerLoadItemOut(BaseModel):
    id: int
    tanker_compartment_id: int
    compartment_label: str
    product: str
    gallons: float
    gallons_remaining: float


class TankerLoadOut(BaseModel):
    id: int
    tanker_id: int
    tanker_label: str
    loading_rack_id: int
    loading_rack_name: str
    loaded_at: datetime
    note: Optional[str] = None
    items: list[TankerLoadItemOut] = []


class DeliveryStopItemIn(BaseModel):
    tanker_load_item_id: int
    gallons: float


class DeliveryStopIn(BaseModel):
    station_id: int
    items: list[DeliveryStopItemIn]


class DeliveryRunCreate(BaseModel):
    tanker_load_id: int
    stops: list[DeliveryStopIn]
    driver_user_id: Optional[int] = None


class DeliveryStopItemOut(BaseModel):
    id: int
    product: str
    gallons_planned: float
    gallons_delivered: Optional[float] = None


class DeliveryStopOut(BaseModel):
    id: int
    station_id: int
    station_name: str
    stop_order: int
    status: str
    started_at: Optional[datetime] = None
    eta_minutes: Optional[float] = None
    distance_km: Optional[float] = None
    arrived_at: Optional[datetime] = None
    items: list[DeliveryStopItemOut] = []
    # Elapsed-vs-estimate progress for THIS leg, same shape delivery.py
    # produces for the simpler single-stop FuelOrder timer — None until the
    # leg has actually started (started_at set).
    delivery: Optional[dict] = None


class DeliveryRunOut(BaseModel):
    id: int
    tanker_load_id: int
    status: str
    created_at: datetime
    dispatched_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    driver_user_id: Optional[int] = None
    driver_email: Optional[str] = None
    stops: list[DeliveryStopOut] = []


class ArriveStopItemOverride(BaseModel):
    delivery_stop_item_id: int
    gallons_delivered: float


class ArriveStopRequest(BaseModel):
    """Mark a stop delivered. Omitting items/overrides just records the
    planned gallons as delivered for every item at this stop — the common
    case where the drop went exactly as planned."""
    items: list[ArriveStopItemOverride] = []


class FuelOrderRequest(BaseModel):
    """
    Supplier marks fuel as ordered for a station; ETA note is free-text,
    optional, unchanged from before. origin_address is new and also
    optional — when given, the cloud geocodes it and estimates a driving
    distance/duration to the station (free OSM/OSRM stack, best-effort),
    which is what powers the non-GPS delivery timer on the map and supplier
    dashboard. Leaving it blank behaves exactly like before: no timer, just
    the free-text ETA note.
    """
    eta_note: Optional[str] = None
    origin_address: Optional[str] = None


class PushSubscribeRequest(BaseModel):
    """Serialised browser PushSubscription JSON, posted after the user grants permission."""
    subscription_json: str


# ── T1 (station-scoped, mirrors local api/schemas.py) ────────────────────────

class ReadingOut(BaseModel):
    tank_local_id: int
    polled_at: datetime
    volume_gallons: Optional[float]
    ullage_gallons: Optional[float]
    height_inches: Optional[float]
    water_inches: Optional[float]
    temperature_f: Optional[float]


class TankOut(BaseModel):
    local_id: int
    name: str
    product: Optional[str]
    capacity_gallons: Optional[float]
    reorder_threshold_gallons: Optional[float]
    active: bool
    display_order: Optional[int] = None
    # Cloud-only temporary label override (mislabeled grade, corrected in
    # the cloud view before the station itself is fixed). name/product
    # above stay the raw mirrored values; these carry the override so the
    # UI can render it in red with an asterisk + note.
    name_override: Optional[str] = None
    product_override: Optional[str] = None
    display_order_override: Optional[int] = None
    override_note: Optional[str] = None
    latest_reading: Optional[ReadingOut] = None


class PredictionOut(BaseModel):
    tank_local_id: int
    consumption_rate_gal_per_hour: Optional[float]
    consumption_rate_gal_per_day: Optional[float]
    days_until_reorder: Optional[float]
    days_until_empty: Optional[float]
    projected_reorder_date: Optional[str]
    confidence: str
    note: Optional[str] = None


class PriceUpdateRequest(BaseModel):
    cost_per_gallon: float
    tax_rate_percent: Optional[float] = None
    tax_fees_per_gallon: Optional[float] = None
    sale_price_per_gallon: float
    effective_at: Optional[datetime] = None
    note: Optional[str] = None


class PriceUpdateOut(BaseModel):
    id: int
    station_id: int
    tank_local_id: int
    cost_per_gallon: Optional[float] = None
    tax_rate_percent: Optional[float] = None
    tax_fees_per_gallon: Optional[float] = None
    sale_price_per_gallon: Optional[float] = None
    effective_at: datetime
    note: Optional[str] = None
    created_at: datetime
    applied_at: Optional[datetime] = None


class TankConfigUpdateRequest(BaseModel):
    """
    A cloud-side correction to one tank's config (grade label / name / active
    / order). Every field is optional AND paired with the ability to clear:
    omit a key to leave it untouched; send product: null explicitly to clear
    the grade label. Mirrors the local TankUpdate semantics, carried over the
    queue via set_* flags on PendingTankUpdate. At least one field must be
    present or there's nothing to queue.
    """
    model_config = ConfigDict(extra="forbid")
    name: Optional[str] = None
    product: Optional[str] = None
    active: Optional[bool] = None
    display_order: Optional[int] = None
    note: Optional[str] = None


class CloudLabelRequest(BaseModel):
    """Set/clear a cloud-ONLY display override for a tank. Does not touch the
    station. Empty string or null clears that field. Omit a key to leave it
    as-is. note is an optional custom reason shown with the asterisk."""
    model_config = ConfigDict(extra="forbid")
    name_override: Optional[str] = None
    product_override: Optional[str] = None
    note: Optional[str] = None


class TankReorderRequest(BaseModel):
    """Reorder a station's tanks in one shot: the full list of tank local_ids
    in the desired display order. Each position becomes that tank's
    display_order (0-based), queued as one PendingTankUpdate per tank."""
    ordered_tank_local_ids: list[int]
    note: Optional[str] = None


class TankConfigUpdateOut(BaseModel):
    id: int
    station_id: int
    tank_local_id: int
    set_name: bool
    name: Optional[str] = None
    set_product: bool
    product: Optional[str] = None
    set_active: bool
    active: Optional[bool] = None
    set_display_order: bool
    display_order: Optional[int] = None
    note: Optional[str] = None
    created_at: datetime
    applied_at: Optional[datetime] = None


class StationDashboardOut(BaseModel):
    station_id: int
    station_name: str
    tanks: list[TankOut]
    predictions: list[PredictionOut]
    last_poll_at: Optional[datetime] = None   # station's own local poll (freshness of the reading itself)
    last_poll_success: Optional[bool] = None
    last_poll_error: Optional[str] = None
    last_sync_at: Optional[datetime] = None   # cloud sync freshness — separate signal, see design doc
    brand_preset: Optional[str] = None
    brand_primary_color: Optional[str] = None
    brand_secondary_color: Optional[str] = None
    brand_accent_color: Optional[str] = None
    brand_logo_data_url: Optional[str] = None
