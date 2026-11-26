#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fabra gen-errors alert (watchdog).
Detects generation failures: job.failed events, failed/payment_failed orders,
portal 5xx/traceback/provider-error log lines since the last check.
Prints NOTHING when clean (cron no_agent watchdog: empty stdout = no message).
State/dedupe: /var/www/fabra/monitor/.gen_alert_state.json
"""
import json, os, subprocess, sys, time

STATE = "/var/www/fabra/monitor/.gen_alert_state.json"
WINDOW_MIN = 10          # log scan / payment_failed window, minutes
MAX_LINES = 12           # log lines per alert
ENV_SRC = "set -a; . /etc/fabra.env; set +a; "

def sh(cmd, timeout=25):
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        out = (p.stdout or "").strip()
        err = (p.stderr or "").strip()
        if p.returncode != 0:
            return f"CMD_ERR({p.returncode}): {err[:400] or out[:200]}"
        return out
    except Exception as e:
        return f"CMD_EXC: {e}"

def db(q):
    # SQL via stdin file: single quotes inside the query must not break bash quoting
    qf = f"/tmp/fabra_alert_q_{os.getpid()}.sql"
    try:
        with open(qf, "w") as f:
            f.write(q)
        return sh(f"sudo bash -c '{ENV_SRC} mysql -h\"$JOBLOCK_DB_HOST\" -P\"$JOBLOCK_DB_PORT\" "
                  f"-u\"$JOBLOCK_DB_USER\" -p\"$JOBLOCK_DB_PASSWORD\" \"$JOBLOCK_DB_NAME\" < {qf}' 2>&1 | grep -v Warning || true")
    finally:
        try:
            os.unlink(qf)
        except OSError:
            pass

def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except Exception:
        return {}

def save_state(s):
    try:
        with open(STATE, "w") as f:
            json.dump(s, f)
    except Exception as e:
        print(f"⚠️ Не сохранил state: {e}")

def main():
    minutes = WINDOW_MIN
    if sys.argv[1:] and sys.argv[1] == "--test":
        # format probe: prints a sample alert, no DB/state access
        print("🚨 [ТЕСТ] Формат алерта генерации fabra.live")
        print("• № BAL-xxxxxxxx · music-vocal · 19 ₽ · job.failed · ошибка провайдера (пример)")
        print("• № DC-xxxxxxxx · seo-site-text · 12 ₽ · payment_failed (пример)")
        return 0
    if sys.argv[1:]:
        try:
            minutes = max(1, min(int(sys.argv[1]), 240))
        except ValueError:
            pass

    state = load_state()
    last_event_id = int(state.get("last_event_id", 0))
    seen_orders = set(state.get("seen_orders", []))
    out = []
    first_run = "last_event_id" not in state
    if first_run:
        # baseline: remember current max job_events id, do not replay history
        rmax = db("SELECT COALESCE(MAX(id),0) FROM job_events")
        try:
            last_event_id = int(rmax.splitlines()[-1].split("\t")[0])
        except Exception:
            print(f"⚠️ Мониторинг fabra: не могу вычислить baseline: {rmax[:200]}")
            return 1

    # --- A: new job.failed events (primary, incremental by id) ---
    qa = ("SELECT je.id, je.order_number, o.job, o.amount, je.label, "
          "SUBSTRING(COALESCE(je.data_json,''),1,220) FROM job_events je "
          "LEFT JOIN orders o ON o.number=je.order_number "
          f"WHERE je.event_type='job.failed' AND je.id>{last_event_id} ORDER BY je.id LIMIT 25")
    ra = db(qa)
    if ra.startswith(("CMD_ERR", "CMD_EXC")):
        print(f"⚠️ Мониторинг fabra: ошибка доступа к БД: {ra[:300]}")
        return 1
    max_event = last_event_id
    for ln in ra.splitlines()[1:]:
        cols = [c.strip() for c in ln.split("\t")]
        if len(cols) < 5:
            continue
        try:
            eid = int(cols[0])
        except ValueError:
            continue
        max_event = max(max_event, eid)
        num, job, amount, label, errdata = cols[1], cols[2], cols[3], cols[4], (cols[5] if len(cols) > 5 else "")
        if not num or num.upper().startswith("TEST"):
            continue
        out.append(f"• № {num} · {job or '?'} · {amount} ₽ · {label or 'job.failed'} · {errdata[:180]}")

    # --- B: failed/payment_failed orders, window scan (net for rows w/o events) ---
    qb = (f"SELECT number,job,amount,status,created FROM orders WHERE "
          f"status IN ('payment_failed','failed') AND created>=NOW()-INTERVAL {minutes} MINUTE "
          "ORDER BY id DESC LIMIT 10")
    rb = db(qb)
    if not rb.startswith(("CMD_ERR", "CMD_EXC")) and len(rb) > 5:
        for ln in rb.splitlines()[1:]:
            cols = [c.strip() for c in ln.split("\t")]
            if len(cols) < 5 or not cols[0]:
                continue
            num = cols[0]
            if num in seen_orders or any(num in x for x in out):
                continue
            seen_orders.add(num)
            out.append(f"• № {num} · {cols[1]} · {cols[2]} ₽ · {cols[3]} · {cols[4]}")

    # --- C: portal log evidence (volume/secondary) ---
    lg = sh(f"sudo journalctl -u fabra-portal.service --since '{minutes} minutes ago' --no-pager 2>/dev/null "
            "| grep -E 'Traceback|CRITICAL|ERROR:| 500 | 502 | 503 |zdr-violation|insufficient.*balance|"
            "model.*not found|fal.*(402|insufficient)' | tail -n %d" % (MAX_LINES * 2))
    if lg and not lg.startswith(("CMD_ERR", "CMD_EXC", "")):
        log_lines = [l for l in lg.splitlines() if l.strip()][-MAX_LINES:]
        for l in log_lines:
            # trim long lines
            l = l[:240]
            if "ERROR" in l or "Traceback" in l or "CRITICAL" in l or any(k in l for k in ("500", "502", "503", "zdr", "insufficient", "not found", "Traceback")):
                out.append(f"   log: {l}")

    if out:
        header = f"🚨 Fabra: ошибки генерации за последние {minutes} мин"
        print(header)
        print("\n".join(out[:25]))
        print("Локаль: fabra.live · полный контекст — journalctl/БД")

    state["last_event_id"] = max_event
    save_state({"last_event_id": max_event, "seen_orders": list(seen_orders)[-200:]})
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"⚠️ Мониторинг fabra упал: {e}")
        sys.exit(1)
