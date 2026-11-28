"""Runtime settings endpoints — poll interval, clock alignment, manual poll trigger,
device id (for future cloud sync), and remote-sync placeholders.

Settings are stored as key/value rows in the `settings` table so other
processes (poller, and now sync) can read live changes without a restart —
see poller/main.py's scheduling loop, which re-reads these every ~15s, and
sync/main.py's loop, which does the same for cloud_sync_* keys.
"""
import os
import re
import secrets
from datetime import datetime, timezone

import httpx
import yaml
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from database import get_db
from models import Setting
from schemas import CommanderGradeOut, CommanderTestOut, DeviceIdOut, SettingsOut, SettingsUpdate

router = APIRouter()

# Preset choices surfaced in the frontend dropdown; PUT still accepts any
# value between 1 and 1440 minutes for custom intervals.
AVAILABLE_INTERVALS = [5, 10, 15, 20, 30, 60, 120, 180, 240]


def _yaml_defaults() -> dict:
    try:
        cfg_path = os.environ.get("CONFIG_PATH", "/app/config/tls-decoded.yaml")
        with open(cfg_path) as f:
            raw = yaml.safe_load(f)
        polling = raw.get("polling", {})
        remote = raw.get("remote", {})
        return {
            "poll_interval_minutes": str(polling.get("interval_minutes", 60)),
            "poll_aligned": "true",
            "device_id": remote.get("device_id") or secrets.token_hex(16),
            "remote_enabled": "true" if remote.get("enabled") else "false",
            "remote_server_url": remote.get("server_url", "") or "",
            "poll_now_requested_at": "",
        }
    except Exception:
        return {
            "poll_interval_minutes": "60",
            "poll_aligned": "true",
            "device_id": secrets.token_hex(16),
            "remote_enabled": "false",
            "remote_server_url": "",
            "poll_now_requested_at": "",
        }


def _brand_defaults() -> dict:
    """Branding — theme colors + logo for this station's dashboard. Empty
    string logo means 'no custom logo, show the generated monogram badge'.
    Colors default to the app's original blue/indigo so an unbranded
    install looks exactly like it always has."""
    return {
        "brand_preset": "default",
        "brand_primary_color": "#3b82f6",
        "brand_secondary_color": "#6366f1",
        "brand_accent_color": "#3b82f6",
        "brand_logo_data_url": "",
    }


def _cloud_sync_defaults() -> dict:
    """cloud_sync_* keys aren't sourced from tls-decoded.yaml (no schema
    entry there — see sync/config.py's own env-var loader) — they're
    normally seeded by the sync container on its first boot. These are only
    a fallback so /settings never 404s on a fresh DB before sync has run
    (e.g. right after `docker compose up` on a station that hasn't started
    the sync container yet)."""
    return {
        "cloud_sync_enabled": "false",
        "cloud_sync_url": "",
        "cloud_sync_device_id": "",
        "cloud_sync_device_secret": "",
        "cloud_sync_interval_minutes": "30",
        "cloud_sync_last_synced_at": "",
    }


def _commander_defaults() -> dict:
    """Commander price sync — normally seeded by the poller on its first
    boot (poller/main.py's seed_settings(), from the COMMANDER_READER_URL /
    COMMANDER_PRICE_TIER / COMMANDER_PRICE_SYNC_INTERVAL_MINUTES env vars).
    This is only a fallback so /settings never 404s before the poller has
    run — same reasoning as _cloud_sync_defaults() above. A station with no
    Commander (or an operator who won't allow the integration) just leaves
    this disabled/blank forever; nothing else depends on it."""
    return {
        "commander_sync_enabled": "false",
        "commander_reader_url": "",
        "commander_price_tier": "cash",
        "commander_sync_interval_minutes": "60",
        "commander_last_check_at": "",
        "commander_last_connected": "",
        "commander_last_error": "",
        "commander_consecutive_failures": "0",
        "commander_failure_threshold": os.environ.get("COMMANDER_FAILURE_THRESHOLD", "5"),
        "default_tax_rate_percent": os.environ.get("DEFAULT_TAX_RATE_PERCENT", ""),
        # Flat $/gal margin adjustment — same seed-once-then-UI-wins pattern,
        # also normally seeded by the poller (DEFAULT_ADDITIONAL_FEE_PER_GALLON).
        # Positive reduces margin, negative increases it. Blank = no adjustment.
        "default_additional_fee_per_gallon": os.environ.get("DEFAULT_ADDITIONAL_FEE_PER_GALLON", ""),
    }


