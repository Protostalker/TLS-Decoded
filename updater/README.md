# Software updates (Local Instance)

The station updates itself from the GitHub repo: `git` fast-forward plus
`docker compose build` / `up -d`, with a health check and automatic
rollback. The work is done by a small **update agent** that runs on the
station PC itself (not in a container, because it has to drive git and
Docker on the host).

## Why updates "did nothing" before (v1)

v1 shipped `check_for_updates.py` as a one-shot script and told you to add a
cron / Task Scheduler entry by hand. `install.sh` never did that, so on every
station nothing was running it. The dashboard button and the cloud button
both just set a flag that nobody read. v2 fixes that and a few smaller bugs:

| v1 problem | v2 |
|---|---|
| Nothing ran the script unless you set up cron yourself | `install-agent.sh` / `install-agent.ps1` install it as a service; `install.sh` offers to do it |
| No way to tell whether anything was listening | Agent heartbeat; dashboard and cloud show "agent running / not installed" |
| Hourly cron meant "Check now" could take up to an hour | Daemon polls every 30 s |
| `git` refused to run as root/SYSTEM on a user-owned clone ("dubious ownership") | `safe.directory` scoped to this repo |
| `git pull` could hang on a credential prompt | `GIT_TERMINAL_PROMPT=0` |
| Local edits or local commits made `git pull` fail or merge | Detected up front, reported as "blocked" with the file names, nothing touched |
| A build failure could leave a half-updated checkout | Build first, while old containers keep running; on failure reset back |
| No rollback | Health check on `/api/health`; unhealthy release is rolled back and skipped by the schedule |
| Cloud button did nothing if auto-updates were off | Cloud request always runs (cloud force). The local toggle only controls the schedule |
| Cloud admin had no idea what a station was running | Sync relays agent status to Admin -> Stations -> Software |

## Install the agent

**Easiest, any OS:** `./install.sh` offers it at the end of setup. On a station
that's already configured, run just that step (git-bash on Windows, a normal
shell on Linux/WSL):

```bash
./install.sh --agent-only
```

On Windows it opens an admin (UAC) prompt and registers the Scheduled Task; on
Linux it installs the systemd service with sudo. On WSL without systemd it
tells you how to turn systemd on first. The manual commands below do the same.


**Linux station (systemd, e.g. the gasdash-local VM):**

```bash
cd ~/TLS-Decoded            # wherever the repo is
sudo bash updater/install-agent.sh
bash updater/install-agent.sh --status      # check it
journalctl -u tls-decoded-updater -f     # follow the log
```

It runs as the user who owns the checkout if that user is in the `docker`
group, otherwise as root.

**Windows station (Docker Desktop):** in an elevated PowerShell in the repo:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\updater\install-agent.ps1
.\updater\install-agent.ps1 -Status
```

This registers a Scheduled Task that starts at logon (Docker Desktop only
runs in a logged-in session), runs windowless, restarts if it exits, and logs
to `updater\agent.log`. Turn on auto-login for the station PC so it recovers
after a power cut.

Remove with `--uninstall` / `-Uninstall`.

## Who triggers an update

| Trigger | Runs when automatic checks are OFF? |
|---|---|
| Schedule (every N days, Settings -> Software updates) | No, that's what the toggle controls |
| "Check for updates now" on the local dashboard | Yes |
| "Check for updates" on the cloud Admin -> Stations page | Yes (cloud force) |
| `python3 updater/check_for_updates.py --force` on the box | Yes |

Cloud requests never open an inbound connection: the cloud sets a flag, the
station's `sync` container picks it up on its 15 s tick and writes the local
request flag, and the agent picks that up within 30 s.

## What a check does

1. `git fetch`, compare `HEAD` with the tracking branch.
2. Up to date: report and stop. Local commits or edited tracked files: report
   **blocked** with the reason and stop (it never merges or stashes).
3. Fast-forward, then `docker compose build`. Build fails: reset to the old
   commit, report **failed**. Old containers never stopped.
4. `docker compose up -d`, then wait up to 240 s for `/api/health`.
5. Healthy: report **updated**. Not healthy: reset to the old commit,
   rebuild, bring it back up, report **rolled_back**, and remember the bad
   commit so the schedule doesn't retry it every interval. A newer commit or
   any manual / cloud request will try again.

Database changes in this repo are additive (`ADD COLUMN IF NOT EXISTS`), so
the previous release keeps working on a DB the new release already touched.
Keep it that way, or rollback stops being safe.

## Running it by hand

```bash
python3 updater/check_for_updates.py           # one-shot, obeys schedule + toggle (cron-compatible)
python3 updater/check_for_updates.py --force   # check and apply now
python3 updater/check_for_updates.py --daemon  # what the service runs
python3 updater/check_for_updates.py --status  # print the agent's local state file
```

`update.sh` / `update.bat` still exist as the no-frills manual escape hatch
(plain `git pull` + `docker compose up -d --build`, no checks, no rollback).

## Env vars

- `LOCAL_API_URL` (default `http://localhost:8000`): change if `API_PORT` isn't 8000. The installers set it from `.env`.
- `REPO_PATH` (default: this folder's parent).
- `UPDATER_POLL_SECONDS` (default 30), `UPDATER_HEALTH_TIMEOUT_SECONDS` (default 240).
- `UPDATER_LOG_FILE` / `--log-file`: also log to a rotating file.

## Files the agent writes (gitignored)

- `updater/.agent-state.json`: last report and any in-progress update, so a
  crash or power cut mid-update is detected and recovered on next start.
- `updater/.agent.lock`: stops cron and the daemon from updating at once.
- `updater/agent.log`: Windows only (Linux uses journald).
