#!/usr/bin/env python3
"""
TLS-Decoded Local Instance: software update agent.

Runs on the HOST (not in a container) because it has to run `git` and
`docker compose` against the real repo checkout. Doing that from inside a
sibling container over the Docker socket breaks relative bind mounts
(`./config:/app/config:ro`) and the container would also be rebuilding
itself mid-run. A host process avoids both problems.

Two ways to run it:

  python3 updater/check_for_updates.py --daemon
      Recommended. Long-running agent installed as a service by
      updater/install-agent.sh (Linux, systemd) or
      updater/install-agent.ps1 (Windows, Task Scheduler). Polls the local
      API every POLL_SECONDS (default 30s), so a "Check for updates now"
      click, locally or from the cloud, is picked up within ~30 seconds.
      Sends a heartbeat so the dashboard can show whether the agent is
      actually running (the old version failed silently when no cron job
      had been set up, which is why updates "did nothing").

  python3 updater/check_for_updates.py
      One-shot. Same logic, runs once and exits. Fine for cron.

  python3 updater/check_for_updates.py --force
      One-shot, ignores the schedule and the enabled toggle. Same as
      clicking "Check for updates now".

What a check does:
  1. git fetch. Compare HEAD with the tracking branch (@{u}).
  2. Refuse (and say why) if there are local edits to tracked files or
     local commits that aren't on the remote. Never merges, never stashes.
  3. Fast-forward to the remote, then `docker compose build`. The running
     containers are untouched during the build, so a failed build costs
     nothing: the code is reset back and the old stack keeps running.
  4. `docker compose up -d`, then wait for GET /api/health to pass.
  5. If the new stack doesn't come up healthy within HEALTH_TIMEOUT_SECONDS,
     roll back: reset to the previous commit, rebuild, bring it up again,
     and remember the bad commit so the scheduled check doesn't retry it in
     a loop. A newer commit, or a manual / cloud "check now", clears that.
  6. Report the outcome to the local API (Settings -> Software updates),
     which the sync container also relays up to the cloud admin page.

Who can trigger an update:
  - Schedule: only when "Check for software updates" is enabled locally
    (update_check_enabled) and update_check_interval_days have passed.
  - Manual "Check for updates now" on the local dashboard: always runs.
  - Cloud admin "Check for updates": always runs (cloud force). The local
    toggle only controls the automatic schedule.

Stdlib only, Python 3.8+, works on Linux and Windows.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Optional

AGENT_VERSION = "2.0.1"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] updater: %(message)s")
logger = logging.getLogger("updater")

API_URL = os.environ.get("LOCAL_API_URL", "http://localhost:8000").rstrip("/")
REPO_PATH = os.path.abspath(
    os.environ.get("REPO_PATH", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)
POLL_SECONDS = int(os.environ.get("UPDATER_POLL_SECONDS", "30"))
HEALTH_TIMEOUT_SECONDS = int(os.environ.get("UPDATER_HEALTH_TIMEOUT_SECONDS", "240"))
HTTP_TIMEOUT = 15
STATE_FILE = os.path.join(REPO_PATH, "updater", ".agent-state.json")
LOCK_FILE = os.path.join(REPO_PATH, "updater", ".agent.lock")
LOCK_STALE_SECONDS = 2 * 60 * 60


# ── Local API ────────────────────────────────────────────────────────────────

def _api(method: str, path: str, body: Optional[dict] = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"{API_URL}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else {}


def _api_ok() -> bool:
    try:
        with urllib.request.urlopen(f"{API_URL}/api/health", timeout=5) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


# ── Local state file (survives the API being down mid-update) ───────────────

def _load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, STATE_FILE)
    except OSError as exc:
        logger.warning("Could not write %s: %s", STATE_FILE, exc)


# ── Single-instance lock (cron and the daemon must not both update) ─────────

class _Lock:
    def __init__(self, path: str):
        self.path = path
        self.held = False

    def acquire(self) -> bool:
        try:
            if os.path.exists(self.path) and time.time() - os.path.getmtime(self.path) > LOCK_STALE_SECONDS:
                logger.warning("Removing stale lock %s", self.path)
                os.remove(self.path)
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w") as f:
                f.write(f"{os.getpid()} {datetime.now(tz=timezone.utc).isoformat()}\n")
            self.held = True
            return True
        except FileExistsError:
            return False
        except OSError as exc:
            logger.warning("Lock error (%s); continuing without a lock", exc)
            return True

    def release(self) -> None:
        if self.held:
            try:
                os.remove(self.path)
            except OSError:
                pass
            self.held = False


# ── Shell helpers ────────────────────────────────────────────────────────────

def _run(cmd: list[str], timeout: int = 1800) -> tuple[int, str]:
    logger.info("$ %s", " ".join(cmd))
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"  # never hang waiting for a password
    # On Windows the agent runs under pythonw.exe (no console), so every
    # console program it starts (git, docker) would pop up its own black
    # window for a moment. CREATE_NO_WINDOW keeps them hidden.
    extra = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        result = subprocess.run(
            cmd, cwd=REPO_PATH, capture_output=True, text=True,
            timeout=timeout, env=env, encoding="utf-8", errors="replace", **extra,
        )
    except FileNotFoundError as exc:
        return 127, f"{cmd[0]}: command not found ({exc})"
    except subprocess.TimeoutExpired:
        return 124, f"{' '.join(cmd)}: timed out after {timeout}s"
    out = ((result.stdout or "") + (result.stderr or "")).strip()
    if result.returncode != 0:
        logger.info("  -> exit %d: %s", result.returncode, out[-500:])
    return result.returncode, out


def _git(*args: str, timeout: int = 300) -> tuple[int, str]:
    # safe.directory: git refuses to touch a repo owned by another user
    # ("detected dubious ownership"), which is exactly what happens when a
    # root-owned service or SYSTEM scheduled task runs against a checkout
    # cloned by a normal user. Scope the exception to this one repo.
    return _run(["git", "-c", f"safe.directory={REPO_PATH}", *args], timeout=timeout)


_COMPOSE: Optional[list[str]] = None


def _compose() -> list[str]:
    global _COMPOSE
    if _COMPOSE is None:
        code, _ = _run(["docker", "compose", "version"], timeout=30)
        if code == 0:
            _COMPOSE = ["docker", "compose"]
        elif shutil.which("docker-compose"):
            _COMPOSE = ["docker-compose"]
        else:
            _COMPOSE = ["docker", "compose"]
    return _COMPOSE


def _head(short: bool = True) -> str:
    code, out = _git("rev-parse", "--short" if short else "--verify", "HEAD")
    return out.strip() if code == 0 else "unknown"


def _describe() -> str:
    code, out = _git("describe", "--tags", "--always", "--dirty")
    return out.strip() if code == 0 else _head()


def _subject(ref: str) -> str:
    code, out = _git("log", "-1", "--format=%s", ref)
    return out.strip() if code == 0 else ""


# ── Reporting ────────────────────────────────────────────────────────────────

def _report(state: str, result: str, applied: bool = False, **extra) -> None:
    body = {
        "state": state,
        "result": result,
        "applied": applied,
        "current_ref": _head(),
        "current_version": _describe(),
        **extra,
    }
    local = _load_state()
    local["last_report"] = body
    local["last_report_at"] = datetime.now(tz=timezone.utc).isoformat()
    local["unsent"] = True
    _save_state(local)
    try:
        _api("POST", "/api/settings/update/report", body)
        local["unsent"] = False
        _save_state(local)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        logger.warning("Could not report to the local API (will resend later): %s", exc)


def _resend_unsent_report() -> None:
    local = _load_state()
    if local.get("unsent") and local.get("last_report"):
        try:
            _api("POST", "/api/settings/update/report", {**local["last_report"], "replay": True})
            local["unsent"] = False
            _save_state(local)
            logger.info("Re-sent the last update report that the API missed.")
        except Exception:
            pass


# The heartbeat goes out every POLL_SECONDS (30s). Asking git for the
# version each time meant 2-3 git processes every 30 seconds for a value that
# only changes when this agent itself updates the checkout. Cache it, and
# refresh every 10 minutes (or right after an update, see run_check).
_version_cache: dict = {"at": 0.0, "ref": None, "version": None}
VERSION_CACHE_SECONDS = 600


def _cached_version(refresh: bool = False) -> tuple[str, str]:
    now = time.monotonic()
    if refresh or _version_cache["ref"] is None or now - _version_cache["at"] > VERSION_CACHE_SECONDS:
        _version_cache.update(at=now, ref=_head(), version=_describe())
    return _version_cache["ref"], _version_cache["version"]


def _heartbeat(mode: str) -> None:
    ref, version = _cached_version()
    try:
        _api("POST", "/api/settings/update/agent-heartbeat", {
            "agent_version": AGENT_VERSION,
            "mode": mode,
            "host": socket.gethostname(),
            "platform": f"{platform.system()} {platform.release()}",
            "repo_path": REPO_PATH,
            "current_ref": ref,
            "current_version": version,
        })
    except Exception as exc:
        logger.debug("Heartbeat failed: %s", exc)


# ── Decision: is a check due? ────────────────────────────────────────────────

def _parse_ts(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _decide(settings: dict, force: bool) -> tuple[bool, bool, str]:
    """Returns (run_now, manual, reason). manual=True means an explicit
    request (button, cloud, --force) which also overrides a remembered
    bad commit."""
    if force:
        return True, True, "forced from the command line"
    if settings.get("update_check_pending"):
        source = settings.get("update_check_request_source") or "local"
        return True, True, f"requested ({source})"
    if not settings.get("update_check_enabled"):
        return False, False, "automatic checks are off"
    last = _parse_ts(settings.get("update_last_checked_at"))
    days = int(settings.get("update_check_interval_days") or 7)
    if last is None:
        return True, False, "scheduled (never checked before)"
    elapsed = datetime.now(tz=timezone.utc) - last
    if elapsed.total_seconds() >= days * 86400:
        return True, False, f"scheduled (every {days}d)"
    return False, False, f"not due (every {days}d, last {last.isoformat()})"


# ── The update itself ───────────────────────────────────────────────────────

def _wait_healthy(timeout: int) -> bool:
    deadline = time.monotonic() + timeout
    # Give compose a moment to actually stop the old api container, so a
    # still-running old container can't make the check pass instantly.
    time.sleep(10)
    while time.monotonic() < deadline:
        if _api_ok():
            # Require it to stay up for a few seconds (catches crash loops).
            time.sleep(8)
            if _api_ok():
                return True
        time.sleep(5)
    return False


def _rebuild() -> tuple[bool, str]:
    code, out = _run([*_compose(), "build"], timeout=3600)
    if code != 0:
        return False, f"build failed: {out[-400:]}"
    code, out = _run([*_compose(), "up", "-d"], timeout=900)
    if code != 0:
        return False, f"compose up failed: {out[-400:]}"
    return True, ""


def run_check(manual: bool, reason: str, settings: dict) -> int:
    logger.info("Checking for updates: %s", reason)
    _report("checking", f"Checking for updates ({reason})")

    code, out = _git("fetch", "--quiet", "--prune", timeout=180)
    if code != 0:
        _report("failed", f"git fetch failed: {out[:300]}")
        return 1

    code, upstream = _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if code != 0:
        _report("failed", "This checkout has no upstream branch (run: git branch --set-upstream-to=origin/main)")
        return 1
    upstream = upstream.strip()

    code, counts = _git("rev-list", "--left-right", "--count", f"HEAD...{upstream}")
    try:
        ahead, behind = (int(x) for x in counts.split())
    except ValueError:
        _report("failed", f"Could not compare HEAD with {upstream}: {counts[:200]}")
        return 1

    _, remote_full = _git("rev-parse", upstream)
    remote_full = remote_full.strip()
    remote_short = remote_full[:7]

    if behind == 0:
        _report("idle", "Already up to date", available_ref="")
        logger.info("Already up to date (%s).", _head())
        return 0

    if ahead > 0:
        _report("blocked", f"{ahead} local commit(s) not on {upstream}; not updating automatically. "
                f"Resolve by hand (git status).", available_ref=remote_short)
        return 1

    code, dirty = _git("status", "--porcelain", "--untracked-files=no")
    if code == 0 and dirty.strip():
        files = ", ".join(line.strip().split(None, 1)[-1] for line in dirty.splitlines()[:5])
        _report("blocked", f"Local edits to tracked files ({files}); not updating automatically. "
                "Commit, discard (git checkout -- <file>), or move them to .env/config first.",
                available_ref=remote_short)
        return 1

    bad_ref = (settings.get("update_bad_ref") or "").strip()
    if bad_ref and remote_full.startswith(bad_ref) and not manual:
        _report("idle", f"Release {remote_short} failed health checks earlier and was rolled back. "
                "Waiting for a newer release, or click 'Check for updates now' to retry it.",
                available_ref=remote_short)
        return 0

    prev = _head(short=False)
    prev_short = prev[:7]
    summary = _subject(upstream)
    logger.info("Update available: %s -> %s (%d commit(s)) %s", prev_short, remote_short, behind, summary)
    _report("updating", f"Updating {prev_short} -> {remote_short}: {summary}", available_ref=remote_short)

    local = _load_state()
    local["in_progress"] = {"from": prev, "to": remote_full, "started_at": datetime.now(tz=timezone.utc).isoformat()}
    _save_state(local)

    code, out = _git("merge", "--ff-only", upstream)
    if code != 0:
        _finish_progress()
        _report("failed", f"git fast-forward failed: {out[:300]}", available_ref=remote_short)
        return 1

    # Build BEFORE touching running containers, so a broken build is free.
    code, out = _run([*_compose(), "build"], timeout=3600)
    if code != 0:
        _git("reset", "--hard", prev)
        _finish_progress()
        _report("failed", f"New release {remote_short} failed to build; stayed on {prev_short}. {out[-300:]}",
                available_ref=remote_short, bad_ref=remote_full)
        return 1

    code, out = _run([*_compose(), "up", "-d"], timeout=900)
    healthy = code == 0 and _wait_healthy(HEALTH_TIMEOUT_SECONDS)

    if healthy:
        _finish_progress()
        ref = _head()
        logger.info("Updated and healthy at %s.", ref)
        _report("idle", f"Updated to {ref}: {summary}", applied=True, available_ref="", bad_ref="")
        return 0

    why = f"compose up failed: {out[-200:]}" if code != 0 else f"API not healthy within {HEALTH_TIMEOUT_SECONDS}s"
    logger.error("New release unhealthy (%s); rolling back to %s", why, prev_short)
    _git("reset", "--hard", prev)
    ok, err = _rebuild()
    back = ok and _wait_healthy(HEALTH_TIMEOUT_SECONDS)
    _finish_progress()
    if back:
        _report("rolled_back", f"Release {remote_short} was unhealthy ({why}); rolled back to {prev_short}.",
                available_ref=remote_short, bad_ref=remote_full)
        return 1
    _report("failed", f"Release {remote_short} was unhealthy ({why}) AND rollback to {prev_short} did not "
            f"come up healthy ({err or 'health check failed'}). Needs hands-on attention.",
            available_ref=remote_short, bad_ref=remote_full)
    return 2


def _finish_progress() -> None:
    local = _load_state()
    local.pop("in_progress", None)
    _save_state(local)


def _recover_interrupted_update() -> None:
    """If the agent (or the whole box) died mid-update, the checkout may be on
    the new commit with a half-built stack. Log it and let the normal
    health-based logic decide on the next check; the remembered 'from'
    commit is reported so a human can see what happened."""
    local = _load_state()
    prog = local.get("in_progress")
    if not prog:
        return
    logger.warning("Found an interrupted update %s -> %s (started %s).",
                   prog.get("from", "")[:7], prog.get("to", "")[:7], prog.get("started_at"))
    if not _wait_healthy(60):
        logger.warning("Stack is not healthy after an interrupted update; rolling back to %s", prog["from"][:7])
        _git("reset", "--hard", prog["from"])
        _rebuild()
        _report("rolled_back", f"An update to {prog.get('to', '')[:7]} was interrupted and the stack "
                f"was unhealthy; rolled back to {prog['from'][:7]}.", bad_ref=prog.get("to", ""))
    else:
        _report("idle", f"Recovered after an interrupted update; running {_head()} and healthy.")
    _finish_progress()


# ── Entry points ─────────────────────────────────────────────────────────────

def once(force: bool, mode: str) -> int:
    lock = _Lock(LOCK_FILE)
    if not lock.acquire():
        logger.info("Another updater instance is running; exiting.")
        return 0
    try:
        _resend_unsent_report()
        try:
            settings = _api("GET", "/api/settings")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            if force:
                logger.warning("Local API unreachable (%s); --force continues without settings.", exc)
                settings = {}
            else:
                logger.error("Could not reach the local API at %s (is the stack up?): %s", API_URL, exc)
                return 1
        _heartbeat(mode)
        run_now, manual, reason = _decide(settings, force)
        if not run_now:
            logger.info("No check: %s", reason)
            return 0
        return run_check(manual, reason, settings)
    finally:
        lock.release()


def daemon() -> int:
    logger.info("Update agent %s starting (repo %s, API %s, poll %ss)", AGENT_VERSION, REPO_PATH, API_URL, POLL_SECONDS)
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    _recover_interrupted_update()
    api_down_logged = False
    while True:
        try:
            settings = _api("GET", "/api/settings")
            if api_down_logged:
                logger.info("Local API reachable again.")
                api_down_logged = False
            _resend_unsent_report()
            _heartbeat("daemon")
            run_now, manual, reason = _decide(settings, force=False)
            if run_now:
                lock = _Lock(LOCK_FILE)
                if lock.acquire():
                    try:
                        run_check(manual, reason, settings)
                    finally:
                        lock.release()
                        _cached_version(refresh=True)  # the checkout may have moved
        except (urllib.error.URLError, OSError, ValueError) as exc:
            if not api_down_logged:
                logger.warning("Local API unreachable (%s); will keep trying.", exc)
                api_down_logged = True
        except Exception:
            logger.exception("Unexpected error in the update loop; continuing.")
        time.sleep(POLL_SECONDS)


def main() -> int:
    p = argparse.ArgumentParser(description="TLS-Decoded update agent")
    p.add_argument("--daemon", action="store_true", help="run forever (service mode)")
    p.add_argument("--force", action="store_true", help="check and apply now, ignoring schedule and toggle")
    p.add_argument("--status", action="store_true", help="print the agent's local state file and exit")
    p.add_argument("--log-file", default=os.environ.get("UPDATER_LOG_FILE", ""),
                   help="also log to this file (rotating, 1MB x 3); needed under pythonw on Windows")
    args = p.parse_args()
    if args.log_file:
        from logging.handlers import RotatingFileHandler
        fh = RotatingFileHandler(args.log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] updater: %(message)s"))
        root = logging.getLogger()
        if sys.stderr is None:  # pythonw: no console, drop the stream handler
            for h in list(root.handlers):
                root.removeHandler(h)
        root.addHandler(fh)
    if args.status:
        print(json.dumps(_load_state(), indent=2))
        return 0
    if args.daemon:
        return daemon()
    return once(force=args.force, mode="oneshot")


if __name__ == "__main__":
    sys.exit(main())