def _update_check_defaults() -> dict:
    """
    Software update checking — off by default, disclosed (not silently
    enabled) on first run, per the dev handoff doc's "must be opt-in and
    separate from licensing" constraint. Nothing here is sourced from
    tls-decoded.yaml; it's purely a runtime toggle. See updater/README.md
    for what actually reads update_check_enabled/interval — a host-level
    script/service, not a container, so it can run `git pull` +
    `docker compose up -d --build` without the docker-socket-sibling-mount
    headaches of doing that from inside a container.
    """
    return {
        "update_check_enabled": "false",
        "update_check_interval_days": "7",
        "update_last_checked_at": "",
        "update_last_applied_at": "",
        "update_current_ref": "",
        "update_last_result": "",
        "update_check_requested_at": "",
        # "local" (dashboard button) or "cloud" (admin clicked Check for
        # updates in the Cloud Utility). Either one runs a check even when
        # the automatic schedule above is off: the toggle only controls the
        # schedule, an explicit request always goes through.
        "update_check_request_source": "",
        # idle | checking | updating | blocked | rolled_back | failed
        "update_state": "",
        "update_current_version": "",
        "update_available_ref": "",
        # Commit that failed its post-update health check and was rolled
        # back. The scheduled check won't retry it; a manual or cloud request
        # will. Cleared on the next successful update.
        "update_bad_ref": "",
        # Written by the updater agent's heartbeat (every ~30s in daemon
        # mode, once per run in cron mode). This is what tells the operator
        # whether anything is actually listening for update requests.
        "update_agent_last_seen_at": "",
        "update_agent_mode": "",
        "update_agent_version": "",
        "update_agent_host": "",
    }


def _get_all(db: Session) -> dict[str, str]:
    """Read all settings rows, seeding any missing keys with YAML/generated defaults."""
    rows = db.query(Setting).all()
    values = {r.key: (r.value or "") for r in rows}
    defaults = {
        **_yaml_defaults(), **_cloud_sync_defaults(), **_commander_defaults(),
        **_brand_defaults(), **_update_check_defaults(),
    }
    missing = {k: v for k, v in defaults.items() if k not in values}
    if missing:
        for k, v in missing.items():
            db.merge(Setting(key=k, value=v))
        db.commit()
        values.update(missing)
    return values


def _set(db: Session, key: str, value: str) -> None:
    db.merge(Setting(key=key, value=value))
    db.commit()


