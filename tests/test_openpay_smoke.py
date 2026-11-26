"""End-to-end OpenPay smoke checks. Run on the Fabra server with its venv."""
import hashlib, hmac, json, urllib.error, urllib.request

BASE = "https://fabra.live/portal/api/payments/openpay/webhook"
DV_ENV = "/etc/fabra/dv.env"


def dv_conf():
    vals = {}
    with open(DV_ENV, encoding="utf-8") as f:
        for line in f:
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.strip().split("=", 1)
                vals[k] = v.strip().strip("\"'")
    return vals


def post(payload, signature=None):
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["X-Signature"] = signature
    req = urllib.request.Request(BASE, data=raw, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_keys_present():
    conf = dv_conf()
    assert all(conf.get(k) for k in ("DV_API_KEY", "DV_CLIENT_KEY", "DV_STORE_ID"))


def test_unsigned_webhook_rejected():
    status, body = post({"type": "PaymentReceived", "status": "paid",
                         "store_external_id": "sandbox-smoke-1", "amount": 0.1})
    assert status == 403, (status, body)
    assert "signature verification failed" in body


def test_signed_sandbox_webhook_accepted():
    payload = {"type": "PaymentReceived", "status": "paid", "sandbox": True,
               "store_external_id": "sandbox-smoke-1", "amount": 0.1}
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    sig = hmac.new(dv_conf()["DV_CLIENT_KEY"].encode(), raw, hashlib.sha256).hexdigest()
    status, body = post(payload, sig)
    assert (status, body) == (200, "OK"), (status, body)


if __name__ == "__main__":
    for fn in (test_keys_present, test_unsigned_webhook_rejected,
               test_signed_sandbox_webhook_accepted):
        fn()
        print("PASS", fn.__name__)
