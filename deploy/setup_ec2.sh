#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/home/ubuntu/b2b-lead-extractor"
SWAP_FILE="/swapfile"

echo "==> [1/4] Configuring 2GB swapfile (prevents Chromium OOM kills on small EC2 instances)..."
if [ ! -f "$SWAP_FILE" ]; then
  sudo fallocate -l 2G "$SWAP_FILE" || sudo dd if=/dev/zero of="$SWAP_FILE" bs=1M count=2048
  sudo chmod 600 "$SWAP_FILE"
  sudo mkswap "$SWAP_FILE"
  sudo swapon "$SWAP_FILE"
  if ! grep -q "^${SWAP_FILE} " /etc/fstab; then
    echo "${SWAP_FILE} none swap sw 0 0" | sudo tee -a /etc/fstab >/dev/null
  fi
  echo "Swapfile created and enabled."
else
  echo "Swapfile already exists; ensuring it is active."
  sudo swapon "$SWAP_FILE" || true
fi

echo "==> [2/4] Updating apt and installing Nginx + Python/SQLite prerequisites..."
sudo apt-get update -y
sudo apt-get install -y nginx python3-venv python3-pip sqlite3

echo "==> [3/4] Configuring Nginx reverse proxy..."
sudo cp "${APP_DIR}/deploy/nginx-lead-extractor.conf" /etc/nginx/sites-available/lead-extractor
sudo ln -sf /etc/nginx/sites-available/lead-extractor /etc/nginx/sites-enabled/lead-extractor
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t
sudo systemctl enable nginx
sudo systemctl restart nginx

echo "==> [4/4] Setting up weekly stale-lead refresh cron job (Sundays 02:00 UTC)..."
mkdir -p "${APP_DIR}/logs" "${APP_DIR}/exports"
PYTHON_BIN="${APP_DIR}/venv/bin/python"
if [ ! -x "$PYTHON_BIN" ]; then
  PYTHON_BIN="$(command -v python3)"
fi

CRON_CMD="0 2 * * 0 cd ${APP_DIR} && ${PYTHON_BIN} ${APP_DIR}/app/refresh_stale.py >> ${APP_DIR}/logs/cron_refresh.log 2>&1"
EXISTING_CRON="$(crontab -l 2>/dev/null || true)"
FILTERED_CRON="$(printf '%s\n' "$EXISTING_CRON" | grep -v "app/refresh_stale.py" || true)"
{
  if [ -n "$FILTERED_CRON" ]; then
    printf '%s\n' "$FILTERED_CRON"
  fi
  printf '%s\n' "$CRON_CMD"
} | crontab -

echo "Setup complete! Verify Nginx at http://$(curl -s ifconfig.me || echo 'localhost')/"
