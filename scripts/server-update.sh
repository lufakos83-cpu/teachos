#!/usr/bin/env bash
# Ενημέρωση του TeachOS στον server με νέο zip (ως root).
# Χρήση:  bash /opt/teachos/scripts/server-update.sh /root/teachos-vimaNN.zip
set -euo pipefail
ZIP="${1:?Δώσε το zip της νέας έκδοσης}"
TMP="$(mktemp -d)"
python3 -m zipfile -e "$ZIP" "$TMP"
systemctl stop teachos
teachos backup || true
rsync -a --delete --exclude .venv --exclude __pycache__ "$TMP/teachos"/ /opt/teachos/
export UV_PYTHON_INSTALL_DIR=/opt/uv-python
(cd /opt/teachos && uv sync --frozen --no-dev -q)
chown -R teachos:teachos /opt/teachos
teachos migrate
systemctl start teachos
rm -rf "$TMP"
sleep 3
systemctl is-active --quiet teachos && echo "Η ενημέρωση ολοκληρώθηκε." \
  || { echo "Πρόβλημα. Δες: journalctl -u teachos -n 50"; exit 1; }
