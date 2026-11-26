# OpenPay (dv-merchant) billing

Fabra can use OpenPay instead of YooKassa for wallet top-ups and service orders.

## Files and configuration

- Portal code: `portal/commerce.py` (`create_openpay_payment`, `openpay_webhook`) and `portal/app.py` (`POST /api/payments/openpay/webhook`).
- Store keys are **not** in git. On the server they live in `/etc/fabra/dv.env` (`root:www-data`, 0640) with:
  `DV_STORE_ID`, `DV_API_KEY`, `DV_CLIENT_KEY`, `DV_MERCHANT_API`.
- Provider switch in `/etc/fabra.env`:
  `JOBLOCK_PAYMENT_PROVIDER=openpay`, `JOBLOCK_PAYMENT_USD_RATE=80` (RUB → USD for OpenPay amounts).
- Store webhook URL: `https://fabra.live/api/dv_webhook.php`, proxied by nginx to the portal route above.
  The old route `https://fabra.live/portal/api/payments/openpay/webhook` also works.

## Safety behaviour

- Amount and `store_external_id` are always built server-side; browser input cannot change them.
- Webhook signature = HMAC-SHA256 of the raw compact-JSON body with `DV_CLIENT_KEY`, header `X-Signature`; invalid signatures get HTTP 403.
- Payloads with `sandbox: true` or `store_external_id` starting with `sandbox-` are ACKed but never written to `payments`, `orders` or `wallet_entries`.
- A paid webhook is idempotent: repeated delivery does not credit twice.

## Smoke test

Run from the Fabra server (`94.183.186.98`):

```bash
/var/www/fabra/.venv/bin/python tests/test_openpay_smoke.py
# PASS test_keys_present
# PASS test_unsigned_webhook_rejected
# PASS test_signed_sandbox_webhook_accepted

set -a; . /etc/fabra/dv.env; set +a
curl -s -X POST https://openpay.click/api/v1/onboard/sandbox/payment \
  -H 'Content-Type: application/json' \
  -d '{"name":"fabra","order_id":"smoke-1","amount":0.10}'
# {"ok":true,"sandbox":true,...,"pay_url":"https://openpay.click/pay/wallet/..."}

curl -s -X POST https://openpay.click/api/v1/onboard/sandbox/webhook \
  -H 'Content-Type: application/json' \
  -d '{"name":"fabra","order_id":"smoke-1","amount":0.10}'
# {"ok":true,"sandbox":true,"webhook_status":200,"response":"OK","order_id":"sandbox-smoke-1"}
```

Verify no sandbox rows reached production DB:

```bash
cd /var/www/fabra/srv/portal
set -a; . /etc/fabra.env; set +a
/var/www/fabra/.venv/bin/python - <<'PY'
import pymysql, config
c = pymysql.connect(**dict(config.DB, cursorclass=pymysql.cursors.DictCursor), autocommit=True)
with c.cursor() as cur:
    for table, col in (("orders", "number"), ("payments", "order_number"),
                       ("wallet_entries", "entry_key")):
        cur.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE {col} LIKE %s", ("sandbox-%",))
        print(table, cur.fetchone()["n"])  # all 0
c.close()
PY
```

## Rollback

Remove/disable the two `JOBLOCK_*` lines in `/etc/fabra.env`, `systemctl restart fabra-portal`.
YooKassa remains configured and its webhook route stays available. Restore nginx config from
`/var/backups/fabra/fabra-nginx-pre-openpay-*.conf` if the webhook alias must be removed.