def _parse_ts(raw: str):
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _to_out(v: dict[str, str]) -> SettingsOut:
    last_synced_raw = v.get("cloud_sync_last_synced_at") or ""
    last_synced = None
    if last_synced_raw:
        try:
            last_synced = datetime.fromisoformat(last_synced_raw)
        except ValueError:
            last_synced = None

    commander_check_raw = v.get("commander_last_check_at") or ""
    commander_check_at = None
    if commander_check_raw:
        try:
            commander_check_at = datetime.fromisoformat(commander_check_raw)
        except ValueError:
            commander_check_at = None
    commander_connected_raw = v.get("commander_last_connected") or ""
    commander_connected = {"true": True, "false": False}.get(commander_connected_raw)

    update_checked_at = _parse_ts(v.get("update_last_checked_at") or "")
    update_applied_at = _parse_ts(v.get("update_last_applied_at") or "")
    update_requested_at = _parse_ts(v.get("update_check_requested_at") or "")
    update_pending = bool(update_requested_at and (not update_checked_at or update_requested_at > update_checked_at))
    agent_seen_at = _parse_ts(v.get("update_agent_last_seen_at") or "")
    agent_mode = v.get("update_agent_mode") or ""
    agent_online = _agent_online(agent_seen_at, agent_mode)

    return SettingsOut(
        poll_interval_minutes=int(v.get("poll_interval_minutes") or 60),
        poll_aligned=(v.get("poll_aligned") or "true").lower() == "true",
        available_intervals=AVAILABLE_INTERVALS,
        device_id=v.get("device_id") or "",
        remote_enabled=(v.get("remote_enabled") or "false").lower() == "true",
        remote_server_url=v.get("remote_server_url") or "",
        poll_now_pending=bool(v.get("poll_now_requested_at")),
        cloud_sync_enabled=(v.get("cloud_sync_enabled") or "false").lower() == "true",
        cloud_sync_url=v.get("cloud_sync_url") or "",
        cloud_sync_device_id=v.get("cloud_sync_device_id") or "",
        # Never send the device secret back to the browser: anyone who can
        # open this dashboard (e.g. if an operator port-forwards it) could
        # otherwise read it and push fake data to the cloud as this station.
        # The UI gets a placeholder, and PUT ignores the placeholder.
        cloud_sync_device_secret=SECRET_PLACEHOLDER if v.get("cloud_sync_device_secret") else "",
        cloud_sync_interval_minutes=int(v.get("cloud_sync_interval_minutes") or 30),
        cloud_sync_last_synced_at=last_synced,
        commander_sync_enabled=(v.get("commander_sync_enabled") or "false").lower() == "true",
        commander_reader_url=v.get("commander_reader_url") or "",
        commander_price_tier=v.get("commander_price_tier") or "cash",
        commander_sync_interval_minutes=int(v.get("commander_sync_interval_minutes") or 60),
        commander_last_check_at=commander_check_at,
        commander_last_connected=commander_connected,
        commander_last_error=v.get("commander_last_error") or None,
        commander_consecutive_failures=int(v.get("commander_consecutive_failures") or 0),
        commander_failure_threshold=int(v.get("commander_failure_threshold") or 5),
        commander_auto_disabled=(
            (v.get("commander_sync_enabled") or "false").lower() != "true"
            and int(v.get("commander_consecutive_failures") or 0) >= int(v.get("commander_failure_threshold") or 5)
        ),
        default_tax_rate_percent=(
            float(v["default_tax_rate_percent"])
            if (v.get("default_tax_rate_percent") or "").strip() else None
        ),
        default_additional_fee_per_gallon=(
            float(v["default_additional_fee_per_gallon"])
            if (v.get("default_additional_fee_per_gallon") or "").strip() else None
        ),
        brand_preset=v.get("brand_preset") or "default",
        brand_primary_color=v.get("brand_primary_color") or "#3b82f6",
        brand_secondary_color=v.get("brand_secondary_color") or "#6366f1",
        brand_accent_color=v.get("brand_accent_color") or "#3b82f6",
        brand_logo_data_url=v.get("brand_logo_data_url") or "",
        update_check_enabled=(v.get("update_check_enabled") or "false").lower() == "true",
        update_check_interval_days=int(v.get("update_check_interval_days") or 7),
        update_last_checked_at=update_checked_at,
        update_last_applied_at=update_applied_at,
        update_current_ref=v.get("update_current_ref") or "",
        update_last_result=v.get("update_last_result") or "",
        update_check_pending=update_pending,
        update_check_request_source=v.get("update_check_request_source") or "",
        update_state=v.get("update_state") or "",
        update_current_version=v.get("update_current_version") or "",
        update_available_ref=v.get("update_available_ref") or "",
        update_bad_ref=v.get("update_bad_ref") or "",
        update_agent_last_seen_at=agent_seen_at,
        update_agent_mode=agent_mode,
        update_agent_version=v.get("update_agent_version") or "",
        update_agent_host=v.get("update_agent_host") or "",
        update_agent_online=agent_online,
    )


def _agent_online(seen_at, mode: str) -> bool:
    """Daemon heartbeats every ~30s; a cron one-shot only once per run
    (typically hourly). Allow a little slack on each."""
    if not seen_at:
        return False
    if seen_at.tzinfo is None:
        seen_at = seen_at.replace(tzinfo=timezone.utc)
    age = (datetime.now(tz=timezone.utc) - seen_at).total_seconds()
    return age <= (180 if mode == "daemon" else 2 * 3600 + 300)


SECRET_PLACEHOLDER = "********"


@router.get("/settings", response_model=SettingsOut)
def get_settings(db: Session = Depends(get_db)):
    return _to_out(_get_all(db))


