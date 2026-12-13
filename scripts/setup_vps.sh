#!/usr/bin/env bash
# One-time setup on a fresh Ubuntu 22.04/24.04 VPS. Run as a sudo-capable user.
set -euo pipefail

echo "==> Installing Docker"
if ! command -v docker >/dev/null; then
  curl -fsSL https://get.docker.com | sudo sh
  sudo usermod -aG docker "$USER"
  echo "Docker installed. Log out and back in once (so 'docker' works without sudo), then re-run this script."
  exit 0
fi

echo "==> Firewall: allow SSH only (dashboard stays private behind an SSH tunnel)"
sudo apt-get install -y ufw >/dev/null
sudo ufw allow OpenSSH
sudo ufw --force enable

echo "==> Time sync (UTC clock matters for the daily cutoff)"
sudo timedatectl set-ntp true || true
timedatectl | grep -E "synchronized|Time zone" || true

if [ ! -f .env ]; then
  cp .env.example .env
  sed -i "s/^TB_DB_PASSWORD=.*/TB_DB_PASSWORD=$(openssl rand -hex 16)/" .env
  sed -i "s/^TB_DASHBOARD_PASSWORD=.*/TB_DASHBOARD_PASSWORD=$(openssl rand -hex 8)/" .env
  sed -i "s/^TB_BACKUP_PASSPHRASE=.*/TB_BACKUP_PASSPHRASE=$(openssl rand -hex 24)/" .env
  echo "==> Backup passphrase (store it somewhere safe, backups cannot be restored without it):"
  grep TB_BACKUP_PASSPHRASE .env
  echo "==> Created .env with random passwords. Dashboard password:"
  grep TB_DASHBOARD_PASSWORD .env
fi

echo "==> Building images and starting the database"
docker compose build
docker compose up -d db
docker compose run --rm cli migrate
echo "Done. Next: docker compose run --rm cli download --days 365"
