#!/usr/bin/env bash
set -Eeuo pipefail
BASE="${1:-/var/www/joblock-dev}"
PORT="${JOBLOCK_HTTP_PORT:-8088}"
ENV_FILE="/etc/joblock-dev.env"
[[ -f "$ENV_FILE" ]] && set -a && source "$ENV_FILE" && set +a

APP_PORT="${JOBLOCK_PORT:-8701}"

echo '[1/8] python syntax'
"$BASE/.venv/bin/python" -m py_compile "$BASE"/srv/portal/*.py

echo '[2/8] portal service'
systemctl is-active --quiet joblock-dev-portal.service

echo '[3/8] worker service'
systemctl is-active --quiet joblock-dev-agent@text-copy.service

echo '[4/8] meta API'
curl -fsS "http://127.0.0.1:$APP_PORT/api/meta" | grep -q 'promo_tokens'

echo '[5/8] frontend + Agent Factory UI'
curl -fsS "http://127.0.0.1:$PORT/text-copy.html" | grep -q 'Agent Factory'

echo '[6/8] database seed'
MYSQL_PWD="$JOBLOCK_DB_PASSWORD" mysql -h "$JOBLOCK_DB_HOST" -P "$JOBLOCK_DB_PORT" -u "$JOBLOCK_DB_USER" "$JOBLOCK_DB_NAME" -Nse "SELECT slug FROM agents WHERE slug='text-copy'" | grep -qx text-copy

echo '[7/8] public agent metadata'
curl -fsS "http://127.0.0.1:$APP_PORT/api/agent/text-copy/public" | grep -q 'text-copy'

echo '[8/8] admin library auth'
curl -fsS -H "X-JobLock-Admin: $JOBLOCK_ADMIN_TOKEN" "http://127.0.0.1:$APP_PORT/api/admin/agents" | grep -q 'agents'

echo '[9/11] workspace core frontend'
test -f "$BASE/front/marketplace.html"
test -f "$BASE/front/agent.html"

echo '[10/11] marketplace + tools API'
curl -fsS "http://127.0.0.1:$APP_PORT/api/marketplace" | grep -q 'agents'
curl -fsS "http://127.0.0.1:$APP_PORT/api/tools" | grep -q 'ssh.exec_write'

echo '[11/11] second agent seed'
MYSQL_PWD="$JOBLOCK_DB_PASSWORD" mysql -h "$JOBLOCK_DB_HOST" -P "$JOBLOCK_DB_PORT" -u "$JOBLOCK_DB_USER" "$JOBLOCK_DB_NAME" -Nse "SELECT slug FROM agents WHERE slug='linux-doctor'" | grep -qx linux-doctor

echo 'SMOKE OK' 

# Marketplace MVP3 static surfaces
for f in marketplace.html landing.html agent.html admin.html; do
  test -f "$BASE/front/$f" || { echo "MISSING front/$f"; exit 1; }
done

# MVP5 Tool Composer checks
test -f "$BASE/agents/video-creative/agent.yaml" || { echo "missing video-creative package"; exit 1; }
test -f "$BASE/srv/portal/tool_composer.py" || { echo "missing tool composer"; exit 1; }
curl -fsS "http://127.0.0.1:${JOBLOCK_PORT:-8701}/api/tools" | grep -q 'video.concat' || { echo "video tools missing"; exit 1; }

# MVP6 files
for f in "$BASE/srv/portal/production_lab.py" "$BASE/srv/portal/cover_studio.py" "$BASE/front/admin.html"; do
  [[ -f "$f" ]] || { echo "FAIL missing $f"; exit 1; }
done
echo "OK MVP6 Production Lab files"

# MVP7 battle catalog
for slug in photo-restore neuro-photo wb-model site-edits site-builder parser php-coder ai-voice video-creative text-copy linux-doctor; do
  test -f "$BASE/agents/$slug/agent.yaml" || { echo "missing V7 agent $slug"; exit 1; }
done
curl -fsS "http://127.0.0.1:${JOBLOCK_PORT:-8701}/api/tools" | grep -q 'image.edit' || { echo "image.edit missing"; exit 1; }
curl -fsS "http://127.0.0.1:${JOBLOCK_PORT:-8701}/api/tools" | grep -q 'web.extract_text' || { echo "web tools missing"; exit 1; }
curl -fsS "http://127.0.0.1:${JOBLOCK_PORT:-8701}/api/tools" | grep -q 'site.write_html' || { echo "site tools missing"; exit 1; }
echo "OK MVP7 battle catalog"

# V1.9 visual families + bounded chat layout
for slug in hair-style interior-design landscape-design marketplace-photo; do
  test -f "$BASE/agents/$slug/agent.yaml" || { echo "missing V1.9 agent $slug"; exit 1; }
done
grep -q 'position:absolute;z-index:3' "$BASE/front/assets/native-chat.css" || { echo "composer overlay missing"; exit 1; }
! grep -q 'scrollIntoView' "$BASE/front/assets/native-chat.js" || { echo "unsafe page scroll helper remains"; exit 1; }
curl -fsS "http://127.0.0.1:${JOBLOCK_PORT:-8701}/api/tools" | grep -q 'image.edit_batch' || { echo "image batch tool missing"; exit 1; }
echo "OK V1.9 agent families and chat layout"