@router.put("/settings", response_model=SettingsOut)
def update_settings(update: SettingsUpdate, db: Session = Depends(get_db)):
    _get_all(db)  # ensure defaults exist before partial update

    if update.poll_interval_minutes is not None:
        if not (1 <= update.poll_interval_minutes <= 1440):
            raise HTTPException(
                status_code=400,
                detail="poll_interval_minutes must be between 1 and 1440",
            )
        _set(db, "poll_interval_minutes", str(update.poll_interval_minutes))

    if update.poll_aligned is not None:
        _set(db, "poll_aligned", "true" if update.poll_aligned else "false")

    if update.remote_enabled is not None:
        _set(db, "remote_enabled", "true" if update.remote_enabled else "false")

    if update.remote_server_url is not None:
        _set(db, "remote_server_url", update.remote_server_url)

    if update.device_id is not None:
        candidate = update.device_id.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{8,64}", candidate):
            raise HTTPException(
                status_code=400,
                detail="device_id must be 8-64 hex characters (0-9, a-f)",
            )
        _set(db, "device_id", candidate)

    # ── Cloud sync (cloud/) — picked up by the sync container on its next
    #    ~15s tick, no restart needed, same as poll_interval_minutes above. ──
    if update.cloud_sync_enabled is not None:
        _set(db, "cloud_sync_enabled", "true" if update.cloud_sync_enabled else "false")

    if update.cloud_sync_url is not None:
        candidate = update.cloud_sync_url.strip().rstrip("/")
        if candidate and not re.match(r"^https?://", candidate):
            raise HTTPException(status_code=400, detail="cloud_sync_url must start with http:// or https://")
        _set(db, "cloud_sync_url", candidate)

    if update.cloud_sync_device_id is not None:
        _set(db, "cloud_sync_device_id", update.cloud_sync_device_id.strip())

    if update.cloud_sync_device_secret is not None and update.cloud_sync_device_secret != SECRET_PLACEHOLDER:
        _set(db, "cloud_sync_device_secret", update.cloud_sync_device_secret.strip())

    if update.cloud_sync_interval_minutes is not None:
        if not (1 <= update.cloud_sync_interval_minutes <= 1440):
            raise HTTPException(
                status_code=400,
                detail="cloud_sync_interval_minutes must be between 1 and 1440",
            )
        _set(db, "cloud_sync_interval_minutes", str(update.cloud_sync_interval_minutes))

    # ── Commander price sync — picked up by the poller on its next ~15s
    #    tick, no restart needed, same as poll_interval_minutes above. ──────
    if update.commander_sync_enabled is not None:
        _set(db, "commander_sync_enabled", "true" if update.commander_sync_enabled else "false")
        if update.commander_sync_enabled:
            # Fresh start on manual re-enable — including the common case of
            # this having been auto-disabled by the failure-count circuit
            # breaker (e.g. after updating a rotated password in
            # commander-reader and flipping this back on).
            _set(db, "commander_consecutive_failures", "0")

    if update.commander_failure_threshold is not None:
        if update.commander_failure_threshold < 1:
            raise HTTPException(status_code=400, detail="commander_failure_threshold must be >= 1")
        _set(db, "commander_failure_threshold", str(update.commander_failure_threshold))

    if update.commander_reader_url is not None:
        candidate = update.commander_reader_url.strip().rstrip("/")
        if candidate and not re.match(r"^https?://", candidate):
            raise HTTPException(status_code=400, detail="commander_reader_url must start with http:// or https://")
        _set(db, "commander_reader_url", candidate)

    if update.commander_price_tier is not None:
        candidate = update.commander_price_tier.strip().lower()
        if candidate not in ("cash", "credit"):
            raise HTTPException(status_code=400, detail="commander_price_tier must be 'cash' or 'credit'")
        _set(db, "commander_price_tier", candidate)

    if update.commander_sync_interval_minutes is not None:
        if not (1 <= update.commander_sync_interval_minutes <= 1440):
            raise HTTPException(
                status_code=400,
                detail="commander_sync_interval_minutes must be between 1 and 1440",
            )
        _set(db, "commander_sync_interval_minutes", str(update.commander_sync_interval_minutes))

    if update.default_tax_rate_percent is not None:
        if update.default_tax_rate_percent < 0:
            raise HTTPException(status_code=400, detail="default_tax_rate_percent must be >= 0")
        _set(db, "default_tax_rate_percent", str(update.default_tax_rate_percent))

    # No >= 0 constraint here — negative values are intentional (a fee that
    # increases margin instead of reducing it), unlike tax rate above.
    if update.default_additional_fee_per_gallon is not None:
        _set(db, "default_additional_fee_per_gallon", str(update.default_additional_fee_per_gallon))

    # ── Branding ──────────────────────────────────────────────────────────
    if update.brand_preset is not None:
        _set(db, "brand_preset", update.brand_preset.strip()[:64])

    for field in ("brand_primary_color", "brand_secondary_color", "brand_accent_color"):
        value = getattr(update, field)
        if value is not None:
            candidate = value.strip()
            if not re.fullmatch(r"#[0-9a-fA-F]{6}", candidate):
                raise HTTPException(status_code=400, detail=f"{field} must be a hex color like #3b82f6")
            _set(db, field, candidate.lower())

    # ── Software update checking — opt-in, independent of licensing (there
    #    is none on this side) and of cloud sync. See updater/README.md. ──
    if update.update_check_enabled is not None:
        _set(db, "update_check_enabled", "true" if update.update_check_enabled else "false")

    if update.update_check_interval_days is not None:
        if not (1 <= update.update_check_interval_days <= 90):
            raise HTTPException(status_code=400, detail="update_check_interval_days must be between 1 and 90")
        _set(db, "update_check_interval_days", str(update.update_check_interval_days))

    if update.brand_logo_data_url is not None:
        candidate = update.brand_logo_data_url.strip()
        if candidate:
            if not candidate.startswith("data:image/"):
                raise HTTPException(status_code=400, detail="brand_logo_data_url must be a data:image/... URL")
            # ~2.5MB of base64 (~1.8MB actual image) — plenty for a logo,
            # keeps the settings row from growing unreasonably large.
            if len(candidate) > 2_500_000:
                raise HTTPException(status_code=400, detail="Logo image is too large — please use a smaller file (under ~1.5MB)")
        _set(db, "brand_logo_data_url", candidate)

    return _to_out(_get_all(db))


