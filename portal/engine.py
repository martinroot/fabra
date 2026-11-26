"""
JobLock Agent Engine — ядро агентской среды.

Что это:
  Каждый заказ с биржи получает свою папку $JOBLOCK_DATA/works/<NUMBER>/
    order.json  — что пришло (source, external_id, slug, payload от classify)
    plan.yaml   — выбранный пейплайн (шаги, роли, модели)
    state.json  — статус шага, прогресс 0-100, текущий/последний результат
    in/  out/   — исходники и результаты по шагам
    log.jsonl   — журнал каждого шага (для дебага и цикла улучшения)

Идея: один процесс-движок ведёт много заказов параллельно, каждый — свой
«мозг» (role из паспорта агента) и свой план. Это и есть агентская среда:
не статичные пайплайны, а живое состояние на каждый заказ.
"""
from __future__ import annotations
import os, json, datetime, uuid, threading, re
from pathlib import Path
import pymysql
import config as C

C.ensure_dirs()
ROOT = C.DATA_DIR
WORKS = C.WORKS_DIR
AGENTS_DIR = C.AGENTS_DIR
ADMIN = True


def agent_skills(slug: str, max_chars: int = 16000) -> list[dict]:
    """Load only operator-authored Markdown skills stored with this agent package."""
    slug = str(slug or "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}[a-z0-9]", slug):
        return []
    base = AGENTS_DIR.resolve()
    root = (AGENTS_DIR / slug / "skills").resolve()
    if base not in root.parents or not root.is_dir():
        return []
    rows = []
    used = 0
    for path in sorted(root.rglob("*.md")):
        if path.is_symlink() or not path.is_file() or root not in path.resolve().parents:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not text:
            continue
        chunk = text[:max(0, max_chars - used)]
        if not chunk:
            break
        rows.append({"name": path.relative_to(root).as_posix(), "content": chunk})
        used += len(chunk)
        if used >= max_chars:
            break
    return rows


def agent_brains(slug: str) -> dict:
    """Load agent package. agent.yaml is the canonical DSL when present;
    legacy AGENT.md/pipeline.yaml/io.yaml remain supported.
    """
    d = AGENTS_DIR / slug
    role, pipeline, model, io_cfg, pkg = '', [], '', {}, {}
    try:
        import yaml as _y
        ap = d / 'agent.yaml'
        if ap.exists():
            import agent_factory as AF
            pkg = AF.validate_package(_y.safe_load(ap.read_text(encoding='utf-8')))
            role = pkg.get('brain') or ''
            pipeline = pkg.get('pipeline') or []
            io_cfg = pkg.get('io') or {}
            # Marketplace/manifest reads must not fetch the remote model catalog per agent.
            # Runtime pricing resolves the catalog separately when needed.
            candidates = ((pkg.get('routing') or {}).get('classes') or {}).get('standard', {}).get('candidates') or []
            model = candidates[0] if candidates else C.DEFAULT_MODEL
        else:
            if (d / 'AGENT.md').exists():
                role = (d / 'AGENT.md').read_text(encoding='utf-8').strip()
            if (d / 'pipeline.yaml').exists():
                raw = _y.safe_load((d / 'pipeline.yaml').read_text(encoding='utf-8'))
                if isinstance(raw, dict):
                    pipeline = raw.get('steps') or raw.get('pipeline') or []
                    model = raw.get('model') or ''
                    io_cfg = raw.get('io') or {}
            if (d / 'io.yaml').exists():
                io2 = _y.safe_load((d / 'io.yaml').read_text(encoding='utf-8'))
                if isinstance(io2, dict) and (io2.get('inputs') or io2.get('questions')):
                    io_cfg = io2
    except Exception:
        pass
    io_inputs = io_cfg.get('inputs') or [] if isinstance(io_cfg, dict) else (io_cfg if isinstance(io_cfg, list) else [])
    return {'role': role, 'pipeline': pipeline, 'model': model, 'io': io_cfg,
            'inputs': io_inputs, 'package': pkg, '_folder': str(d)}


