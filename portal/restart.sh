#!/usr/bin/env bash
# Quick restart — use after uploading code changes.
# Preserves database, secret key, and SSL certs. Picks up portal.env changes.
# Only reinstalls Python deps and restarts the Flask app.

set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$APP_DIR/venv"

echo "=== Quick restart ==="

# The pinned packages (Pillow 13) need Python 3.11+; deploy.sh rebuilds an older venv
if ! "$VENV_DIR/bin/python" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    echo "The venv uses $("$VENV_DIR/bin/python" --version 2>&1), and Python 3.11+ is now needed." >&2
    echo "Run 'sudo bash deploy.sh' once to rebuild it (the database, keys and .env are kept)." >&2
    exit 1
fi

# Reinstall deps (in case requirements.txt changed)
echo "[1/2] Installing Python dependencies..."
"$VENV_DIR/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"

# Restart the Flask app
echo "[2/2] Restarting Flask app..."
sudo systemctl restart fabric-portal

sudo systemctl is-active --quiet fabric-portal && echo "  Flask app: running" || echo "  Flask app: FAILED"
echo "=== Done ==="
