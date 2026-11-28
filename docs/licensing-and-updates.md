# Licensing + Update Mechanism — implementation notes

Companion to the dev handoff doc ("TLS Fuel Platform — Dev Handoff:
Licensing + Update Mechanism"). That doc is the spec; this is what actually
got built against it, including a few deliberate simplifications worth a
quick sign-off before this goes further. Repo stays unsplit for now per
Raffi's note — Local Instance and Cloud Utility are still developed
together in one repo, one `docker-compose.yml`, gated by Compose profiles.

## 1. Scope split — confirmed, not re-done

The codebase already separates cleanly:

- **Local Instance**: `api/`, `poller/`, `frontend/`, `sync/` — polls the
  TLS-350, decodes, stores locally, serves the local dashboard. Runs fully
  standalone (`COMPOSE_PROFILES=station-core,station-ui`), no network
  dependency, no license check anywhere in this code path.
- **Cloud Utility**: `cloud/cloud-api/`, `cloud/cloud-frontend/` — multi-site
  aggregation, cross-station dashboards, supplier ordering. The only piece
  that checks a license (`cloud/cloud-api/licensing.py`).

No untangling ticket was needed — these were already independently
runnable via Compose profiles before this work started.

## 2. License gating (Cloud Utility only)

New service: **`license-server/`** — a database of passphrases you hand
out, nothing more. SQLite-backed (see `license-server/README.md` for why —
low write volume, "keep this simple"). Own Compose profile (`license`),
own Dockerfile, never contacted by a Local Instance.

**This section was rebuilt once already, after the first pass (Annual
phone-home key + signed offline "Unlimited" license files, JWT-based) ran
into real activation friction — confusing a passphrase for a license file,
missing signing-key configuration, PEM formatting issues. Raffi's call was
to throw that out for something deliberately simpler:** one passphrase
type, always phoned home, no signing keys, no license files, no offline
verification. What's below describes the current (second, simplified)
design — see git history if you need the original spec's shape for
reference.

- You (Raffi) create a **License** by choosing the passphrase text
  yourself (`POST /admin/licenses`, e.g. `GARDENA-2026`) — not
  auto-generated, since this is a hand-issued system.
- Each license has a **use limit** (`max_uses`, default 1 — how many
  different Cloud Utility instances may activate with it) and a **fixed
  expiry set at creation** (`valid_days`, default 365; omit for
  never-expires).
- A **master passphrase** is auto-seeded on first boot with unlimited uses
  and no expiry, but only if `MASTER_PASSPHRASE` is set. There is no default
  (the old built-in default was public in this repo; suspend it on any license
  server seeded before Nov 2026).
- "1-time use" and "phones home every day" coexist via a redemption
  record: a Cloud Utility generates a random `instance_id` for itself once
  and persists it forever; its first successful check against a passphrase
  consumes one use, every check after that from the same instance is a
  free re-check. See `license-server/models.py`'s docstring for the
  mechanics.

Cloud Utility side (`cloud/cloud-api/`):
- `models.CloudLicenseState` — single-row cache of current license status
  (`configured_passphrase`, `instance_id`, plus status/dates).
- `licensing.py` — one code path: POST `{passphrase, instance_id}` to
  `{LICENSE_SERVER_URL}/license/check` on startup and on a loop
  (`LICENSE_CHECK_INTERVAL_HOURS`, default 24). A run of failures
  (unreachable OR the server says invalid) starts a 45-day grace clock
  (`LICENSE_GRACE_DAYS`); a single successful check clears it immediately.
- `routers/license.py` — `/api/license/banner` (any user), `/api/license/status`
  + `/api/license/recheck` (admin only), `/api/license/config` +
  `/api/license/activate` + `/api/license/deactivate` (admin only — submit
  or clear the passphrase from the UI).
- `auth.require_not_degraded` — dependency applied to `stations.py`,
  `supplier.py`, and `notifications.py`'s routers.

**Degraded-mode scope, per Raffi's answer to the open question:** non-admin
users and suppliers lose access to *all* data served by those three
routers while degraded — not just ordering/reports. Admins keep full
functionality, including the admin-only **License** page (Admin -> License
tab in the cloud frontend) showing when the license was applied, when it
expires, and whether currently in grace. `push.py`'s `vapid-public-key`
endpoint was left ungated (it's unauthenticated subscription plumbing, not
data) — flag if you want it gated too.

Historical data is never deleted on a lapse — degraded mode only blocks
*serving* it to non-admins going forward; ingestion (`ingest.py`) is never
gated at all, so new data keeps landing during a lapse, per spec.

**Key management.** `LICENSE_SERVER_ADMIN_TOKEN_HASH` gates all `/admin/*`
routes on the license server — it's a **hash** (SHA-256), not the token
itself, generate it with `python3 license-server/hash_secret.py`; the
plaintext token only ever exists in your own hands. Passphrases themselves
are stored as-is (not hashed) in the `licenses` table — they're reusable
codes you look up and hand out again, not one-time secrets, so there's
nothing to gain from hashing them.

**License activation lives in the UI.** `CLOUD_LICENSE_KEY` is an
initial-deployment convenience only: it seeds `CloudLicenseState` exactly
once, on a brand new deployment with an empty database
(`licensing._seed_from_env_once`). From then on, activating a license,
switching to a new passphrase, or clearing the configured license entirely
is done from **Admin -> License** in the cloud frontend — paste the
passphrase, no env edits or restart. Activation validates (phones home)
before persisting, so a bad paste fails immediately with a clear error
instead of silently starting a 45-day degrade clock. Deployment-level
settings that describe *how this instance is wired up* rather than *which
license it holds* — `LICENSE_SERVER_URL`, `LICENSE_GRACE_DAYS`,
`LICENSE_CHECK_INTERVAL_HOURS` — stay env-only; there's no reasonable
"submit this in a form" story for those.

## 3. Update mechanism (Local Instance)

**v2 (Nov 2026).** v1 never actually ran on any station: it was a one-shot
script that needed a hand-made cron / Task Scheduler entry, and nothing
created one. v2 is a long-running host **update agent**; full details and
the v1 -> v2 fix list are in `updater/README.md`. Summary:

- `updater/check_for_updates.py --daemon`, installed as a systemd service
  (`updater/install-agent.sh`, offered by `install.sh`) or a Windows
  Scheduled Task (`updater/install-agent.ps1`). Polls the local API every
  30 s and heartbeats, so the dashboard and the cloud can see whether it's
  alive.
- Each update: fast-forward only, build before swapping containers, health
  check on `/api/health`, automatic rollback and skip-list for a bad
  release. Refuses (reports "blocked") on local commits or edited tracked
  files instead of merging.
- Triggers: automatic schedule (`update_check_enabled`, default **off**,
  every `update_check_interval_days`, default 7); local "Check for updates
  now" button; cloud Admin -> Stations "Check for updates". **The toggle
  only controls the schedule. Both buttons always run (cloud force),**
  per Raffi's Nov 2026 decision. The cloud path is still pull-only: cloud
  sets a flag, the station's sync container picks it up and writes the
  local request with `source=cloud`.
- Status flows back up: sync relays the agent's `update_*` settings to
  `POST /ingest/update-status`, shown in Admin -> Stations -> Software.

### Remaining deviations from the original spec

1. **No signed-package verification.** Trust is the repo's own HTTPS/SSH
   access (git), not a separate signing key. Scoped follow-up if wanted.
2. **Host-level agent instead of a container**, for the bind-mount and
   self-rebuild reasons in the agent's docstring.
3. **Auto-apply, not notify-then-click**, when the schedule is on.

## What to configure before using any of this

- **Nothing is required for local dev.** `CLOUD_LICENSE_KEY` unset means
  the Cloud Utility runs "unconfigured" — no gating triggers. (To test the
  gated path, set `MASTER_PASSPHRASE` on the license server to any phrase.)
- To license a real Cloud Utility deployment: stand up `license-server`
  (profile `license`), generate + set `LICENSE_SERVER_ADMIN_TOKEN_HASH` via
  `hash_secret.py`, issue a passphrase via the license server's admin API
  (see `license-server/README.md`), then activate it from **Admin ->
  License** in the cloud frontend — no need to put it in an env var at all
  unless you want it pre-seeded before first login. See `.env.example` /
  `cloud/.env.cloud.example` for the full var list with comments.
- To enable updates on a station: install the agent
  (`sudo bash updater/install-agent.sh` or `.\updater\install-agent.ps1`),
  then optionally turn on the automatic schedule in Settings -> Software
  updates. Manual and cloud-requested checks work as soon as the agent runs.

## Suggested build-order status

1. ~~Split Local Instance / Cloud Utility~~ — already separable, confirmed.
2. License server (simple passphrase + redemption model) — done.
3. Cloud Utility gating + 45-day degrade — done.
4. Update-manifest / check endpoint — simplified per section 3's
   deviations above (no separate manifest endpoint; the updater compares
   git HEAD directly).
5. Rollback: **built in v2** (health-checked, automatic). Signature
   verification: still not built, see deviation #1.
6. Automate the interval + explicit toggle — done (opt-in, off by default).