@router.post("/settings/poll-now")
def trigger_poll_now(db: Session = Depends(get_db)):
    """Ask the poller to run an out-of-cycle poll on its next tick (~15s)."""
    _get_all(db)
    _set(db, "poll_now_requested_at", datetime.now(tz=timezone.utc).isoformat())
    return {"status": "requested"}


@router.post("/settings/update/check-now")
def trigger_update_check_now(db: Session = Depends(get_db)):
    """
    Ask the host-level update agent (updater/check_for_updates.py) to run a
    check right away. Same flag a cloud-triggered request ends up setting
    (sync/main.py's apply_pending_update_check_request writes it with
    source=cloud), so there's one code path for both.

    Works whether or not automatic checking is enabled: the toggle controls
    the schedule, this is an explicit one-off request. It never turns the
    schedule on.
    """
    values = _get_all(db)
    _set(db, "update_check_requested_at", datetime.now(tz=timezone.utc).isoformat())
    _set(db, "update_check_request_source", "local")
    seen = None
    raw = values.get("update_agent_last_seen_at") or ""
    if raw:
        try:
            seen = datetime.fromisoformat(raw)
        except ValueError:
            seen = None
    if not _agent_online(seen, values.get("update_agent_mode") or ""):
        return {
            "status": "requested_no_agent",
            "detail": "Queued, but the update agent hasn't checked in recently, so nothing may pick this up. "
                      "Install it on this PC with updater/install-agent.sh (Linux) or "
                      "updater/install-agent.ps1 (Windows).",
        }
    return {"status": "requested"}


@router.post("/settings/update/agent-heartbeat")
def update_agent_heartbeat(body: dict, db: Session = Depends(get_db)):
    """Called by the update agent every ~30s (daemon) or once per run (cron).
    Lets the dashboard and the cloud see whether an agent is installed and
    alive, which was the silent failure mode of the first version."""
    _get_all(db)
    _set(db, "update_agent_last_seen_at", datetime.now(tz=timezone.utc).isoformat())
    _set(db, "update_agent_mode", str(body.get("mode") or "")[:32])
    _set(db, "update_agent_version", str(body.get("agent_version") or "")[:32])
    _set(db, "update_agent_host", str(body.get("host") or "")[:128])
    if body.get("current_ref"):
        _set(db, "update_current_ref", str(body["current_ref"])[:64])
    if body.get("current_version"):
        _set(db, "update_current_version", str(body["current_version"])[:64])
    return {"ok": True}


