#!/usr/bin/env bash
# Install (or remove) the TLS-Decoded update agent as a systemd service.
#
#   sudo bash updater/install-agent.sh              install / reinstall, start now
#   sudo bash updater/install-agent.sh --uninstall  stop and remove
#   bash updater/install-agent.sh --status          show service status + recent log
#
# The agent runs as the user who owns this checkout (so files git pulls stay
# owned by that user), provided that user can run docker. Otherwise it runs
# as root. Re-running is safe.
set -euo pipefail

SERVICE=tls-decoded-updater
UNIT=/etc/systemd/system/${SERVICE}.service
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

case "${1:-}" in
  --status)
    systemctl status "$SERVICE" --no-pager || true
    echo
    journalctl -u "$SERVICE" -n 40 --no-pager || true
    exit 0 ;;
  --uninstall)
    [ "$(id -u)" -eq 0 ] || { echo "Run with sudo."; exit 1; }
    systemctl disable --now "$SERVICE" 2>/dev/null || true
    rm -f "$UNIT"
    systemctl daemon-reload
    echo "Removed $SERVICE."
    exit 0 ;;
esac

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo: sudo bash $0"; exit 1; }
command -v systemctl >/dev/null || { echo "systemd not found. Use cron instead, see updater/README.md."; exit 1; }

PY="$(command -v python3 || true)"
[ -n "$PY" ] || { echo "python3 not found. Install it (apt install python3) and re-run."; exit 1; }
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' \
  || { echo "python3 is older than 3.8."; exit 1; }
command -v git >/dev/null || { echo "git not found."; exit 1; }
command -v docker >/dev/null || { echo "docker not found."; exit 1; }

OWNER="$(stat -c %U "$REPO")"
RUN_AS=root
if [ "$OWNER" != root ] && id -nG "$OWNER" | tr ' ' '\n' | grep -qx docker; then
  RUN_AS="$OWNER"
elif [ "$OWNER" != root ]; then
  echo "Note: $OWNER is not in the 'docker' group, so the agent will run as root."
  echo "      (Fix with: sudo usermod -aG docker $OWNER, then re-run this script.)"
fi

API_PORT=8000
if [ -f "$REPO/.env" ]; then
  v="$(grep -E '^API_PORT=' "$REPO/.env" | tail -1 | cut -d= -f2- | tr -d '"'"'"' ' || true)"
  [ -n "$v" ] && API_PORT="$v"
fi

# Remove the old v1 hourly timer if someone set it up from the old README.
if systemctl list-unit-files 2>/dev/null | grep -q '^tls-decoded-updater.timer'; then
  systemctl disable --now tls-decoded-updater.timer || true
  rm -f /etc/systemd/system/tls-decoded-updater.timer
fi

cat > "$UNIT" <<UNITFILE
[Unit]
Description=TLS-Decoded software update agent
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
User=${RUN_AS}
WorkingDirectory=${REPO}
Environment=LOCAL_API_URL=http://localhost:${API_PORT}
Environment=REPO_PATH=${REPO}
Environment=PYTHONUNBUFFERED=1
ExecStart=${PY} ${REPO}/updater/check_for_updates.py --daemon
Restart=always
RestartSec=30
# A rebuild can take a while on a small box; don't let systemd kill it.
TimeoutStopSec=300

[Install]
WantedBy=multi-user.target
UNITFILE

systemctl daemon-reload
systemctl enable --now "$SERVICE"
systemctl restart "$SERVICE"
sleep 2
systemctl --no-pager --lines=0 status "$SERVICE" | head -5 || true

echo
echo "Installed $SERVICE (runs as $RUN_AS, repo $REPO, API port $API_PORT)."
echo "Logs:   journalctl -u $SERVICE -f"
echo "Status: bash $0 --status"
echo "If you previously added a cron entry for check_for_updates.py, remove it (crontab -e);"
echo "the lock file prevents double runs, but it's no longer needed."
