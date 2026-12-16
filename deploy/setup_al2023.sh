#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
SWAP_FILE="/swapfile"
TARGET_USER="${SUDO_USER:-ec2-user}"

echo "==> [1/6] Configuring 2GB swapfile (prevents Chromium OOM kills on small EC2 instances)..."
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

echo "==> [2/6] Installing git, nginx, docker, cronie, and Docker Compose plugin via dnf..."
sudo dnf update -y
sudo dnf install -y git nginx docker cronie

if ! docker compose version >/dev/null 2>&1; then
  if ! sudo dnf install -y docker-compose-plugin >/dev/null 2>&1; then
    echo "Installing official Docker Compose v2 CLI plugin into /usr/libexec/docker/cli-plugins..."
    sudo mkdir -p /usr/libexec/docker/cli-plugins
    ARCH="$(uname -m)"
    sudo curl -fsSL "https://github.com/docker/compose/releases/latest/download/docker-compose-linux-${ARCH}" \
      -o /usr/libexec/docker/cli-plugins/docker-compose
    sudo chmod +x /usr/libexec/docker/cli-plugins/docker-compose
  fi
fi

echo "==> [3/6] Enabling and starting docker, crond, and nginx services..."
sudo systemctl enable --now docker
sudo systemctl enable --now crond
sudo usermod -aG docker "$TARGET_USER" || true

echo "==> [4/6] Configuring Nginx reverse proxy in /etc/nginx/conf.d/lead-extractor.conf..."
sudo cp "${APP_DIR}/deploy/nginx-lead-extractor.conf" /etc/nginx/conf.d/lead-extractor.conf

# AL2023 ships a default port-80 server block inside /etc/nginx/nginx.conf that conflicts with conf.d/*.conf.
if sudo grep -qE '^\s*listen\s+80\b' /etc/nginx/nginx.conf; then
  sudo cp /etc/nginx/nginx.conf /etc/nginx/nginx.conf.bak
  sudo python3 - <<'PY'
from pathlib import Path

conf_path = Path("/etc/nginx/nginx.conf")
lines = conf_path.read_text(encoding="utf-8").splitlines(keepends=True)

out = []
in_server = False
brace_depth = 0
for line in lines:
    stripped = line.lstrip()
    if not in_server and stripped.startswith("server") and "{" in stripped:
        in_server = True
        brace_depth = line.count("{") - line.count("}")
        out.append("# [disabled by setup_al2023.sh] " + line)
        if brace_depth <= 0:
            in_server = False
        continue
    if in_server:
        brace_depth += line.count("{") - line.count("}")
        out.append("# [disabled by setup_al2023.sh] " + line)
        if brace_depth <= 0:
            in_server = False
        continue
    out.append(line)

conf_path.write_text("".join(out), encoding="utf-8")
PY
fi

sudo nginx -t
sudo systemctl enable --now nginx
sudo systemctl reload nginx

echo "==> [5/6] Preparing persistent SQLite file and runtime directories..."
touch "${APP_DIR}/leads_platform.db"
mkdir -p "${APP_DIR}/logs" "${APP_DIR}/exports"

echo "==> [6/6] Setting up weekly stale-lead refresh cron job (Sundays 02:00 UTC)..."
CRON_CMD="0 2 * * 0 cd ${APP_DIR} && docker compose exec -T lead-extractor python app/refresh_stale.py >> ${APP_DIR}/logs/cron_refresh.log 2>&1"
EXISTING_CRON="$(crontab -l 2>/dev/null || true)"
FILTERED_CRON="$(printf '%s\n' "$EXISTING_CRON" | grep -v "app/refresh_stale.py" || true)"
{
  if [ -n "$FILTERED_CRON" ]; then
    printf '%s\n' "$FILTERED_CRON"
  fi
  printf '%s\n' "$CRON_CMD"
} | crontab -

echo "Amazon Linux 2023 setup complete!"
echo "Next steps:"
echo "  1) Refresh group membership if needed: newgrp docker"
echo "  2) Start container: cd ${APP_DIR} && docker compose up -d --build"
echo "  3) Verify Nginx at: http://$(curl -s --max-time 3 http://169.254.169.254/latest/meta-data/public-ipv4 || echo 'localhost')/"
