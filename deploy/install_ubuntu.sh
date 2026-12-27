#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
APP_DIR="$(pwd)"

echo "=== RUET Meal Token Automation - Ubuntu Setup ==="
if command -v apt >/dev/null 2>&1; then
    sudo apt update
    sudo apt install -y python3-venv python3-pip
fi

if [ ! -d ".venv" ]; then
    python3 -m venv .venv
fi

.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements-server.txt
.venv/bin/playwright install --with-deps chromium

if [ ! -f ".env" ]; then
    cp deploy/.env.example .env
    chmod 600 .env
    echo "Created .env from deploy/.env.example (chmod 600)."
fi

echo ""
echo "Setup complete in: ${APP_DIR}"
echo "Next steps:"
echo "  1. nano .env   (wrap passwords with special characters in single quotes '...')"
echo "  2. set -a; source .env; set +a"
echo "  3. .venv/bin/python server_main.py --check-env"
echo "  4. .venv/bin/python server_main.py --send-test"
echo "  5. .venv/bin/python server_main.py --dry-run"
echo "  6. If the app lives at /opt/meal_token_automation:"
echo "     sudo cp deploy/meal-token-bot.service /etc/systemd/system/"
echo "     sudo systemctl daemon-reload && sudo systemctl enable --now meal-token-bot"
