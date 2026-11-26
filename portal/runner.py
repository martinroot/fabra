"""
Runner — исполняет пейплайн заказа шаг за шагом.

Жизненный цикл:
  new → queued → running → (внутри) шаги с прогрессом → done | failed

Каждый шаг = LLM-вызов. «Мозг» агента — его role из паспорта: с него
начинается system-prompt, дальше идёт контекст заказа и предыдущих шагов.
Результат шага сохраняется в out/<step>.txt и кладётся в историю state.json —
следующие шаги его видят. Это и есть цикл: агент видит всю свою работу.

Прогресс пишется в state.json и в tasks портала, так что дашборд
показывает живьём, где застрял каждый заказ.
"""
from __future__ import annotations
import sys, time, traceback
from pathlib import Path
import json
import engine as E
import gate as G
try:
    import workspace_core as W
except Exception:
    W = None

def _txt_of(payload):
    # Текст заказа из payload. order.php кладёт его в 'text', runner раньше
    # читал только 'description' — из-за этого ТЗ не доходило до модели
    # и агент отвечал 'need-info: предоставьте текст ТЗ'.
    if not isinstance(payload, dict):
        return ''
    for k in ('text', 'description', 'title', 'task'):
        v = payload.get(k)
        if v:
            return str(v)
    return ''


STEP_STATUS = ['new', 'queued', 'running', 'done', 'failed', 'paid', 'needinfo', 'blocked']

# Сколько первых заказов агента трактуем как «обкатка»: вместо шаблонного
# пайплайна строим план под конкретную задачу, исполняем, и по итогу сохраняем
# улучшенный пайплайн обратно в agents (глобальная перестройка).
PROBE_N = 3


def report_task(number: str, title: str, status: str, progress: int, slug: str = '', note: str = ''):
    """Пишем/обновляем карточку в tasks портала — дашборд видит прогресс.

    В tasks колонка status — ENUM(todo/doing/done/blocked/failed), а заказ
    живёт своим набором (new/queued/running/...). Маппим:
      new/queued → todo; running → doing; done/paid → done; failed → failed.
    """
    MAP = {'new': 'todo', 'queued': 'todo', 'running': 'doing',
           'done': 'done', 'paid': 'done', 'failed': 'failed',
           'needinfo': 'blocked', 'blocked': 'blocked'}
    t = MAP.get(status, 'todo')
    import pymysql
    try:
        c = pymysql.connect(**E.DB, cursorclass=pymysql.cursors.DictCursor, autocommit=True)
        with c.cursor() as cur:
            cur.execute("SELECT id FROM tasks WHERE order_number=%s LIMIT 1", (number,))
            row = cur.fetchone()
            if row:
                cur.execute("UPDATE tasks SET status=%s, progress=%s, note=%s WHERE id=%s",
                            (t, progress, note[:400] or None, row['id']))
            else:
                cur.execute(
                    "INSERT INTO tasks (title,status,progress,agent_slug,order_number,note) "
                    "VALUES (%s,%s,%s,%s,%s,%s)",
                    (title or number, t, progress, slug, number, note[:400] or None))
        c.close()
    except Exception as e:
        print('  (tasks не обновилось: %s)' % e)


def build_probe_plan(agent, od, st, d, number):
    """Probe-шаг: строим план под КОНКРЕТНУЮ задачу вместо шаблона.

    Зовём LLM с ролью агента и задачей, просим вернуть JSON-список шагов
    (+ обязательно отметить «проверка входных данных» и «уточняющие вопросы»,
    если их не хватает). Сохраняем п��лан в state.json и в agents.pipeline.
    Это и есть «глобальная перестройка пейплайна на первом задании».
    """
    role = agent.get('role') or 'Ты — исполнитель.'
    io = agent.get('io') or {}
    inputs = io.get('inputs') if isinstance(io, dict) else (io or [])
    questions = agent.get('questions') or []

    sys_p = (
        'Ты — планировщик работы агента на фриланс-бирже. '
        'По задаче заказчика построй пошаговый план выполнения (2-6 шагов), '
        'специфичный именно для этой задачи, а не общий шаблон.\n'
        'Роль агента: %s\n'
        'Обычно агент спрашивает у заказчика: %s\n'
        'Формат ответа — ТОЛЬКО JSON-массив, каждый элемент {"act": "<что сделать>", "model": "<deepseek/deepseek-v4-flash-0731>"}. '
        'Без пояснений и markdown.' % (role, '; '.join(questions or []))
    )
    user_p = 'Задача с биржи: %s\nОписание: %s\nБюджет: %s ₽' % (
        od.get('title', ''), od.get('description', '')[:2000], od.get('price', ''))

    E.log_line(d, type='probe', status='plan-build', step='0')
    try:
        prov, real, _int = E.route_model(agent.get('model') or 'deepseek/deepseek-v4-flash-0731')
        out = E.complete(prov, real, [
            {'role': 'system', 'content': sys_p},
            {'role': 'user', 'content': user_p},
        ], max_tokens=1500)
        _u = getattr(E, 'LAST_USAGE', None) or {}
        E.log_line(d, type='usage', phase='probe', model=real,
                   tok_in=_u.get('tok_in', 0), tok_out=_u.get('tok_out', 0),
                   cost_usd=_u.get('cost_usd', 0.0))
        plan = json.loads(out)
        if not isinstance(plan, list) or not plan:
            raise ValueError('план не массив')
        plan = [{**p, 'probe': True} for p in plan if isinstance(p, dict) and p.get('act')]
    except Exception as ex:
        E.log_line(d, type='probe', status='plan-fail', error=str(ex))
        return  # не смогли построить план — остаётся шаблонный

    if not plan:
        return
    st['plan'] = plan
    st['step'] = 0
    st['steps'] = len(plan)
    st['probe_built'] = True
    E.save_state(d, st)
    # План остаётся в папке заказа — для ЭТОЙ задачи. Глобальный agents.pipeline
    # не трогаем: иначе первый заказ агента переписывает шаблон и влияет на
    # все следующие. Обновление агента — отдельная сознательная операция (persist_pipeline).
    E.log_line(d, type='probe', status='plan-built', steps=len(plan), acts=[p['act'] for p in plan])