@router.post("/settings/update/report")
def report_update_check_result(body: dict, db: Session = Depends(get_db)):
    """
    Called by updater/check_for_updates.py (a host-level script, not a
    container — see updater/README.md for why) after it runs a check, to
    record the outcome for display in the Settings -> Software Updates
    panel. Not meant to be called from the frontend directly.

    Body: {"applied": bool, "current_ref": str, "result": str}
    Clearing "pending" happens implicitly: update_check_pending is derived
    as (update_check_requested_at > update_last_checked_at), and this
    endpoint always advances update_last_checked_at to now.
    """
    _get_all(db)
    now = datetime.now(tz=timezone.utc).isoformat()
    state = str(body.get("state") or "")
    # "checking"/"updating" are progress pings, not a finished check, so
    # they don't advance last_checked_at (which would clear a pending
    # request before the check actually completes... harmless, but it
    # also makes the UI say "checked just now" while it's still running).
    # A finished check (or a legacy v1 agent, which sends no state) does.
    if state not in ("checking", "updating") and not body.get("replay"):
        _set(db, "update_last_checked_at", now)
    if state:
        _set(db, "update_state", state[:32])
    for key, field in (("current_version", "update_current_version"),
                       ("available_ref", "update_available_ref"),
                       ("bad_ref", "update_bad_ref")):
        if body.get(key) is not None:
            _set(db, field, str(body.get(key) or "")[:64])
    if body.get("current_ref") is not None:
        _set(db, "update_current_ref", str(body.get("current_ref") or ""))
    if body.get("result") is not None:
        _set(db, "update_last_result", str(body.get("result") or ""))
    if body.get("applied") and not body.get("replay"):
        _set(db, "update_last_applied_at", now)
    return {"ok": True}


@router.post("/settings/device-id/regenerate", response_model=DeviceIdOut)
def regenerate_device_id(db: Session = Depends(get_db)):
    new_id = secrets.token_hex(16)
    _set(db, "device_id", new_id)
    return DeviceIdOut(device_id=new_id)


@router.post("/settings/commander/test", response_model=CommanderTestOut)
def test_commander_connection(db: Session = Depends(get_db)):
    """
    On-demand check of whatever commander_reader_url is currently saved —
    the UI equivalent of running `curl http://<host>:8200/health` yourself.
    Result is also written to settings so it shows up passively afterward
    without re-testing (poller's own periodic sync updates the same fields,
    so this is just a way to check right now instead of waiting).
    """
    values = _get_all(db)
    base_url = (values.get("commander_reader_url") or "").strip().rstrip("/")
    checked_at = datetime.now(tz=timezone.utc)

    if not base_url:
        raise HTTPException(
            status_code=400,
            detail="No commander_reader_url configured yet — save one below first.",
        )

    connected = False
    error = None
    grades: list[CommanderGradeOut] = []
    try:
        with httpx.Client(timeout=8.0) as client:
            health = client.get(f"{base_url}/health")
            health.raise_for_status()
            connected = health.json().get("connected") is not False
            if connected:
                prices = client.get(f"{base_url}/prices")
                prices.raise_for_status()
                for g in prices.json().get("grades", []):
                    in_effect = g.get("in_effect") or {}
                    grades.append(CommanderGradeOut(
                        id=g.get("id"),
                        name=g.get("name") or f"Grade {g.get('id')}",
                        cash=in_effect.get("cash"),
                        credit=in_effect.get("credit"),
                    ))
            else:
                error = "commander-reader is reachable but reports the Commander itself is unreachable."
    except Exception as exc:
        error = str(exc)

    _set(db, "commander_last_check_at", checked_at.isoformat())
    _set(db, "commander_last_connected", "true" if connected else "false")
    _set(db, "commander_last_error", error or "")

    return CommanderTestOut(
        connected=connected, checked_at=checked_at, error=error,
        grades_count=len(grades) if connected else None, grades=grades,
    )