def resolve_step_model(agent: dict, step: dict) -> str:
    """Resolve DSL model_class to a concrete OpenRouter model at execution time."""
    if step.get('model'):
        return str(step['model'])
    if getattr(C,'FORCE_DEFAULT_MODEL',False):
        return C.DEFAULT_MODEL
    pkg = agent.get('package') or {}
    if pkg and step.get('model_class'):
        try:
            import agent_factory as AF
            return AF.choose_model(pkg, str(step.get('model_class') or 'standard'))
        except Exception:
            pass
    return agent.get('model') or C.DEFAULT_MODEL

def ask_clarify(role: str, task_text: str, missing: list, options: list = None, chat_ctx: str = '') -> str:
    """Агент сам задаёт уточняющий вопрос по СВОЕЙ роли и задаче (через LLM).

    Вместо шаблонной фразы «не хватает данных» спрашивает по сути. На вход —
    роль агента (внутренняя инструкция), текст заказа, чего не хватает.
    Возвращает 1-2 фразы. При сбое — шаблонный вопрос.
    """
    role = (role or 'Ты — исполнитель на фриланс-бирже.').strip()
    task = (task_text or '').strip()[:400]
    miss = ', '.join(missing or []) or 'уточнить детали'
    sys = role + (
        '\n\nТы ведёшь заказчика в чате. Если в задаче не хватает деталей — '
        'задай ОДИН короткий уточняющий вопрос ПО СУТИ: что именно он хочет. '
        'Не перечисляй список всё сразу, спроси самое важное первым. '
        'Тепло и по-человечески, без канцелярита.')
    parts = []
    if task:
        parts.append('Заказ: ' + task)
    parts.append('Чего не хватает: %s.' % miss)
    if chat_ctx:
        parts.append('Вы уже общались с заказчиком:\n' + chat_ctx[-800:])
    parts.append('Сформулируй один уточняющий вопрос заказчику.')
    user = '\n'.join(parts)
    try:
        prov, real, _ = route_model('deepseek-v4-flash-0731')
        out = (complete(prov, real, [
            {'role': 'system', 'content': sys},
            {'role': 'user', 'content': user},
        ], max_tokens=800) or '')
        out = out.strip()
        if len(out) > 5:
            return out
    except Exception:
        pass
    try:
        import clarify as C
        return C.вопрос(missing or [], 'агент')
    except Exception:
        return 'Уточните, пожалуйста, что именно вы хотите заказать.'


def order_conv(number: str) -> Path:
    """Файл переписки клиент<->агент по заказу (append-only jsonl)."""
    return order_dir(number) / 'conversation.jsonl'


def agent_say(number: str, text: str):
    # Агент пишет сообщение в чат заказа (append-only jsonl, sender='agent').
    # UI читает тот же файл: приветствие, вопрос на need-info, финал.
    if not text:
        return
    p = order_conv(number)
    try:
        with open(p, 'a', encoding='utf-8') as f:
            f.write(json.dumps({'ts': now(), 'sender': 'agent', 'text': text},
                               ensure_ascii=False) + chr(10))
    except Exception:
        pass

DB = dict(C.DB)

# Сколько первых заказов агента трактуем как «обкатку»: план строится под
# конкретную задачу (не шаблон). Общий порог и для runner-а, и для stability.
PROBE_N = 3


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')


def db():
    c = pymysql.connect(**DB, cursorclass=pymysql.cursors.DictCursor, autocommit=True)
    return c


# ── папка заказа ────────────────────────────────────────────────────────────

def order_dir(number: str) -> Path:
    n = ''.join(c for c in number if c.isalnum() or c in '-_.').strip()
    d = WORKS / n
    for sub in ('in', 'out'):
        (d / sub).mkdir(parents=True, exist_ok=True)
    return d


def load_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding='utf-8'))
    except Exception:
        return default


def save_json(p: Path, data):
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')


