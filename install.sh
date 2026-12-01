#!/usr/bin/env bash
# Install Roster Headshots as a systemd service on Ubuntu (22.04 / 24.04).
#
#   sudo ./install.sh                 # install or upgrade
#   sudo ./install.sh --with-browser  # also install headless Chromium for JavaScript-only roster sites
#   sudo PORT=9000 ./install.sh       # choose a different port (default 8080)
#
set -euo pipefail

APP_DIR=/opt/roster-headshots
DATA_DIR=/var/lib/roster-headshots
ENV_FILE=/etc/roster-headshots.env
SERVICE=roster-headshots
APP_USER=headshots
PORT="${PORT:-8080}"
WITH_BROWSER=0
for a in "$@"; do
  case "$a" in
    --with-browser) WITH_BROWSER=1 ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "Unknown option: $a"; exit 1 ;;
  esac
done

if [[ $EUID -ne 0 ]]; then echo "Run with sudo: sudo $0 $*"; exit 1; fi
SRC="$(cd "$(dirname "$0")" && pwd)"

echo "==> Installing system packages"
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 python3-venv python3-pip rsync >/dev/null

echo "==> Creating service user and folders"
id -u "$APP_USER" >/dev/null 2>&1 || useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$APP_USER"
mkdir -p "$APP_DIR" "$DATA_DIR/models" "$DATA_DIR/jobs"
rsync -a --delete --exclude data --exclude .venv --exclude browsers --exclude '__pycache__' "$SRC/" "$APP_DIR/"
chown -R "$APP_USER:$APP_USER" "$DATA_DIR"

echo "==> Creating Python environment (this takes a few minutes the first time)"
[[ -d "$APP_DIR/.venv" ]] || python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip wheel
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

if [[ $WITH_BROWSER -eq 1 ]]; then
  echo "==> Installing headless Chromium (for JavaScript-only roster pages)"
  "$APP_DIR/.venv/bin/pip" install -q playwright
  PLAYWRIGHT_BROWSERS_PATH="$APP_DIR/browsers" "$APP_DIR/.venv/bin/python" -m playwright install --with-deps chromium
  chmod -R a+rX "$APP_DIR/browsers"
fi

if [[ ! -f "$ENV_FILE" ]]; then
  echo "==> Writing settings to $ENV_FILE"
  cat > "$ENV_FILE" <<EOF
# Roster Headshots settings. After editing: sudo systemctl restart $SERVICE
HEADSHOTS_DATA_DIR=$DATA_DIR
U2NET_HOME=$DATA_DIR/models
PLAYWRIGHT_BROWSERS_PATH=$APP_DIR/browsers
PORT=$PORT

# Default long-edge size (px) shown in the app
HEADSHOTS_DEFAULT_MAX_EDGE=800

# Default model: birefnet-portrait (best), isnet-general-use (quicker), u2net_human_seg (fastest)
HEADSHOTS_DEFAULT_MODEL=birefnet-portrait

# Require a login (leave HEADSHOTS_PASSWORD empty for no login)
HEADSHOTS_USER=admin
HEADSHOTS_PASSWORD=

# Delete finished rosters after this many days (0 = keep forever)
HEADSHOTS_KEEP_DAYS=30

# auto = use the headless browser only when a page has no players without it
HEADSHOTS_RENDER_JS=auto

# Allow roster/image URLs on private network addresses (192.168.x.x etc.)
HEADSHOTS_ALLOW_PRIVATE=0
EOF
  chmod 640 "$ENV_FILE"; chgrp "$APP_USER" "$ENV_FILE"
else
  echo "==> Keeping existing settings in $ENV_FILE"
fi

set -a; . "$ENV_FILE"; set +a
echo "==> Downloading the ${HEADSHOTS_DEFAULT_MODEL} background-removal model"
sudo -u "$APP_USER" env U2NET_HOME="$U2NET_HOME" "$APP_DIR/.venv/bin/python" -c \
  "from rembg import new_session; new_session('${HEADSHOTS_DEFAULT_MODEL}'); print('   model ready')"

echo "==> Installing systemd service"
cat > /etc/systemd/system/$SERVICE.service <<EOF
[Unit]
Description=Roster Headshots web app
After=network-online.target
Wants=network-online.target

[Service]
User=$APP_USER
Group=$APP_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
# One worker process (it owns the job queue); threads serve the web page while images process.
ExecStart=$APP_DIR/.venv/bin/gunicorn -w 1 --threads 8 --timeout 300 -b 0.0.0.0:\${PORT} wsgi:app
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
ProtectSystem=full
PrivateTmp=true
ReadWritePaths=$DATA_DIR

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now $SERVICE >/dev/null
systemctl restart $SERVICE
sleep 2

IP=$(hostname -I 2>/dev/null | awk '{print $1}')
if systemctl is-active --quiet $SERVICE; then
  echo
  echo "Roster Headshots is running:  http://${IP:-localhost}:${PORT}"
  echo "Settings: $ENV_FILE    Logs: journalctl -u $SERVICE -f"
  if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
    echo "Firewall is on. To allow other computers: sudo ufw allow ${PORT}/tcp"
  fi
else
  echo "The service didn't start. See: journalctl -u $SERVICE -n 50"; exit 1
fi
