# Fabra portal

Production backend portal and deployment scripts from `94.183.186.98` (`/var/www/fabra/`).

## Layout

- `portal/` — FastAPI portal modules (`srv/portal/*.py`, backups and caches excluded).
  - `app.py` — HTTP entrypoint (marketplace, account, wallet, agent chat, admin APIs).
  - `runner.py`, `worker.py` — agent execution pipeline.
  - `wallet.py`, `commerce.py`, `pricing.py` — billing and payments.
  - `config.py` — environment-driven configuration.
- `scripts/install/` — production install scripts, SQL schemas, migrations, nginx/systemd unit templates, smoke checks.
- `scripts/monitor/` — generation alert monitor.

## Configuration

All deployment-specific values come from environment variables (see `portal/config.py` and the scripts). Secrets are **not** stored in this repository. Set them in `/etc/fabra.env` on the server before running the portal.

Portal service: `fabra-portal.service` (uvicorn on `127.0.0.1:8702`, nginx proxies `/portal/`).

## Notes

- Front-end static files live under `/var/www/fabra/front/` and are intentionally not part of this backend snapshot.
- Prices are stored in RUB in the backend; the English UI displays USD at the configured rate.
- Before deploying changes, back up production files under `/var/backups/fabra/` and verify live with `curl`.