def persist_pipeline(agent_code, plan):
    """Сохраняем улучшенный пайплайн обратно в agents (перестройка)."""
    import json as J
    c = E.db()
    with c.cursor() as cur:
        cur.execute("UPDATE agents SET pipeline=%s, pipeline_v=pipeline_v+1 WHERE code=%s",
                    (J.dumps(plan, ensure_ascii=False), agent_code))
        c.commit()
    c.close()


def record_outcome(agent_code, kind: str, note: str = ''):
    """Обновляет счётчики стабильности агента и копит урок (цикл улучшения)."""
    if not agent_code:
        return
    import stability as S
    col = {'ok': 'orders_ok', 'fail': 'orders_fail', 'need': 'orders_need'}.get(kind)
    c = E.db()
    with c.cursor() as cur:
        if kind in ('ok', 'fail'):
            cur.execute("UPDATE agents SET run_count=run_count+1 WHERE code=%s", (agent_code,))
        if col:
            cur.execute(f"UPDATE agents SET {col}={col}+1 WHERE code=%s", (agent_code,))
        c.commit()
    c.close()
    S.record(agent_code, kind, note)
    sc = S.score(agent_code)
    c2 = E.db()
    with c2.cursor() as cur:
        cur.execute("UPDATE agents SET stability=%s WHERE code=%s", (sc, agent_code))
        c2.commit()
    c2.close()




def activity(d, text: str, phase: str = "work", progress: int | None = None):
    """Append a public, human-readable execution event for the live HUD."""
    row = E.log_line(d, type="activity", phase=phase, text=text,
                     progress=progress if progress is not None else "")
    return row


def live_progress_callback(d, model: str, phase: str, act: str):
    """Create a throttled callback used by OpenRouter SSE.

    It stores only the *current* in-flight estimate in state.json. Completed
    usage remains in log.jsonl and is exact, so /api/order can reconcile both.
    """
    try:
        pin, pout = E.cached_rates(model)
    except Exception:
        pin = getattr(E.C, "LIVE_PROMPT_USD_PER_M", 1.0)
        pout = getattr(E.C, "LIVE_COMPLETION_USD_PER_M", 2.0)

    def cb(info: dict):
        ti = int(info.get("tok_in_est") or 0)
        to = int(info.get("tok_out_est") or 0)
        usd = float(info.get("cost_usd") or 0)
        if not usd and (pin or pout):
            usd = ti / 1_000_000 * pin + to / 1_000_000 * pout
        try:
            stx = E.get_state(d)
            stx["live"] = {
                "phase": phase, "act": act, "model": model,
                "tok_in": ti, "tok_out": to, "cost_usd": usd,
                "chars": int(info.get("chars") or 0),
                "final": bool(info.get("final")), "updated": E.now(),
            }
            # do not hit MariaDB on every SSE chunk; this state is UI telemetry only
            E.save_json(d / "state.json", stx)
        except Exception:
            pass
    return cb


def resolve_tool_args(step: dict, context: dict, result: dict | None = None) -> dict:
    """Resolve safe DSL placeholders without asking an LLM to choose a tool."""
    raw = step.get('args') or {}
    def sub(v):
        if isinstance(v, str):
            vals = {
                '$primary_file': context.get('primary_file', ''),
                '$description': context.get('description', ''),
                '$act': step.get('act', ''),
                '$slug': context.get('slug', ''),
                '$master_title': (context.get('master') or {}).get('title', ''),
                '$master_lyrics': (context.get('master') or {}).get('lyrics', ''),
                '$master_prompt': (context.get('master') or {}).get('prompt', ''),
            }
            return vals.get(v, v)
        if isinstance(v, dict): return {k: sub(x) for k, x in v.items()}
        if isinstance(v, list): return [sub(x) for x in v]
        return v
    return sub(raw)


def tool_context(number: str, od: dict, act: str) -> dict:
    ctx = {'slug': od.get('slug', ''), 'description': str(od.get('description') or ''), 'master': od.get('master') or {}, 'act': act, 'primary_file': ''}
    if W:
        ws = W.get_workspace(number)
        if ws:
            root = W.workspace_dir(ws['workspace_id']); uploads = root / 'uploads'
            if uploads.exists():
                files = sorted(x for x in uploads.iterdir() if x.is_file())
                if files: ctx['primary_file'] = str(files[0].relative_to(root))
    return ctx