def clean_json(data):
    """Decimal/datetime → сериализуемое."""
    import decimal
    if isinstance(data, dict):
        return {k: clean_json(v) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [clean_json(v) for v in data]
    if isinstance(data, decimal.Decimal):
        return float(data)
    if isinstance(data, (datetime.datetime, datetime.date)):
        return data.isoformat(timespec='seconds')
    return data


def init_order(number: str, source: str, slug: str, agent: dict, payload: dict,
               preset: str = '') -> Path:
    """Создаёт папку заказа, если её ещё нет; план берём из pipeline агента."""
    d = order_dir(number)
    if not (d / 'order.json').exists():
        save_json(d / 'order.json', clean_json({
            'number': number, 'source': source, 'slug': slug,
            'agent': agent.get('code', ''), 'client': payload.get('client', ''),
            'title': payload.get('title', ''), 'description': payload.get('description', ''),
            'price': payload.get('price'), 'external_id': payload.get('external_id', ''),
            'staged_ids': payload.get('staged_ids') or [],
            'master': payload.get('master') or {},
            'preset': preset, 'created': now(),
        }))
    if not (d / 'state.json').exists():
        plan = agent.get('pipeline') or []
        save_json(d / 'state.json', {
            'number': number, 'status': 'new', 'progress': 0,
            'step': 0, 'steps': len(plan) if isinstance(plan, list) else 0,
            'preset': preset,
            'history': [], 'error': '', 'updated': now(),
        })
    if not (d / 'plan.yaml').exists():
        # plan.yaml — человекочитаемый план; рабочий источник правды — state.json
        try:
            import yaml
            plan = {'agent': agent.get('slug', slug), 'role': agent.get('role', ''),
                    'steps': agent.get('pipeline') or []}
            (d / 'plan.yaml').write_text(yaml.safe_dump(plan, allow_unicode=True,
                                                        sort_keys=False), encoding='utf-8')
        except Exception:
            pass
    return d


def get_state(d: Path) -> dict:
    return load_json(d / 'state.json', {'status': 'new', 'progress': 0, 'step': 0})


def save_state(d: Path, st: dict):
    st['updated'] = now()
    save_json(d / 'state.json', st)
    update_orders_status(st.get('number', ''), st.get('status', 'new'))


def log_line(d: Path, **kw):
    row = {'ts': now(), **kw}
    with (d / 'log.jsonl').open('a', encoding='utf-8') as f:
        f.write(json.dumps(row, ensure_ascii=False) + '\n')
    return row


def update_orders_status(number: str, status: str):
    """Зеркалим статус заказа в orders. number вида WO-<hash> неизменен."""
    try:
        c = db()
        with c.cursor() as cur:
            cur.execute("UPDATE orders SET status=%s WHERE number=%s", (status, number))
        c.close()
    except Exception:
        pass


def fetch_order(number: str):
    """Читает заказ из orders по номеру (для бутстрапа папки)."""
    c = db()
    with c.cursor() as cur:
        cur.execute("SELECT number,source,job,agent_code,client,payload,amount,status FROM orders WHERE number=%s LIMIT 1",
                    (number,))
        r = cur.fetchone()
    c.close()
    if not r:
        return None
    if isinstance(r.get('payload'), str) and r['payload']:
        try:
            r['payload'] = json.loads(r['payload'])
        except Exception:
            pass
    return r


def find_agent(slug: str):
    c = db()
    with c.cursor() as cur:
        cur.execute("SELECT * FROM agents WHERE slug=%s LIMIT 1", (slug,))
        r = cur.fetchone()
    c.close()
    if not r:
        return None
    # мозги из папки-агента (админ-правда) поверх БД-индекса
    try:
        br = agent_brains(r.get('slug') or slug)
        if br['role']:
            r['role'] = br['role']
        if br['pipeline']:
            r['pipeline'] = br['pipeline']
        if br.get('model'):
            r['model'] = br['model']
        if br.get('io'):        # обязательные входы для брифа — права из папки
            r['io'] = br['io']
        if br.get('inputs'):
            r['inputs'] = br['inputs']
        # CRITICAL: preserve the canonical DSL package. runner.py uses this
        # flag to distinguish Agent DSL v1 from legacy agents. Without it every
        # generated agent falls back into gate/clarify and may loop forever.
        if br.get('package'):
            r['package'] = br['package']
            r['schema_version'] = int(br['package'].get('schema_version') or 1)
    except Exception:
        pass
    for k in ('models', 'pipeline', 'io', 'questions', 'limits'):
        if isinstance(r.get(k), str) and r[k]:
            try:
                r[k] = json.loads(r[k])
            except Exception:
                pass
    return r


def list_agents(only_live: bool = False):
    """Все агенты (с декодом JSON-полей). only_live — только status='live'."""
    c = db()
    with c.cursor() as cur:
        if only_live:
            cur.execute("SELECT * FROM agents WHERE status='live' ORDER BY cat,id")
        else:
            cur.execute("SELECT * FROM agents ORDER BY cat,id")
        rows = cur.fetchall()
    c.close()
    out = []
    for r in rows:
        r = dict(r)
        for k in ('models', 'pipeline', 'io', 'questions', 'limits'):
            if isinstance(r.get(k), str) and r[k]:
                try:
                    r[k] = json.loads(r[k])
                except Exception:
                    pass
        out.append(r)
    return out


# ── LLM-провайдеры ─────────────────────────────────────────────────────────

def xai_key() -> str:
    return os.getenv('XAI_API_KEY', '').strip() or _key_file('xai.key')


def _key_file(name: str) -> str:
    try:
        return (ROOT / name).read_text(encoding='utf-8').strip()
    except Exception:
        return ''

def or_key() -> str:
    """OpenRouter key: env first, legacy key file second."""
    return C.OPENROUTER_KEY or _key_file('openrouter.key')


MODELS = {}
LAST_USAGE = {}   # заполняется call_openrouter: tok_in/tok_out/cost_usd

def cached_rates(model: str):
    """Pricing snapshot only; never blocks execution on a catalog request."""
    try:
        p = C.DATA_DIR / "openrouter-models.json"
        if p.exists():
            for m in json.loads(p.read_text(encoding="utf-8")):
                if m.get("id") == model:
                    return float(m.get("prompt_per_m") or 0), float(m.get("completion_per_m") or 0)
    except Exception:
        pass
    return C.LIVE_PROMPT_USD_PER_M, C.LIVE_COMPLETION_USD_PER_M

def _register(name):
    def deco(fn):
        MODELS[name.lower()] = fn
        return fn
    return deco


@_register('grok')
def call_grok(model: str, messages: list, max_tokens: int = 1200):
    import httpx
    key = xai_key()
    if not key:
        raise RuntimeError('нет xai.key')
    url = 'https://api.x.ai/v1/chat/completions'
    body = {'model': model, 'messages': messages, 'max_tokens': max_tokens}
    r = httpx.post(url, headers={'Authorization': f'Bearer {key}',
                                 'Content-Type': 'application/json'}, json=body, timeout=240)
    if r.status_code != 200:
        raise RuntimeError(f'xai {r.status_code}: {r.text[:200]}')
    d = r.json()
    return d['choices'][0]['message']['content']


@_register('claude')
def call_claude(model: str, messages: list, max_tokens: int = 1200):
    import httpx
    key = ""
    try:
        key = (ROOT / 'anthropic.key').read_text().strip()
    except Exception:
        pass
    if not key:
        raise RuntimeError('нет anthropic.key (провайдер Claude не настроен)')
    body = {'model': model, 'max_tokens': max_tokens, 'messages': [
        {'role': m['role'], 'content': m['content']}
        for m in messages if m.get('role') in ('user', 'assistant')
    ]}
    if messages and messages[0].get('role') == 'system':
        body['system'] = messages[0]['content']
    r = httpx.post('https://api.anthropic.com/v1/messages',
                   headers={'x-api-key': key, 'anthropic-version': '2023-06-01',
                            'Content-Type': 'application/json'}, json=body, timeout=240)
    if r.status_code != 200:
        raise RuntimeError(f'anthropic {r.status_code}: {r.text[:200]}')
    d = r.json()
    return ' '.join(b.get('text', '') for b in d.get('content', []) if b.get('type') == 'text')


@_register('openrouter')
def call_openrouter(model: str, messages: list, max_tokens: int = 1200, progress_cb=None):
    """OpenRouter chat completion.

    Without progress_cb uses the normal JSON response. With progress_cb switches to
    SSE streaming and reports an approximate live token/cost counter every ~0.5s.
    The final LAST_USAGE is always reconciled to OpenRouter's exact usage/cost.
    """
    import httpx, time as _time, json as _json
    key = or_key()
    if not key:
        raise RuntimeError('OPENROUTER_API_KEY не настроен')
    url = 'https://openrouter.ai/api/v1/chat/completions'
    headers = {
        'Authorization': f'Bearer {key}',
        'Content-Type': 'application/json',
        'HTTP-Referer': C.OPENROUTER_SITE_URL,
        'X-Title': C.OPENROUTER_APP_NAME,
    }
    body = {'model': model, 'messages': messages, 'max_tokens': max_tokens,
            'usage': {'include': True}}

    if progress_cb is None:
        r = httpx.post(url, headers=headers, json=body, timeout=300)
        if r.status_code != 200:
            raise RuntimeError(f'openrouter {r.status_code}: {r.text[:300]}')
        d = r.json()
        try:
            msg = d['choices'][0]['message']
        except Exception:
            raise RuntimeError('openrouter: пустой ответ: %s' % str(d)[:300])
        content = msg.get('content')
        try:
            u = d.get('usage') or {}
            LAST_USAGE['tok_in'] = int(u.get('prompt_tokens') or 0)
            LAST_USAGE['tok_out'] = int(u.get('completion_tokens') or 0)
            cost = u.get('cost')
            LAST_USAGE['cost_usd'] = float(cost) if cost is not None else 0.0
        except Exception:
            LAST_USAGE['tok_in'] = 0; LAST_USAGE['tok_out'] = 0; LAST_USAGE['cost_usd'] = 0.0
        if not content:
            reas = (msg.get('reasoning') or '').strip()[:200]
            # Reasoning models sometimes spend the whole budget on hidden reasoning and
            # return empty content (job.failed class on photo-restore/presentation/media
            # packages). Retry once with a larger output budget before failing the job.
            try:
                big = dict(body); big['max_tokens'] = max(2000, int(max_tokens or 0) * 2)
                rr = httpx.post(url, headers=headers, json=big, timeout=300)
                if rr.status_code == 200:
                    fd = rr.json()
                    fm = (fd.get('choices') or [{}])[0].get('message') or {}
                    content = str(fm.get('content') or '').strip()
                    if content:
                        try:
                            fu = fd.get('usage') or {}
                            LAST_USAGE['tok_in'] = int(fu.get('prompt_tokens') or 0)
                            LAST_USAGE['tok_out'] = int(fu.get('completion_tokens') or 0)
                            cost = fu.get('cost')
                            LAST_USAGE['cost_usd'] = float(cost) if cost is not None else 0.0
                        except Exception:
                            pass
            except Exception:
                pass
            if not content:
                raise RuntimeError('openrouter: пустой content (reasoning-модель не успела '
                                   'с ответом; подними max_tokens). reasoning: %r' % reas)
        return content

    body['stream'] = True
    # approximate prompt tokens for the live HUD; exact values replace them at EOF
    prompt_chars = sum(len(str(m.get('content') or '')) for m in messages)
    prompt_est = max(1, int(prompt_chars / 3.6))
    parts, exact_usage, last_emit = [], {}, 0.0
    with httpx.Client(timeout=300) as client:
        with client.stream('POST', url, headers=headers, json=body) as r:
            if r.status_code != 200:
                raw = r.read().decode('utf-8', 'replace')
                raise RuntimeError(f'openrouter {r.status_code}: {raw[:300]}')
            for line in r.iter_lines():
                if not line or not line.startswith('data:'):
                    continue
                raw = line[5:].strip()
                if raw == '[DONE]':
                    break
                try:
                    d = _json.loads(raw)
                except Exception:
                    continue
                u = d.get('usage') or {}
                if u:
                    exact_usage = u
                try:
                    delta = (d.get('choices') or [{}])[0].get('delta') or {}
                    chunk = delta.get('content') or ''
                except Exception:
                    chunk = ''
                if chunk:
                    parts.append(chunk)
                now = _time.monotonic()
                if now - last_emit >= 0.45:
                    text = ''.join(parts)
                    out_est = max(0, int(len(text) / 3.6))
                    try:
                        progress_cb({'tok_in_est': prompt_est, 'tok_out_est': out_est,
                                     'chars': len(text), 'model': model, 'final': False})
                    except Exception:
                        pass
                    last_emit = now
    content = ''.join(parts).strip()
    if not content:
        # Some OpenRouter/model combinations close SSE without content. Retry once
        # as a normal completion so a transient empty stream does not fail the job.
        fallback_body = dict(body); fallback_body.pop('stream', None)
        try:
            rr = httpx.post(url, headers=headers, json=fallback_body, timeout=300)
            if rr.status_code == 200:
                fd = rr.json(); fm = (fd.get('choices') or [{}])[0].get('message') or {}
                content = str(fm.get('content') or '').strip()
                fu = fd.get('usage') or {}
                if content:
                    exact_usage = fu
        except Exception:
            pass
        if not content:
            raise RuntimeError('openrouter: streaming завершён без content')
    try:
        LAST_USAGE['tok_in'] = int(exact_usage.get('prompt_tokens') or prompt_est)
        LAST_USAGE['tok_out'] = int(exact_usage.get('completion_tokens') or max(1, int(len(content)/3.6)))
        cost = exact_usage.get('cost')
        if cost is not None:
            LAST_USAGE['cost_usd'] = float(cost)
        else:
            pin, pout = cached_rates(model)
            LAST_USAGE['cost_usd'] = (LAST_USAGE['tok_in'] / 1_000_000 * pin +
                                      LAST_USAGE['tok_out'] / 1_000_000 * pout)
    except Exception:
        LAST_USAGE['tok_in'] = prompt_est; LAST_USAGE['tok_out'] = max(1, int(len(content)/3.6)); LAST_USAGE['cost_usd'] = 0.0
    try:
        progress_cb({'tok_in_est': LAST_USAGE['tok_in'], 'tok_out_est': LAST_USAGE['tok_out'],
                     'chars': len(content), 'model': model, 'final': True,
                     'cost_usd': LAST_USAGE.get('cost_usd', 0.0)})
    except Exception:
        pass
    return content


# Короткое имя модели в пайплайне -> полный id на OpenRouter
OR_MODELS = {
    'grok-4.5': 'x-ai/grok-4.5',
    'grok-4.6': 'x-ai/grok-4.6',
    'grok-3': 'x-ai/grok-3',
    'grok': 'x-ai/grok-4.5',
    'claude': 'anthropic/claude-sonnet-5',
    'claude-4.5': 'anthropic/claude-sonnet-5',
    'gpt-5': 'openai/gpt-5.6-luna',
    'gpt-4o': 'openai/gpt-5.6-luna',
    'deepseek': 'deepseek/deepseek-v4-flash-0731',
    'deepseek-v3': 'deepseek/deepseek-v4-flash-0731',
    'deepseek-v4-flash': 'deepseek/deepseek-v4-flash-0731',
    'deepseek-v4-flash-0731': 'deepseek/deepseek-v4-flash-0731',
}


def route_model(model_name: str):
    """Маршрут через OpenRouter. Возвращает (провайдер, id_модели, intended).

    intended сохраняет запрошенную надпись для честного учёта, а реально
    ходим на полный id OpenRouter (у него есть все провайдеры: grok, claude,
    gpt, deepseek). Если имя неизвестно — передаём как есть (OpenRouter
    пропустит или вернёт ошибку, честно).
    """
    m = (model_name or '').lower()
    real = OR_MODELS.get(m) or model_name or C.DEFAULT_MODEL
    return 'openrouter', real, model_name


@_register('gpt')
def call_gpt(model: str, messages: list, max_tokens: int = 1200):
    import httpx
    _ = httpx  # openai-совместимый вход не заведён — заглушка, роутится на grok в раннере
    raise RuntimeError('OpenAI провайдер не настроен; маршрутизируйте на grok')


def complete(provider: str, model: str, messages: list, max_tokens: int = 1200, progress_cb=None) -> str:
    LAST_USAGE.clear()
    fn = MODELS.get(provider)
    if fn is None:
        raise RuntimeError(f'нет провайдера {provider}')
    if provider == 'openrouter':
        return fn(model, messages, max_tokens, progress_cb=progress_cb)
    return fn(model, messages, max_tokens)