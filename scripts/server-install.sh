#!/usr/bin/env bash
# Εγκατάσταση του TeachOS σε server Ubuntu (μία φορά, ως root).
# Χρήση:  bash teachos/scripts/server-install.sh <διεύθυνση> [πακέτο-μεταφοράς.teachos]
# π.χ.    bash teachos/scripts/server-install.sh my-teachos.duckdns.org /root/TeachOS-metafora.teachos
set -euo pipefail

DOMAIN="${1:?Δώσε τη διεύθυνση, π.χ. my-teachos.duckdns.org}"
BUNDLE="${2:-}"
SRC="$(cd "$(dirname "$0")/.." && pwd)"
APP=/opt/teachos
HOME_DIR=/var/lib/teachos
DATA="$HOME_DIR/data"

[ "$(id -u)" -eq 0 ] || { echo "Τρέξε το ως root."; exit 1; }
echo "==> 1/7 Πακέτα συστήματος"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q curl ca-certificates ufw unattended-upgrades rsync sqlite3 debian-keyring \
  debian-archive-keyring apt-transport-https gnupg
if ! apt-get install -y -q caddy; then
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key \
    | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt \
    -o /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -q && apt-get install -y -q caddy
fi

echo "==> 2/7 Μνήμη swap (ασφάλεια για τα 2 GB)"
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q /swapfile /etc/fstab || echo "/swapfile none swap sw 0 0" >> /etc/fstab
fi

echo "==> 3/7 Χρήστης και φάκελοι"
id teachos >/dev/null 2>&1 || useradd --system --home "$HOME_DIR" --create-home --shell /usr/sbin/nologin teachos
mkdir -p "$DATA" "$APP"
chown -R teachos:teachos "$HOME_DIR"
chmod 700 "$HOME_DIR"

echo "==> 4/7 Κώδικας και Python"
rsync -a --delete --exclude .venv --exclude __pycache__ "$SRC"/ "$APP"/
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh
export UV_PYTHON_INSTALL_DIR=/opt/uv-python
(cd "$APP" && uv sync --frozen --no-dev -q)
chown -R teachos:teachos "$APP" /opt/uv-python 2>/dev/null || chown -R teachos:teachos "$APP"

cat > /etc/teachos.env <<ENV
TEACHOS_DATA_DIR=$DATA
TEACHOS_HOST=127.0.0.1
TEACHOS_PORT=8000
TEACHOS_CONNECTOR_PORT=8001
TEACHOS_SERVER=1
PYTHON_KEYRING_BACKEND=app.core.filekeyring.FileKeyring
ENV
chmod 644 /etc/teachos.env
cat > /usr/local/bin/teachos <<'WRAP'
#!/bin/sh
# Εντολές του TeachOS ως χρήστης teachos, με τις ρυθμίσεις του server.
set -a; . /etc/teachos.env; set +a
cd /opt/teachos
exec runuser -u teachos -- env TEACHOS_DATA_DIR="$TEACHOS_DATA_DIR" TEACHOS_HOST="$TEACHOS_HOST" \
  TEACHOS_PORT="$TEACHOS_PORT" TEACHOS_CONNECTOR_PORT="$TEACHOS_CONNECTOR_PORT" \
  TEACHOS_SERVER=1 PYTHON_KEYRING_BACKEND="$PYTHON_KEYRING_BACKEND" HOME=/var/lib/teachos \
  /opt/teachos/.venv/bin/teachos "$@"
WRAP
chmod 755 /usr/local/bin/teachos

echo "==> 5/7 Δεδομένα"
if [ -n "$BUNDLE" ]; then
  install -o teachos -g teachos -m 600 "$BUNDLE" "$HOME_DIR/import.teachos"
  teachos import-bundle "$HOME_DIR/import.teachos" --domain "$DOMAIN" $( [ -f "$DATA/teachos.db" ] && echo --force )
  rm -f "$HOME_DIR/import.teachos"
else
  teachos migrate
fi

echo "==> 6/7 Υπηρεσία και HTTPS"
cat > /etc/systemd/system/teachos.service <<UNIT
[Unit]
Description=TeachOS
After=network-online.target
Wants=network-online.target

[Service]
User=teachos
Group=teachos
EnvironmentFile=/etc/teachos.env
Environment=HOME=$HOME_DIR
WorkingDirectory=$APP
ExecStart=$APP/.venv/bin/teachos run
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectSystem=full
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
cat > /etc/caddy/Caddyfile <<CADDY
$DOMAIN {
	encode gzip
	request_body {
		max_size 200MB
	}
	@claude path /mcp /mcp/* /.well-known/* /authorize /token /register /revoke /claude/* /d /d/*
	handle @claude {
		reverse_proxy 127.0.0.1:8001
	}
	handle {
		reverse_proxy 127.0.0.1:8000
	}
}
CADDY
systemctl daemon-reload
systemctl enable --now teachos
systemctl restart teachos
systemctl enable caddy >/dev/null
systemctl restart caddy

echo "==> 7/7 Τείχος προστασίας"
ufw allow OpenSSH >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
ufw --force enable >/dev/null

sleep 3
if systemctl is-active --quiet teachos; then
  echo
  echo "Έτοιμο. Άνοιξε: https://$DOMAIN"
  echo "(Η πρώτη φορά μπορεί να θέλει 1-2 λεπτά για το πιστοποιητικό HTTPS.)"
else
  echo "Το TeachOS δεν ξεκίνησε. Δες: journalctl -u teachos -n 50"
  exit 1
fi