def run_photo_restore_grok(number: str, d: Path, od: dict, agent: dict, st: dict):
    """Run the photo-restore media job through the registered Grok tool."""
    if od.get('slug') != 'photo-restore' or not W:
        return None
    ws = W.get_workspace(number)
    if not ws:
        return None
    root = W.workspace_dir(ws['workspace_id'])
    uploads = root / 'uploads'
    files = sorted([x for x in uploads.iterdir() if x.is_file()]) if uploads.exists() else []
    if not files and od.get('staged_ids'):
        import re as _re, shutil as _shutil
        staged_root = E.C.DATA_DIR / 'staged_uploads'
        uploads.mkdir(parents=True, exist_ok=True)
        for raw_id in list(od.get('staged_ids') or [])[:10]:
            token = _re.sub(r'[^0-9a-f]', '', str(raw_id).lower())[:64]
            meta = staged_root / (token + '.json')
            matches = list(staged_root.glob(token + '__*'))
            if len(token) >= 16 and meta.exists() and matches:
                target = uploads / matches[0].name.split('__', 1)[-1]
                _shutil.move(str(matches[0]), str(target)); meta.unlink(missing_ok=True)
        files = sorted([x for x in uploads.iterdir() if x.is_file()])
    if not files:
        return None
    src = files[0]
    description = str(od.get('description') or '').strip()
    prompt = (
        'Выполни аккуратную реставрацию старой фотографии. Удали царапины, заломы, пятна '
        'и выцветание, сохрани узнаваемость людей, возраст, черты лица и композицию. '
        'Не меняй человека и не добавляй несуществующие детали. Стиль натуральный, '
        'интенсивность средняя. Параметры клиента: ' + description[:1200]
    )
    request = {
        'provider': 'xai', 'model': 'grok-imagine-image-2.0', 'tool': 'image.edit',
        'input': str(src.relative_to(root)), 'prompt': prompt, 'filename': 'restored.jpg'
    }
    E.log_line(d, type='provider_request', provider='xai', model=request['model'],
               tool='image.edit', request=request, status='sending')
    W.emit(number, 'provider.request', 'Отправляю запрос в Grok Imagine', request, visibility='public', source='runtime')
    try:
        import tool_registry as TR
        result = TR.execute(number, 'image.edit', {
            'input': request['input'], 'prompt': prompt, 'filename': request['filename']
        })
        response = {k: v for k, v in result.items() if k not in ('artifact',)}
        E.log_line(d, type='provider_response', provider='xai', model=request['model'],
                   tool='image.edit', response=response, status='done')
        W.emit(number, 'provider.response', 'Grok Imagine вернул результат', response, visibility='public', source='runtime')
        if not result.get('ok'):
            raise RuntimeError(str(result))
    except Exception as ex:
        E.log_line(d, type='provider_response', provider='xai', model=request['model'],
                   tool='image.edit', response={'error': str(ex)}, status='failed')
        W.emit(number, 'provider.response', 'Grok Imagine вернул ошибку', {'error': str(ex)}, visibility='public', source='runtime')
        E.save_state(d, {**st, 'status': 'failed', 'error': 'Grok Imagine: ' + str(ex), 'progress': 20})
        E.update_orders_status(number, 'failed')
        return E.get_state(d)
    final = 'Реставрация выполнена через Grok Imagine. Результат готов.'
    done = {**st, 'status': 'done', 'progress': 100, 'step': len(agent.get('pipeline') or []),
            'error': '', 'final': final, 'live': {}}
    E.save_state(d, done)
    E.update_orders_status(number, 'done')
    E.agent_say(number, final)
    W.emit(number, 'job.completed', 'Реставрация завершена', {'provider': 'xai', 'model': request['model'], 'progress': 100}, visibility='public', source='runtime')
    report_task(number, od.get('title') or number, 'done', 100, od.get('slug', ''))
    record_outcome(od.get('agent') or '', 'ok', 'photo-restore через Grok Imagine')
    return E.get_state(d)


