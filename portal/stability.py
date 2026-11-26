"""
Оценка стабильности агента.

Идея пользователя: агент не просто «готов» — он доказывает стабильность на
реальных заказах. Каждый прогон (done/failed/need-info/blocked) меняет score.
Score решает, где агент сейчас:
  probe    — меньше PROBE_N заказов, ещё учится, план строится под задачу
  learning — есть провалы, стабильность < порога, следим за самокоррекцией
  stable   — доля успеха высока и провалы самокорректируются

Стабильность читается из orders_ok/orders_fail/orders_need (счётчики, которые
обновляет runner) + lessons (уроки, которые накапливает цикл улучшения).
"""
from __future__ import annotations
import json
import engine as E

# минимально-нормальное соотношение успеха среди завершённых заказов
SUCCESS_OK = 0.6
# сколько последних заказов должны показывать самокоррекцию для 'stable'
LEARN_N = 5


def fetch_stats(code: str) -> dict:
    c = E.db()
    with c.cursor() as cur:
        cur.execute("""SELECT orders_ok,orders_fail,orders_need,run_count,lessons,pipeline_v
                       FROM agents WHERE code=%s LIMIT 1""", (code,))
        r = cur.fetchone()
    c.close()
    if not r:
        return {}
    return r


def level_from_stats(stats: dict | None) -> str:
    """Compute stability from an already-loaded agent row without another DB query."""
    stats = stats or {}
    run_count = int(stats.get('run_count') or 0)
    if run_count < E.PROBE_N:
        return 'probe'
    ok = int(stats.get('orders_ok') or 0)
    fail = int(stats.get('orders_fail') or 0)
    total = ok + fail
    if total == 0:
        return 'probe'
    return 'stable' if ok / total >= SUCCESS_OK else 'learning'


def level(code: str) -> str:
    """Текущий уровень агента: probe / learning / stable."""
    return level_from_stats(fetch_stats(code))


def score(code: str) -> float:
    """0..1 — грубая оценка надёжности по фактам прогонов."""
    s = fetch_stats(code)
    ok = int(s.get('orders_ok') or 0)
    fail = int(s.get('orders_fail') or 0)
    need = int(s.get('orders_need') or 0)
    total = ok + fail + need
    if total == 0:
        return 0.0
    # need-info/blocked — не провал, а корректный отказ (агент ловит фактор):
    # это плюс, а не минус. Считаем «успех + корректный отказ» к «реальным попыткам».
    well = ok + need
    raw = well / total
    # штраф за провалы, если они не самокорректировались (см. lessons)
    lessons = _lessons(s.get('lessons'))
    penalty = 0.15 * min(len([l for l in lessons if l.get('type') == 'fail']), 5)
    return round(max(0.0, min(1.0, raw - penalty)), 3)


def _lessons(raw):
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw:
        try:
            return json.loads(raw)
        except Exception:
            return []
    return []


def record(code, kind: str, note: str = ''):
    """Накапливаем урок после заказа (цикл улучшения). kind: ok/fail/need."""
    s = fetch_stats(code)
    lessons = _lessons(s.get('lessons'))
    lessons.append({'type': kind, 'note': note[:500], 'ts': E.now()})
    lessons = lessons[-40:]
    c = E.db()
    with c.cursor() as cur:
        cur.execute("UPDATE agents SET lessons=%s WHERE code=%s",
                    (json.dumps(lessons, ensure_ascii=False), code))
        c.commit()
    c.close()