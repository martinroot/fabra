"""
Переоценка и интерфейс уточнения (refresh).

Два механизма, замыкающих цикл «спросили → заказчик дал → поехали»:

1. note_from_exchange(external_id, биржа, новый_текст)
   watch-orders ловит новое сообщение в чате заказа (например, заказчик прислал
   SSH). Мы находим заказ по payload.external_id, ПРИОБЩАЕМ новый текст к
   описанию (это и есть «материал»), и перезапускаем заказ: шлюз заново
   оценивает полноту — если теперь go, движок исполняет; если всё ещё
   не хватает — повторный вопрос (до лимита), потом отказ.

2. send_waiting()
   Проходит по needinfo-заказам, у которых есть clarify_question и он ещё
   не отправлен, вызывает msg.ts (Workzilla-интерфейс) для отправки в чат
   заказчика; помечает отправленным. Запускается из воркера/по расписанию.
"""
from __future__ import annotations
import json
import engine as E
from runner import run_order, report_task


def _find_by_external(external_id: str, source: str = ''):
    """Ищет заказ по внешнему id биржи (в payload) + опционально по source."""
    c = E.db()
    rows = []
    with c.cursor() as cur:
        cur.execute("SELECT number,payload,status,agent_code,amount,source FROM orders WHERE payload IS NOT NULL")
        for r in cur.fetchall():
            p = r['payload']
            if isinstance(p, str):
                try:
                    p = json.loads(p)
                except Exception:
                    p = {}
            if not isinstance(p, dict):
                p = {}
            if p.get('external_id') == external_id and (not source or r['source'] == source):
                rows.append(r)
    c.close()
    return rows[0] if rows else None


def note_from_exchange(external_id: str, source: str, текст: str) -> dict:
    """Заказчик прислал данные в чат: приобщаем к заказу и перезапускаем."""
    заказ = _find_by_external(external_id, source)
    if not заказ:
        return {'ok': False, 'error': f'заказ по внешнему id {external_id} не найден'}

    number = заказ['number']
    d = E.order_dir(number)
    od = E.load_json(d / 'order.json', {})

    # приобщаем новый текст к описанию = материал для переоценки
    было = od.get('description') or ''
    od['description'] = (было + '\n[Уточнение от заказчика]\n' + текст)[:3000]
    E.save_json(d / 'order.json', od)
    E.log_line(d, type='clarify', status='answer-received', len=len(текст))

    # сброс статуса и clarify-поля: заказ снова проходит gate с новыми данными
    # (иначе run_order вернёт старый needinfo до переоценки)
    st0 = E.get_state(d)
    st0.pop('status', None)
    st0.pop('need_missing', None)
    st0.pop('clarify_question', None)
    st0.pop('clarify_style', None)
    st0.pop('clarify_sent', None)
    st0.pop('clarify_sent_at', None)
    E.save_state(d, {**st0, 'status': 'queued'})
    E.update_orders_status(number, 'queued')

    # снова прогоняем (шлюз пересчитает need-info/go)
    st = run_order(number)
    return {'ok': True, 'number': number, 'status': st.get('status'),
            'agent': od.get('slug', ''), 'progress': st.get('progress')}


def send_waiting():
    """Отправляет вопросы заказчикам через msg.ts для needinfo-заказов."""
    import subprocess, os, time
    c = E.db()
    with c.cursor() as cur:
        cur.execute("SELECT number,payload,source FROM orders WHERE status='needinfo'")
        rows = cur.fetchall()
    c.close()

    sent, skipped = 0, 0
    for r in rows:
        number = r['number']
        d = E.order_dir(number)
        st = E.load_json(d / 'state.json', {})
        вопрос = st.get('clarify_question') or ''
        external = ''
        p = r.get('payload')
        if isinstance(p, str):
            try:
                p = json.loads(p)
            except Exception:
                p = {}
        if isinstance(p, dict):
            external = p.get('external_id', '')
        if not вопрос or not external:
            skipped += 1
            continue
        if st.get('clarify_sent'):
            skipped += 1
            continue

        # ограничение попыток: исчерпали — отказ
        import clarify as C
        попытка = int(st.get('clarify_attempts') or 0)
        if not C.попытка(попытка):
            E.save_state(d, {**st, 'status': 'blocked', 'error': C.отказ('исчерпаны уточнения')})
            E.update_orders_status(number, 'needinfo')
            skipped += 1
            continue

        # пишем вопрос в файл (биржа читает из файла, а не argv — кириллица)
        tmp = d / 'clarify-msg.txt'
        tmp.write_text(вопрос, encoding='utf-8')
        try:
            subprocess.run(['bun', 'msg.ts', external, str(tmp)],
                           cwd=os.getenv('JOBLOCK_BROWSER_AUTOMATION_DIR', str(C.BASE)),
                           timeout=90, capture_output=True)
            st = {**st, 'clarify_sent': True, 'clarify_attempts': попытка + 1,
                  'clarify_sent_at': E.now()}
            E.save_state(d, st)
            sent += 1
        except Exception as ex:
            E.log_line(d, type='clarify', status='send-error', error=str(ex)[:200])
        time.sleep(2)
    return {'sent': sent, 'skipped': skipped}

if __name__ == '__main__':
    # Модуль описывает шаги обновления заказов, но запускать его было нечем.
    # Без этого needinfo-заказы копились с вопросом, которого никто не видел.
    import sys as _sys
    _what = (_sys.argv[1] if len(_sys.argv) > 1 else 'send_waiting').strip()
    if _what == 'send_waiting':
        try:
            print(send_waiting())
        except Exception as _e:
            # Таймер не должен падать из-за одного битого заказа.
            import traceback
            print('send_waiting упал: %s' % _e)
            traceback.print_exc()
    else:
        print('неизвестный шаг: ' + _what)