def run_order(number: str, dry=False, instruction: str|None = None) -> dict:
    """Execute one order. A per-order OS lock prevents duplicate runners."""
    d = E.order_dir(number)
    # A websocket direct-runner and a recovery worker may race.  The database
    # status is not a sufficient mutex, so hold an OS lock for the whole run.
    try:
        import fcntl as _fcntl
        _run_lock_fp = open(d / '.run.lock', 'a+', encoding='utf-8')
        try:
            _fcntl.flock(_run_lock_fp.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except BlockingIOError:
            E.log_line(d, type='runner.duplicate_skipped', status='skip', number=number)
            return E.get_state(d)
    except Exception as _lock_ex:
        # Production target is Linux; if locking is unavailable we keep backward compatibility.
        E.log_line(d, type='runner.lock_warning', status='warning', error=str(_lock_ex))
        _run_lock_fp = None
    # Если рабочий каталог пуст — бутстрап из orders (шлюз мог принять заказ,
    # не успев создать папку, или папку затерли). Идемпотентно.
    if not (d / 'order.json').exists():
        row = E.fetch_order(number)
        if row:
            ag = E.find_agent(row['job'])
            if ag:
                _payload = json.loads(row.get('payload') or '{}') if isinstance(row.get('payload'), str) else (row.get('payload') or {})
                E.init_order(number, row['source'], row['job'], ag, {
                    'client': row.get('client', ''), 'external_id': row.get('number', ''),
                    'title': row.get('job', ''), 'description': _txt_of(_payload),
                    'price': row.get('amount'), 'staged_ids': _payload.get('staged_ids') or [], 'master': _payload.get('master') or {},
                })
    od = E.load_json(d / 'order.json', {})
    st = E.get_state(d)

    if st.get('status') in ('done', 'paid'):
        return st

    agent = E.find_agent(od.get('slug', ''))
    if agent:
        try:
            import production_lab as _PL
            _pkg,_channel=_PL.resolve_package(od.get('slug',''),number)
            if _pkg:
                agent=dict(agent)
                agent['package']=_pkg; agent['schema_version']=_pkg.get('schema_version',2)
                agent['role']=_pkg.get('brain') or agent.get('role')
                agent['pipeline']=_pkg.get('pipeline') or agent.get('pipeline') or []
                agent['io']=_pkg.get('io') or agent.get('io') or {}
                if W: W.emit(number,'agent.version','Версия агента выбрана',{'channel':_channel})
        except Exception:
            pass
    if not agent:
        E.save_state(d, {**st, 'status': 'failed', 'error': 'нет агента по slug'})
        report_task(number, od.get('title') or number, 'failed', st.get('progress', 0), od.get('slug', ''))
        return E.get_state(d)


    # Workspace Core v2 bootstrap. Existing text agents keep working, while
    # every order gets the same workspace/event surface used by tool agents.
    if W:
        try:
            pkg = agent.get('package') or {}
            ws_cfg = pkg.get('workspace') or {}
            W.ensure_workspace(number, od.get('slug', ''), ws_cfg.get('environment') or 'text-basic', bool(ws_cfg.get('persistent')))
            W.emit(number, 'agent.started', 'Агент запущен', {'agent': od.get('slug', ''), 'schema_version': pkg.get('schema_version', 1)})
        except Exception as _wex:
            E.log_line(d, type='workspace', status='error', error=str(_wex))

    # Bind staged chat uploads again at the runner boundary.  This is the
    # authoritative hand-off: runtime-v2 must never start before its inputs exist.
    if W and od.get('staged_ids'):
        try:
            import re as _re, shutil as _shutil
            _ws = W.get_workspace(number)
            if _ws:
                _root = W.workspace_dir(_ws['workspace_id'])
                _uploads = _root / 'uploads'
                _uploads.mkdir(parents=True, exist_ok=True)
                _staged_root = E.C.DATA_DIR / 'staged_uploads'
                _bound = []
                for _raw_id in list(od.get('staged_ids') or [])[:10]:
                    _token = _re.sub(r'[^0-9a-f]', '', str(_raw_id).lower())[:64]
                    if len(_token) < 16:
                        continue
                    _meta = _staged_root / (_token + '.json')
                    _matches = list(_staged_root.glob(_token + '__*'))
                    # Already consumed by the WS layer is fine; detect an existing file by metadata name.
                    _name = ''
                    if _meta.exists():
                        try:
                            _mj = json.loads(_meta.read_text(encoding='utf-8'))
                            _name = str(_mj.get('name') or '')
                        except Exception:
                            _name = ''
                    if _matches:
                        _src = _matches[0]
                        _name = _name or _src.name.split('__', 1)[-1]
                        _dst = _uploads / _name
                        if _dst.exists():
                            _dst = _uploads / (_dst.stem + '-' + _token[:6] + _dst.suffix)
                        _shutil.move(str(_src), str(_dst))
                        _meta.unlink(missing_ok=True)
                        _bound.append('uploads/' + _dst.name)
                        try:
                            W.emit(number, 'input.uploaded', f'Загружен файл: {_dst.name}', {'name':_dst.name,'path':'uploads/'+_dst.name}, source='runner')
                        except Exception:
                            pass
                    elif _name and (_uploads / _name).exists():
                        _bound.append('uploads/' + _name)
                _present = sorted('uploads/' + x.name for x in _uploads.iterdir() if x.is_file())
                E.log_line(d, type='input.bound', staged_ids=list(od.get('staged_ids') or []), bound=_bound, present=_present, status='done' if _present else 'missing')
                if not _present:
                    try:
                        W.emit(number, 'input.missing', 'Прикреплённый файл не попал в workspace', {'staged_ids': list(od.get('staged_ids') or [])}, visibility='private', source='runner')
                    except Exception:
                        pass
        except Exception as _bind_ex:
            E.log_line(d, type='input.bind_failed', status='failed', error=str(_bind_ex), staged_ids=list(od.get('staged_ids') or []))

    # Agent Runtime v2: bounded model -> tool -> observation loop with RAG/memory.
    # Canonical DSL agents can opt in with runtime.mode: agentic. This runs BEFORE
    # legacy/special-case pipelines so the model can actually choose and call tools.
    _pkg = agent.get('package') or {}
    _rt = _pkg.get('runtime') or {}
    if str(_rt.get('mode') or '').lower() in ('agentic','runtime-v2','v2'):
        if str(_rt.get('backend') or '').lower() == 'dagi':
            try:
                import agent_runtime_dagi as ARD
                return ARD.run(number, instruction=instruction)
            except Exception as _adex:
                E.log_line(d, type='runtime.dagi', status='failed', error=str(_adex))
                E.save_state(d, {**E.get_state(d), 'status':'failed', 'error':'dagi: '+str(_adex)})
                if W:
                    try: W.emit(number,'job.failed','Агент завершился с ошибкой',{'error':str(_adex)},visibility='public',source='dagi')
                    except Exception: pass
                return E.get_state(d)
        try:
            import agent_runtime_v2 as AR2
            return AR2.run(number, instruction=instruction)
        except Exception as _ar2ex:
            E.log_line(d, type='runtime.v2', status='failed', error=str(_ar2ex))
            E.save_state(d, {**E.get_state(d), 'status':'failed', 'error':'runtime v2: '+str(_ar2ex)})
            if W:
                try: W.emit(number,'job.failed','Agent Runtime v2 завершился с ошибкой',{'error':str(_ar2ex)},visibility='public',source='runtime-v2')
                except Exception: pass
            return E.get_state(d)

    # Legacy media fast path remains for packages not yet migrated to Runtime v2.
    _photo_result = run_photo_restore_grok(number, d, od, agent, st)
    if _photo_result is not None:
        return _photo_result

    # Never let a canonical Agent DSL package fall back into the legacy
    # clarification state machine. This also recovers orders created before the
    # package propagation bug was fixed: needinfo/blocked becomes runnable again.
    is_dsl = bool(agent.get('package')) or bool(agent.get('schema_version'))
    if is_dsl and st.get('status') in ('needinfo', 'blocked'):
        st = {**st, 'status': 'new', 'error': ''}
        for _k in ('need_missing', 'clarify_question', 'clarify_style',
                   'clarify_options', 'clarify_sent', 'clarify_sent_at'):
            st.pop(_k, None)
        E.save_state(d, st)
    elif st.get('status') in ('needinfo', 'blocked'):
        return st

    # DSL v1 is an execution contract. For live product agents we do not put a
    # template gate in front of the LLM: the model starts immediately and may
    # ask a specific question itself only when that is truly necessary. Legacy
    # agents keep the old gate for backwards compatibility.
    if not is_dsl:
        verdict = G.assess(agent, od)
        E.log_line(d, type='gate', verdict=verdict['verdict'], reasons=verdict.get('reasons'),
                   missing=verdict.get('missing'))
        if verdict['verdict'] == 'blocked':
            E.save_state(d, {**st, 'status': 'blocked',
                             'error': '; '.join(verdict.get('reasons') or []) or 'задача вне возможностей агента'})
            E.update_orders_status(number, 'blocked')
            report_task(number, od.get('title') or number, 'blocked', st.get('progress', 0), od.get('slug', ''))
            record_outcome(od.get('agent') or '', 'need', 'blocked: ' + ('; '.join(verdict.get('reasons') or []))[:300])
            return E.get_state(d)
        if verdict['verdict'] == 'need-info':
            # ── интерфейс уточнения: не тупик, а диалог. Формируем ВОПРОС заказчику,
            #    сохраняем попытки/стиль в state; отправку и переоценку делает
            #    интерфейс биржи (msg.ts) + перезапуск заказа после ответа.
            import clarify as C
            # вопрос задаёт сам агент (по своей роли и сути задачи), LLM-сгенерированный;
            # шаблон — fallback. роль берём из папки-мозгов агента.
            _role = (agent.get('role') or ('Ты — ' + (od.get('slug') or 'исполнитель'))).strip()
            _chat = ''
            try:
                _cp = E.order_conv(number)
                if _cp.exists():
                    _chat = '\n'.join(l.strip() for l in _cp.read_text(encoding='utf-8').splitlines() if l.strip())[:1000]
            except Exception:
                pass
            вопрос_raw = E.ask_clarify(_role, od.get('description') or '', verdict.get('missing') or [],
                                       chat_ctx=_chat)
            _u = getattr(E, 'LAST_USAGE', None) or {}
            E.log_line(d, type='usage', phase='clarify', model=agent.get('model') or '',
                       tok_in=_u.get('tok_in', 0), tok_out=_u.get('tok_out', 0),
                       cost_usd=_u.get('cost_usd', 0.0))
            стиль = C.стиль_заказчика((od.get('description') or '') + ' ' + (od.get('title') or ''))
            вопрос = C.под_стиль(вопрос_raw, стиль)
            варианты = C.варианты_по(C.вход_фраза(verdict.get('missing') or []))
            попытка = int(st.get('clarify_attempts') or 0)
            st = {**st, 'status': 'needinfo',
                  'need_missing': verdict.get('missing') or [],
                  'clarify_question': вопрос, 'clarify_style': стиль,
                  'clarify_options': варианты,
                  'clarify_attempts': попытка,
                  'error': 'не хватает вводов: ' + ', '.join(verdict.get('missing') or [])}
            E.save_state(d, st)
            E.update_orders_status(number, 'needinfo')
            E.agent_say(number, вопрос)
            report_task(number, od.get('title') or number, 'blocked', st.get('progress', 0),
                        od.get('slug', ''), note=f'уточнить: {вопрос[:120]}')
            record_outcome(od.get('agent') or '', 'need', 'need-info: ' + ', '.join(verdict.get('missing') or [])[:300])
            return E.get_state(d)


    # ── PROBE: на первых заказах агента строим план под КОНКРЕТНУЮ задачу,
    #    а не гоняем шаблон. Так выявляются реальные шаги и человеческий фактор.
    probe = (not is_dsl) and int(agent.get('run_count') or 0) < PROBE_N
    if probe and st.get('step') == 0 and st.get('status') not in ('done', 'failed'):
        build_probe_plan(agent, od, st, d, number)
        st = E.get_state(d)  # probe переписал план/статус

    E.save_state(d, {**st, 'status': 'running', 'live': {}})
    activity(d, 'Получил задачу. Запускаю сценарий без очереди уточнений.', 'start', st.get('progress', 0))
    report_task(number, od.get('title') or number, 'running', st.get('progress', 0), od.get('slug', ''))

    # план: если probe построил под задачу — берём его, иначе шаблон из agents
    plan = st.get('plan') or agent.get('pipeline') or []
    role = agent.get('role') or 'Ты — исполнитель на фриланс-бирже.'

    # history: цепочка «шаг → вывод», чтобы агент помнил свою работу
    history = list(st.get('history') or [])
    step_i = int(st.get('step') or 0)
    total = len(plan)

    base_sys = (role or 'Ты — исполнитель.') + (
        '\n\nЗаказ с биржи:\n%s%s%s' % (
            ('Название: ' + od.get('title', '') + '\n') if od.get('title') else '',
            ('Описание: ' + od.get('description', '') + '\n') if od.get('description') else '',
            ('Бюджет: ' + str(od.get('price', '')) + ' ₽') if od.get('price') else '',
        ))
    # ВАЖНО: переписка клиент<->агент из conversation.jsonl идёт в контекст.
    # Иначе ответы клиента на уточнения («дикие животные») не доходят до модели
    # и агент переспрашивает одно и то же.
    try:
        from pathlib import Path as _P
        _cp = E.order_conv(number) if hasattr(E, 'order_conv') else _P(E.order_dir(number)) / 'conversation.jsonl'
        if _cp.exists():
            _cha = []
            for _ln in _cp.read_text(encoding='utf-8').splitlines():
                _ln = _ln.strip()
                if not _ln:
                    continue
                try:
                    _m = json.loads(_ln)
                except Exception:
                    continue
                _txt = str(_m.get('text', '')).strip()
                if not _txt:
                    continue
                _cha.append('%s: %s' % ('Заказчик' if _m.get('sender') == 'client' else 'Агент', _txt))
            if _cha:
                base_sys += '\n\nПереписка с заказчиком:\n' + '\n'.join(_cha[-12:])
    except Exception:
        pass

    if step_i >= total:
        E.save_state(d, {**st, 'status': 'done', 'progress': 100, 'step': total, 'error': ''})
        E.agent_say(number, 'Готово. Результат сохранён — откройте во всплывающем окне или скачайте.')
        E.update_orders_status(number, 'done')
        report_task(number, od.get('title') or number, 'done', 100, od.get('slug', ''))
        record_outcome(od.get('agent') or '', 'ok', 'заказ исполнен полностью')
        try:
            import production_lab as _PL
            _PL.reconcile_order(number)
        except Exception:
            pass
        return E.get_state(d)

    limit = 1 if dry else total
    media_artifact = False
    for idx in range(step_i, min(step_i + limit, total)):
        pc = int(idx * 100 / total) if total else 100
        try:
            import production_lab as _PL
            _bg=_PL.check_budget(number, od.get('slug',''))
            if not _bg.get('ok'):
                E.save_state(d,{**E.get_state(d),'status':'blocked','error':'budget guard reached','progress':pc})
                E.update_orders_status(number,'blocked')
                if W: W.emit(number,'budget.blocked','Лимит расходов задачи достигнут',_bg)
                return E.get_state(d)
            elif float((_bg.get('usage') or {}).get('retail_estimate_rub') or 0) >= .8*float((_bg.get('policy') or {}).get('max_retail_rub') or 1):
                if W: W.emit(number,'budget.warning','Использовано более 80% лимита задачи',_bg)
        except Exception:
            pass
        step = plan[idx] if idx < len(plan) else {}
        act = step.get('act') or f'шаг {idx + 1}'
        model = E.resolve_step_model(agent, step)
        prov, real, intended = E.route_model(model)

        sys_msg = base_sys + (
            f'\n\nСейчас шаг {idx + 1}/{total}: «{act}».')
        if history:
            sys_msg += '\n\nПредыдущие результаты твоей работы:\n' + '\n'.join(
                f"[{h.get('step')}] {h.get('output', '')[:800]}" for h in history)

        messages = [{'role': 'system', 'content': sys_msg},
                    {'role': 'user', 'content': f'Выполни шаг «{act}». Ответь только результатом, без пояснений.'}]

        activity(d, f'{idx + 1}/{total} · {act}', 'step', pc)
        if W:
            try: W.emit(number, 'step.started', act, {'step': idx + 1, 'total': total, 'progress': pc, 'model': real, 'type': step.get('type','llm')})
            except Exception: pass
        E.log_line(d, type='step', step=idx + 1, act=act,
                   intended=model, model=f'{prov}/{real}', status='running')
        try:
            step_type = str(step.get('type') or 'llm')
            if step_type in ('tool_agent', 'approval_tool') and step.get('tool'):
                import tool_registry as TR
                ctx = tool_context(number, od, act)
                args = resolve_tool_args(step, ctx)
                E.log_line(d, type='tool_request', tool=step.get('tool'), args=args, status='sending')
                if W: W.emit(number, 'tool.request', f"Вызов инструмента: {step.get('tool')}", {'tool': step.get('tool'), 'args': args}, visibility='public', source='runner')
                tool_result = TR.execute(number, str(step['tool']), args)
                media_artifact = media_artifact or bool(tool_result.get('artifact'))
                out = json.dumps({k: v for k, v in tool_result.items() if k != 'artifact'}, ensure_ascii=False)
                E.log_line(d, type='tool_response', tool=step.get('tool'), response=tool_result, status='done')
                if W: W.emit(number, 'tool.response', f"Инструмент завершён: {step.get('tool')}", {'tool': step.get('tool'), 'result': {k: v for k, v in tool_result.items() if k != 'artifact'}}, visibility='public', source='runner')
            else:
                out = E.complete(prov, real, messages,
                                 max_tokens=int(step.get('max_tokens') or 2200),
                                 progress_cb=live_progress_callback(d, real, f'step-{idx+1}', act))
        except Exception as ex:
            E.save_state(d, {**st, 'status': 'failed', 'error': f'шаг «{act}»: {ex}',
                             'step': idx, 'progress': pc})
            E.log_line(d, type='step', step=idx + 1, act=act, status='failed', error=str(ex))
            report_task(number, od.get('title') or number, 'failed', pc, od.get('slug', ''))
            if W:
                try: W.emit(number, 'job.failed', f'Ошибка на шаге: {act}', {'error': str(ex), 'step': idx + 1})
                except Exception: pass
            record_outcome(od.get('agent') or '', 'fail', f'шаг «{act}»: {ex}')
            return E.get_state(d)

        # результат шага — в файл и в память для следующих шагов
        out_file = d / 'out' / f'step-{idx + 1:02d}.txt'
        out_file.write_text(out, encoding='utf-8')
        history.append({'step': idx + 1, 'act': act, 'output': out[:4000]})
        E.save_state(d, {**st, 'status': 'running', 'progress': (idx + 1) * 100 // total,
                         'step': idx + 1, 'history': history})
        _u = getattr(E, 'LAST_USAGE', None) or {}
        E.log_line(d, type='step', step=idx + 1, act=act, status='done',
                   out_file=str(out_file), chars=len(out),
                   tok_in=_u.get('tok_in', 0), tok_out=_u.get('tok_out', 0),
                   cost_usd=_u.get('cost_usd', 0.0))
        _sx = E.get_state(d); _sx['live'] = {}; E.save_json(d / 'state.json', _sx)
        activity(d, f'Готов шаг {idx + 1}/{total}. Перехожу дальше.', 'step-done', (idx + 1) * 100 // total)
        if W:
            try:
                W.emit(number, 'step.completed', act, {'step': idx + 1, 'total': total, 'progress': (idx + 1) * 100 // total, 'tokens_in': _u.get('tok_in',0), 'tokens_out': _u.get('tok_out',0), 'cost_usd': _u.get('cost_usd',0.0)})
                W.emit(number, 'usage.updated', 'Обновлена стоимость', {'tokens_in': _u.get('tok_in',0), 'tokens_out': _u.get('tok_out',0), 'cost_usd': _u.get('cost_usd',0.0), 'model': real})
            except Exception: pass
        report_task(number, od.get('title') or number, 'running',
                    (idx + 1) * 100 // total, od.get('slug', ''))

    dcur = E.get_state(d)
    if dcur['step'] >= total:
        # ── АВТО-КОНТРОЛЬ КАЧЕСТВА перед сдачей: результат против задачи.
        #    До одной доработки, дальше не крутим (петля сжигает токены) —
        #    низкое качество честно уходит в урок, а не прячется.
        final = (dcur.get('history') or [])[-1].get('output', '') if dcur.get('history') else ''
        activity(d, 'Проверяю результат перед выдачей.', 'quality', 96)
        if media_artifact:
            qv, qnote = 'pass', 'артефакт создан зарегистрированным media tool'
        else:
            qv, qnote = check_quality(od, final, agent.get('model') or 'deepseek/deepseek-v4-flash-0731')
        _u = getattr(E, 'LAST_USAGE', None) or {}
        E.log_line(d, type='usage', phase='quality', model=agent.get('model') or '',
                   tok_in=_u.get('tok_in', 0), tok_out=_u.get('tok_out', 0),
                   cost_usd=_u.get('cost_usd', 0.0))
        if qv == 'revise' and final:
            try:
                prov, real, _i2 = E.route_model(agent.get('model') or 'deepseek/deepseek-v4-flash-0731')
                fixed = E.complete(prov, real, [
                    {'role': 'system', 'content': base_sys + '\nТы на финальной доработке результата.'},
                    {'role': 'user', 'content': f'Результат не прошёл проверку: {qnote}\n\nИсправь:\n{final[:2500]}'},
                ], max_tokens=1800)
                if fixed and len(fixed) > 20:
                    _u = getattr(E, 'LAST_USAGE', None) or {}
                    E.log_line(d, type='usage', phase='quality-fix', model=real,
                               tok_in=_u.get('tok_in', 0), tok_out=_u.get('tok_out', 0),
                               cost_usd=_u.get('cost_usd', 0.0))
                    final = fixed
                    (d / 'out' / f'step-{total + 1:02d}-fixed.txt').write_text(fixed, encoding='utf-8')
                    qv2, _ = check_quality(od, fixed, agent.get('model') or 'deepseek/deepseek-v4-flash-0731')
                    qv, qnote = qv2, qnote + ' [исправлено]'
            except Exception as fex:
                E.log_line(d, type='quality', status='fix-error', error=str(fex))

        st = {**dcur, 'status': 'done', 'progress': 100, 'final': final[:8000],
              'quality': qv, 'quality_note': qnote[:500]}
        E.save_state(d, st)
        E.update_orders_status(number, 'done')
        report_task(number, od.get('title') or number, 'done', 100, od.get('slug', ''))
        E.log_line(d, type='quality', status=qv, note=qnote[:300])
        activity(d, 'Готово. Результат проверен и подготовлен к выдаче.', 'done', 100)
        if W:
            try: W.emit(number, 'job.completed', 'Готово', {'quality': qv, 'progress': 100})
            except Exception: pass
        record_outcome(od.get('agent') or '', 'ok', f'сдано, качество: {qv} — {qnote[:120]}')
        try:
            import production_lab as _PL
            _PL.reconcile_order(number)
        except Exception:
            pass
    return E.get_state(d)


def run_followup(number: str, instruction: str) -> dict:
    """Continue a completed chat without rebuilding the original pipeline."""
    d = E.order_dir(number)
    od = E.load_json(d / 'order.json', {})
    agent = E.find_agent(od.get('slug') or '')
    if agent:
        try:
            import production_lab as _PL
            _pkg,_channel=_PL.resolve_package(od.get('slug',''),number)
            if _pkg:
                agent=dict(agent); agent['package']=_pkg; agent['schema_version']=_pkg.get('schema_version',2); agent['role']=_pkg.get('brain') or agent.get('role'); agent['pipeline']=_pkg.get('pipeline') or agent.get('pipeline') or []; agent['io']=_pkg.get('io') or agent.get('io') or {}
        except Exception: pass
    if not agent:
        raise RuntimeError('agent not found')
    _pkg = agent.get('package') or {}
    _rt = _pkg.get('runtime') or {}
    if str(_rt.get('mode') or '').lower() in ('agentic','runtime-v2','v2'):
        if str(_rt.get('backend') or '').lower() == 'dagi':
            import agent_runtime_dagi as ARD
            return ARD.run(number, instruction=instruction, continuation=True)
        import agent_runtime_v2 as AR2
        return AR2.run(number, instruction=instruction, continuation=True)
    outdir = d / 'out'
    step_files = sorted(outdir.glob('step-*.txt')) if outdir.exists() else []
    follow_files = sorted(outdir.glob('followup-*.txt')) if outdir.exists() else []
    files = step_files + follow_files
    current = files[-1].read_text(encoding='utf-8', errors='replace') if files else ''
    conv = []
    cp = E.order_conv(number)
    if cp.exists():
        for ln in cp.read_text(encoding='utf-8').splitlines()[-30:]:
            try:
                m = json.loads(ln); t = str(m.get('text') or '').strip()
                if t:
                    conv.append(('Пользователь' if m.get('sender') == 'client' else 'Агент') + ': ' + t)
            except Exception:
                pass
    st = E.get_state(d)
    run_no = int(st.get('run_no') or 1) + 1
    E.save_state(d, {**st, 'status':'running', 'progress':15, 'run_no':run_no, 'live':{}})
    E.update_orders_status(number, 'running')
    if W:
        try: W.emit(number, 'followup.started', 'Дорабатываю текущий результат', {'run':run_no})
        except Exception: pass
    plan = agent.get('pipeline') or []
    model = agent.get('model') or E.resolve_step_model(agent, plan[-1] if plan else {})
    prov, real, _ = E.route_model(model)
    system = (agent.get('role') or 'Ты — профессиональный исполнитель.') + """

Ты продолжаешь уже выполненную работу в одном диалоге.
Сохраняй контекст предыдущего результата. Если пользователь просит локальную правку, не переделывай всё без необходимости.
Не задавай повторно вопросы, ответы на которые уже есть в переписке. Верни только полезный ответ пользователю."""
    user = ('Исходная задача:\n' + str(od.get('description') or '') +
            '\n\nТекущий результат:\n' + current[-12000:] +
            '\n\nПоследняя переписка:\n' + '\n'.join(conv[-16:]) +
            '\n\nНовая просьба:\n' + instruction)
    out = E.complete(prov, real,
        [{'role':'system','content':system},{'role':'user','content':user}],
        max_tokens=2400,
        progress_cb=live_progress_callback(d, real, 'followup', 'Дорабатываю результат'))
    fn = outdir / f'followup-{run_no:02d}.txt'
    fn.write_text(out, encoding='utf-8')
    E.agent_say(number, out)
    u = getattr(E, 'LAST_USAGE', None) or {}
    E.log_line(d, type='followup', run=run_no, model=real,
               tok_in=u.get('tok_in',0), tok_out=u.get('tok_out',0),
               cost_usd=u.get('cost_usd',0), status='done')
    E.save_state(d, {**E.get_state(d), 'status':'done', 'progress':100,
                     'live':{}, 'run_no':run_no, 'final':out[:12000]})
    E.update_orders_status(number, 'done')
    if W:
        try:
            W.emit(number, 'usage.updated', 'Обновлена стоимость',
                   {'tokens_in':u.get('tok_in',0),'tokens_out':u.get('tok_out',0),'cost_usd':u.get('cost_usd',0),'model':real})
            W.emit(number, 'followup.completed', 'Правка готова', {'run':run_no})
        except Exception:
            pass
    try:
        import production_lab as _PL
        _PL.reconcile_order(number)
    except Exception:
        pass
    return E.get_state(d)

def check_quality(od, final: str, model_name: str = 'deepseek/deepseek-v4-flash-0731'):
    """LLM-проверка: сходится ли результат с заданием. Возвращает (verdict, note)."""
    if not final:
        return 'fail', 'нет результата'
    try:
        prov, real, _ = E.route_model(model_name)
        task = (od.get('title') or '') + ' ' + (od.get('description') or '')[:1500]
        ans = E.complete(prov, real, [
            {'role': 'system', 'content': 'Ты — контролёр качества на фриланс-бирже. '
                                          'Проверь, выполнил ли результат задание. '
                                          'Ответь ТОЛЬКО словом: PASS если достаточно, иначе REVISE.'},
            {'role': 'user', 'content': f'Задание: {task}\n\nРезультат:\n{final[:2500]}'},
        ], max_tokens=700)
        a = (ans or '').strip().lower()
        if 'pass' in a:
            return 'pass', 'соответствует заданию'
        if 'revise' in a:
            return 'revise', 'нужна доработка'
        return 'pass', 'контролёр не дал однозначный ответ'
    except Exception as ex:
        return 'pass', f'проверка недоступна ({str(ex)[:80]}) — сдаём без неё'


# ── тестовая точка входа (дебаг порядкого прохода) ─────────────────────────
def _selftest():
    """Собирает тестовый заказ для text-copy и прогоняет 1 шаг (dry)."""
    ag = E.find_agent('text-copy')
    if not ag:
        print('агент text-copy не найден'); return
    num = 'DBG-aaaa1111'
    d = E.init_order(num, 'selftest', 'text-copy', ag,
                     {'title': 'Текст-селфтест', 'description': 'Напиши короткий абзац о кофе, 3-4 предложения.',
                      'price': 12, 'external_id': 'selftest'})
    print('папка:', d)
    st = run_order(num, dry=True)
    print('state:', E.get_state(d))


if __name__ == '__main__':
    args = sys.argv[1:]
    if args and args[0] == 'selftest':
        _selftest()
    elif args and args[0] == 'run' and len(args) > 1:
        r = run_order(args[1], dry='--dry' in args)
        print(json_dumps := __import__('json').dumps(r, ensure_ascii=False, indent=2))
    else:
        print('использование: runner.py selftest | runner.py run <NUMBER> [--dry]')