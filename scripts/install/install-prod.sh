#!/usr/bin/env bash
set -Eeuo pipefail
export DB_NAME="${DB_NAME:-fabra}"
export DB_USER="${DB_USER:-fabra}"
export JOBLOCK_PUBLIC_URL="${JOBLOCK_PUBLIC_URL:-https://fabra.live}"
export JOBLOCK_REQUIRE_PAYMENT="${JOBLOCK_REQUIRE_PAYMENT:-1}"
DIR="$(cd "$(dirname "$0")" && pwd)"
exec bash "$DIR/install.sh" "${1:-/var/www/fabra}" "${2:-fabra.live}"
