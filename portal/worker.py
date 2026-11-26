"""
Воркер-агента: один процесс = один агент.

Смысл: каждый агент живёт СВОИМ процессом с фильтром заказов (--agent <slug>)
и своим "лицом" (паспорт из agents). После каждого заказа (проход) процесс не
умирает — цикл возвращается к опросу своих заказов, то есть агент остаётся
"живым" и ждёт следующий. Если процесс всё же упал (краш/стоп) — его оживляет
systemd Restart=on-failure, а keeper следит, чтобы набор запущенных воркеров точно
совпадал с таблицей agents.

  python portal/worker.py --agent neuro-photo --poll 12   # живой воркер агента
  python portal/worker.py --agent slug --once             # один проход (тест)
  python portal/worker.py                                 # без фильтра = любой агент

Стратегия: машина слабая (4 vCPU), поэтому по одному заказу на процесс, но
экземпляров можно запускать сколько угодно — каждый живёт своим agent-фильтром.
Прогресс/статусы пишем в state.json + tasks портала.
"""
from __future__ import annotations
import sys, time, traceback
import engine as E
from runner import run_order, report_task

def _arg(name, default=None):
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default

POLL_S = float(_arg("--poll", "3.0"))
ONCE = "--once" in sys.argv
AGENT = _arg("--agent", "")          # пусто = любой агент
# статусы, которые воркер обязан попробовать исполнить повторно
# (needinfo/blocked не перезапускаем — они ждут человека/данные)
RETRY = ("new", "queued")


def claim_next():
    """Берёт один заказ на исполнение (свой фильтр по агенту). Возвращает number или None."""
    c = E.db()
    c.autocommit(False)
    try:
        with c.cursor() as cur:
            # `starting` is normally executed immediately by the websocket portal.
            # Recover it only if that direct execution did not start within 30 sec.
            if AGENT:
                cur.execute(
                    "SELECT number FROM orders "
                    "WHERE job=%s AND (status IN (%s,%s) OR "
                    "(status='starting' AND created < NOW() - INTERVAL 30 SECOND) OR "
                    "(status='running' AND created < NOW() - INTERVAL 30 MINUTE)) "
                    "ORDER BY id LIMIT 1 FOR UPDATE",
                    (AGENT, *RETRY))
            else:
                cur.execute(
                    "SELECT number FROM orders WHERE status IN (%s,%s) OR "
                    "(status='starting' AND created < NOW() - INTERVAL 30 SECOND) OR "
                    "(status='running' AND created < NOW() - INTERVAL 30 MINUTE) "
                    "ORDER BY id LIMIT 1 FOR UPDATE",
                    RETRY)
            row = cur.fetchone()
            if row:
                cur.execute("UPDATE orders SET status='queued' WHERE number=%s", (row["number"],))
            c.commit()
            return row["number"] if row else None
    finally:
        c.close()


def loop():
    checked = 0
    ident = "[agent=%s]" % (AGENT or "*")
    while True:
        try:
            number = claim_next()
            if number:
                print("[%s] %s взял %s" % (E.now(), ident, number), flush=True)
                run_order(number)
                # проход завершён — цикл возвращается, агент "живой", ждёт следующий заказ
            else:
                checked += 1
                if checked % max(1, int(600 / max(POLL_S, 0.001))) == 0:
                    print("[%s] %s свободен (проверок: %s)" % (E.now(), ident, checked), flush=True)
        except Exception as ex:
            print("[%s] %s сбой: %s\n%s" % (E.now(), ident, ex, traceback.format_exc()), flush=True)
            report_task("", "сбой %s: %s" % (ident, ex), "failed", 0, "")
        if ONCE:
            break
        time.sleep(POLL_S)


if __name__ == "__main__":
    print("[%s] воркер%s запущен, опрос раз в %.0fс" % (
        E.now(), " агента " + AGENT if AGENT else " (любой агент)", POLL_S), flush=True)
    loop()
