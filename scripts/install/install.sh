#!/usr/bin/env bash
set -Eeuo pipefail

BASE="${1:-/var/www/joblock-dev}"
DOMAIN="${2:-localhost}"
SRC="$(cd "$(dirname "$0")/.." && pwd)"
DB_NAME="${DB_NAME:-joblock_dev}"
DB_USER="${DB_USER:-joblock_dev}"
PORT="${JOBLOCK_PORT:-8701}"
HTTP_PORT="${JOBLOCK_HTTP_PORT:-8088}"
ENV_FILE="/etc/joblock-dev.env"

[[ $EUID -eq 0 ]] || { echo "Run as root: sudo bash install.sh ..."; exit 1; }
for cmd in python3 mysql nginx systemctl; do command -v "$cmd" >/dev/null || { echo "Missing dependency: $cmd"; exit 1; }; done
if ! command -v ffmpeg >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ffmpeg; else echo "NOTE: ffmpeg missing; video local tools will be unavailable"; fi
fi

PY="$(command -v python3)"
"$PY" - <<'PY'
import sys
assert sys.version_info >= (3,10), "Python 3.10+ required"
PY

echo "==> JobLock isolated: $BASE · nginx :$HTTP_PORT · app :$PORT"
install -d -o www-data -g www-data "$BASE" "$BASE/front/vendor/deep-chat" "$BASE/srv/portal" "$BASE/agents" "$BASE/install" "$BASE/data/works" "$BASE/data/agents" "$BASE/data/orders"
cp -a "$SRC/front/." "$BASE/front/"
cp -a "$SRC/front/vendor/deep-chat/deepChat.bundle.js" "$BASE/front/vendor/deep-chat/"
cp -a "$SRC/srv/portal/." "$BASE/srv/portal/"
cp -a "$SRC/agents/." "$BASE/agents/"
cp -a "$SRC/install/smoke.sh" "$BASE/install/smoke.sh"
cp -a "$SRC/README.md" "$BASE/README.md"
cp -a "$SRC/AUDIT.md" "$BASE/AUDIT.md"
# Runtime packages live under data so admin-created/edited agents survive source refreshes.
for src_agent in "$BASE"/agents/*; do
  [[ -d "$src_agent" ]] || continue
  slug="$(basename "$src_agent")"
  install -d "$BASE/data/agents/$slug"
  for f in agent.yaml AGENT.md pipeline.yaml io.yaml ui.yaml tools.yaml; do
    [[ ! -f "$src_agent/$f" ]] || [[ -f "$BASE/data/agents/$slug/$f" ]] || cp "$src_agent/$f" "$BASE/data/agents/$slug/$f"
  done
done

if [[ ! -x "$BASE/.venv/bin/python" ]]; then
  "$PY" -m venv "$BASE/.venv"
fi
"$BASE/.venv/bin/pip" install --disable-pip-version-check -q --upgrade pip
"$BASE/.venv/bin/pip" install --disable-pip-version-check -q 'fastapi>=0.116,<1' 'uvicorn>=0.30,<1' 'pymysql>=1.1,<2' 'httpx>=0.27,<1' 'PyYAML>=6,<7' 'python-multipart>=0.0.9,<1' 'openpyxl>=3.1,<4' 'python-pptx>=1.0,<2'

DB_PASSWORD="${DB_PASSWORD:-}"
if [[ -z "$DB_PASSWORD" && -f "$ENV_FILE" ]]; then
  DB_PASSWORD="$(sed -n 's/^JOBLOCK_DB_PASSWORD=//p' "$ENV_FILE" | head -1)"
fi
[[ -n "$DB_PASSWORD" ]] || DB_PASSWORD="$(python3 - <<'PY'
import secrets
print(secrets.token_hex(18))
PY
)"
ADMIN_TOKEN="${JOBLOCK_ADMIN_TOKEN:-}"
if [[ -z "$ADMIN_TOKEN" && -f "$ENV_FILE" ]]; then
  ADMIN_TOKEN="$(sed -n 's/^JOBLOCK_ADMIN_TOKEN=//p' "$ENV_FILE" | head -1)"
fi
[[ -n "$ADMIN_TOKEN" ]] || ADMIN_TOKEN="$(python3 - <<'PY'
import secrets
print(secrets.token_urlsafe(32))
PY
)"

mysql -u root <<SQL
CREATE DATABASE IF NOT EXISTS \`$DB_NAME\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER IF NOT EXISTS '$DB_USER'@'127.0.0.1' IDENTIFIED BY '$DB_PASSWORD';
ALTER USER '$DB_USER'@'127.0.0.1' IDENTIFIED BY '$DB_PASSWORD';
GRANT ALL PRIVILEGES ON \`$DB_NAME\`.* TO '$DB_USER'@'127.0.0.1';
FLUSH PRIVILEGES;
SQL
mysql -u root "$DB_NAME" < "$SRC/install/schema.sql"
mysql -u root "$DB_NAME" < "$SRC/install/agents.sql"

cat > "$ENV_FILE" <<EOF
JOBLOCK_BASE=$BASE
JOBLOCK_DATA=$BASE/data
JOBLOCK_PORT=$PORT
JOBLOCK_DB_HOST=127.0.0.1
JOBLOCK_DB_PORT=3306
JOBLOCK_DB_NAME=$DB_NAME
JOBLOCK_DB_USER=$DB_USER
JOBLOCK_DB_PASSWORD=$DB_PASSWORD
JOBLOCK_ADMIN_TOKEN=$ADMIN_TOKEN
JOBLOCK_DEFAULT_MODEL=deepseek/deepseek-v4-flash-0731
JOBLOCK_FACTORY_MODEL=${JOBLOCK_FACTORY_MODEL:-deepseek/deepseek-v4-flash-0731}
JOBLOCK_PROMO_TOKENS=26000
JOBLOCK_PROMO_SECONDS=900
JOBLOCK_PUBLIC_URL=${JOBLOCK_PUBLIC_URL:-https://fabra.live}
JOBLOCK_REQUIRE_PAYMENT=${JOBLOCK_REQUIRE_PAYMENT:-1}
JOBLOCK_RUB_PER_USD=${JOBLOCK_RUB_PER_USD:-86}
OPENROUTER_API_KEY=${OPENROUTER_API_KEY:-}
XAI_API_KEY=${XAI_API_KEY:-}
YOOKASSA_SHOP_ID=${YOOKASSA_SHOP_ID:-}
YOOKASSA_SECRET_KEY=${YOOKASSA_SECRET_KEY:-}
OPENROUTER_SITE_URL=${JOBLOCK_PUBLIC_URL:-https://fabra.live}
OPENROUTER_APP_NAME=Fabra
EOF
chown root:www-data "$ENV_FILE" && chmod 640 "$ENV_FILE"
chown -R root:root "$BASE"
chown -R www-data:www-data "$BASE/data"
chmod -R u=rwX,g=rX,o=rX "$BASE"
chmod -R u=rwX,g=rwX,o= "$BASE/data"

cat > /etc/nginx/sites-available/joblock-dev.conf <<EOF
server {
    listen $HTTP_PORT;
    server_name $DOMAIN;
    client_max_body_size 260m;

    add_header X-Content-Type-Options nosniff always;
    add_header Referrer-Policy no-referrer always;

    location = / { return 302 /marketplace.html; }
    location / {
        alias $BASE/front/;
        index marketplace.html;
    }
    location /portal/ {
        proxy_pass http://127.0.0.1:$PORT/;
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
    }
}
EOF
ln -sfn /etc/nginx/sites-available/joblock-dev.conf /etc/nginx/sites-enabled/joblock-dev.conf
nginx -t
systemctl reload nginx

for unit in joblock-dev-portal.service joblock-dev-agent@.service joblock-dev-keeper.service joblock-dev-keeper.timer; do
  sed "s|__BASE__|$BASE|g" "$SRC/install/systemd/$unit" > "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemctl enable --now joblock-dev-portal.service joblock-dev-keeper.timer
systemctl restart joblock-dev-portal.service
systemctl start joblock-dev-agent@text-copy.service
systemctl start joblock-dev-agent@linux-doctor.service || true
systemctl start joblock-dev-agent@video-creative.service || true

sleep 1
curl -fsS "http://127.0.0.1:$PORT/api/meta" >/dev/null || { journalctl -u joblock-dev-portal.service -n 80 --no-pager; exit 1; }

echo
printf 'READY\n  UI:    http://127.0.0.1:%s/marketplace.html\n  DB:    %s\n  ENV:   %s\n  ADMIN: %s\n' "$HTTP_PORT" "$DB_NAME" "$ENV_FILE" "$ADMIN_TOKEN"
if [[ -z "${OPENROUTER_API_KEY:-}" ]]; then
  echo "  NOTE: OPENROUTER_API_KEY is empty. Put it into $ENV_FILE and restart joblock-dev-portal + worker."
fi
