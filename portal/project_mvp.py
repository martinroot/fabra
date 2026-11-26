"""Operator-led marketplace opportunity loop. Run the SQL migration before mounting.

No endpoint contacts an exchange, charges a customer or runs an untrusted project.
The smoke gate checks a *real* operator supplied dry-run record, not an LLM claim.
"""
import hashlib
import json
import re

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(prefix='/api/admin/market-projects')
_db = _guard = _catalog = None

STAGES = ('triage', 'clarification', 'ready', 'prototype', 'smoke_passed',
          'approved', 'applied', 'won', 'delivered', 'paid', 'lost', 'rejected')
ALLOWED = {
    'triage': {'clarification', 'ready', 'rejected'},
    'clarification': {'ready', 'rejected'},
    'ready': {'clarification', 'prototype', 'rejected'},
    'prototype': {'clarification', 'smoke_passed', 'rejected'},
    'smoke_passed': {'approved', 'prototype', 'rejected'},
    'approved': {'applied', 'prototype', 'rejected'},
    'applied': {'won', 'lost'}, 'won': {'delivered', 'lost'},
    'delivered': {'paid', 'lost'}, 'paid': set(), 'lost': set(), 'rejected': set(),
}
ROUTES = ('existing', 'upgrade', 'new', 'manual')


def install(app, db, admin_guard, catalog):
    global _db, _guard, _catalog
    _db, _guard, _catalog = db, admin_guard, catalog
    app.include_router(router)


def _deny(req):
    return None if _guard(req) else JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)


def _loads(value, default):
    try:
        obj = json.loads(value) if isinstance(value, str) else value
        return obj if isinstance(obj, type(default)) else default
    except (ValueError, TypeError):
        return default


def _get(cur, project_id, lock=False):
    cur.execute('SELECT * FROM market_projects WHERE id=%s' + (' FOR UPDATE' if lock else ''), (project_id,))
    p = cur.fetchone()
    if not p:
        return None, None
    cur.execute('SELECT * FROM market_project_opportunities WHERE project_id=%s' + (' FOR UPDATE' if lock else ''), (project_id,))
    o = cur.fetchone()
    return p, o


def _public(o):
    if not o:
        return {'stage': 'triage', 'material_request': [], 'materials': [], 'proposal': {}, 'smoke': {}, 'economics': {}, 'outcome': {}}
    d = dict(o)
    for key in ('material_request', 'materials', 'proposal', 'smoke', 'economics', 'outcome'):
        d[key] = _loads(d.pop(key + '_json', None), [] if key in ('material_request', 'materials') else {})
    for k, v in d.items():
        if hasattr(v, 'isoformat'):
            d[k] = v.isoformat(timespec='seconds')
    return d


def _save(cur, pid, stage, actor, note, *, route=None, slug=None, request=None, materials=None,
          proposal=None, smoke=None, economics=None, outcome=None):
    fields = ['stage=%s', 'updated_at=NOW()']
    args = [stage]
    for field, value in (('route', route), ('agent_slug', slug)):
        if value is not None:
            fields.append(field + '=%s'); args.append(value)
    for field, value in (('material_request_json', request), ('materials_json', materials),
                         ('proposal_json', proposal), ('smoke_json', smoke),
                         ('economics_json', economics), ('outcome_json', outcome)):
        if value is not None:
            fields.append(field + '=%s'); args.append(json.dumps(value, ensure_ascii=False))
    args.append(pid)
    cur.execute('UPDATE market_project_opportunities SET ' + ','.join(fields) + ' WHERE project_id=%s', args)
    cur.execute('INSERT INTO market_project_opportunity_events(project_id,stage,action,details_json) VALUES(%s,%s,%s,%s)',
                (pid, stage, actor, json.dumps({'note': note[:1000]}, ensure_ascii=False)))


def _ensure(cur, pid):
    cur.execute("INSERT IGNORE INTO market_project_opportunities(project_id,stage) VALUES(%s,'triage')", (pid,))


def _analysis(p):
    a = _loads(p.get('analysis_json'), {})
    return a if a.get('status') != 'queued' and isinstance(a.get('algorithm'), list) else {}


def _policy_ok(a):
    return a.get('policy_verdict') == 'allowed'


def _clean_questions(seq):
    return [str(q).strip()[:350] for q in seq if isinstance(q, str) and str(q).strip()][:12]


@router.get('/{project_id}/opportunity')
def get_opportunity(project_id: int, req: Request):
    if (err := _deny(req)): return err
    c = _db()
    try:
        with c.cursor() as cur:
            p, o = _get(cur, project_id)
            if not p: return JSONResponse({'ok': False, 'error': 'project not found'}, 404)
            cur.execute('SELECT stage,action,details_json,created_at FROM market_project_opportunity_events WHERE project_id=%s ORDER BY id DESC LIMIT 30', (project_id,))
            events = cur.fetchall()
            cur.execute('SELECT id,revision,run_mode,input_reference,result_reference,output_excerpt,candidate_json,auto_checks_json,qa_json,status,created_at FROM market_project_trials WHERE project_id=%s ORDER BY id DESC LIMIT 12', (project_id,))
            trials = cur.fetchall()
    finally: c.close()
    for ev in events:
        ev['details'] = _loads(ev.pop('details_json'), {})
        if hasattr(ev['created_at'], 'isoformat'): ev['created_at'] = ev['created_at'].isoformat(timespec='seconds')
    for trial in trials:
        trial['candidate'] = _loads(trial.pop('candidate_json'), {})
        trial['auto_checks'] = _loads(trial.pop('auto_checks_json'), [])
        trial['qa'] = _loads(trial.pop('qa_json'), {})
        if hasattr(trial['created_at'], 'isoformat'): trial['created_at'] = trial['created_at'].isoformat(timespec='seconds')
    analysis=_analysis(p)
    auto_questions=[]
    if analysis:
        auto_questions=_clean_questions(list(analysis.get('required_inputs') or []) + list(analysis.get('gaps') or []))
    spec=analysis.get('new_agent_spec') if isinstance(analysis.get('new_agent_spec'),dict) else {}
    sandbox_available=bool(analysis and _policy_ok(analysis) and spec.get('slug') and spec.get('title') and spec.get('purpose') and spec.get('capabilities') and spec.get('reusable_operations'))
    sandbox_research={'available':sandbox_available}
    if sandbox_available:
        sandbox_research.update({'slug':str(spec.get('slug') or '')[:96],
            'title':str(spec.get('title') or '')[:200], 'purpose':str(spec.get('purpose') or '')[:1000]})
    return {'ok': True, 'opportunity': _public(o), 'events': events,
            'trials': trials, 'analysis_ready': bool(analysis), 'auto_questions': auto_questions,
            'sandbox_research': sandbox_research,
            'project_price_rub': float(p.get('price') or 0), 'project': {'id': p.get('id'), 'title': p.get('title') or '', 'description': p.get('description') or '', 'source': p.get('source') or '', 'external_id': p.get('external_id') or ''}}


@router.post('/{project_id}/opportunity/clarify')
async def clarify(project_id: int, req: Request):
    if (err := _deny(req)): return err
    b = await req.json()
    c = _db()
    try:
        with c.cursor() as cur:
            p, o = _get(cur, project_id, True)
            if not p: return JSONResponse({'ok': False, 'error': 'project not found'}, 404)
            a = _analysis(p)
            if not a: return JSONResponse({'ok': False, 'error': 'complete MLL analysis first'}, 409)
            _ensure(cur, project_id); stage = (o or {}).get('stage') or 'triage'
            if 'clarification' not in ALLOWED[stage]: return JSONResponse({'ok': False, 'error': 'stage cannot return to clarification'}, 409)
            questions = _clean_questions(b.get('questions') if isinstance(b.get('questions'), list) else
                                         list(a.get('required_inputs') or []) + list(a.get('gaps') or []))
            if not questions: return JSONResponse({'ok': False, 'error': 'questions required'}, 400)
            _save(cur, project_id, 'clarification', 'request_materials', 'Draft for operator to send on the exchange', request=questions, materials=[], proposal={}, smoke={})
        c.commit()
    finally: c.close()
    return {'ok': True, 'stage': 'clarification', 'questions': questions, 'sent': False}


@router.post('/{project_id}/opportunity/materials')
async def materials(project_id: int, req: Request):
    if (err := _deny(req)): return err
    b = await req.json(); items = b.get('items')
    if not isinstance(items, list) or len(items) > 30: return JSONResponse({'ok': False, 'error': 'items must be an array (max 30)'}, 400)
    cleaned = []
    for x in items:
        if not isinstance(x, dict): return JSONResponse({'ok': False, 'error': 'each item must be an object'}, 400)
        name = str(x.get('name') or '').strip()[:200]; summary = str(x.get('summary') or '').strip()[:1000]
        if not name or not summary: return JSONResponse({'ok': False, 'error': 'each material needs name and summary'}, 400)
        cleaned.append({'name': name, 'summary': summary, 'reference': str(x.get('reference') or '')[:500]})
    c = _db()
    try:
        with c.cursor() as cur:
            p, o = _get(cur, project_id, True)
            if not p: return JSONResponse({'ok': False, 'error': 'project not found'}, 404)
            if not o or o['stage'] != 'clarification': return JSONResponse({'ok': False, 'error': 'request clarification first'}, 409)
            if not cleaned and not bool(b.get('confirmed_none_required')): return JSONResponse({'ok': False, 'error': 'supply materials or confirm none required'}, 400)
            request = _loads(o.get('material_request_json'), [])
            answered = b.get('answers')
            if not isinstance(answered, list) or len(answered) != len(request) or any(not str(x).strip() for x in answered):
                return JSONResponse({'ok': False, 'error': 'answer every clarification question; "not provided" is a valid answer'}, 400)
            records = [{'name': q, 'summary': str(ans)[:1000], 'reference': ''} for q, ans in zip(request, answered)] + cleaned
            _save(cur, project_id, 'ready', 'materials_recorded', 'Operator recorded customer answers and material references', materials=records)
        c.commit()
    finally: c.close()
    return {'ok': True, 'stage': 'ready', 'materials': records}


@router.post('/{project_id}/opportunity/proposal')
async def proposal(project_id: int, req: Request):
    if (err := _deny(req)): return err
    b = await req.json(); route = str(b.get('route') or '')
    slug = str(b.get('agent_slug') or '').strip().lower()[:96]
    if route not in ROUTES: return JSONResponse({'ok': False, 'error': 'route must be existing, upgrade, new or manual'}, 400)
    if route in ('existing', 'upgrade') and not slug: return JSONResponse({'ok': False, 'error': 'existing agent_slug required'}, 400)
    if route == 'new' and slug and not re.fullmatch(r'[a-z0-9][a-z0-9-]{1,62}[a-z0-9]', slug):
        return JSONResponse({'ok': False, 'error': 'invalid proposed slug'}, 400)
    catalog = {x['slug']: x for x in (_catalog().get('agents') or [])}
    if route in ('existing', 'upgrade') and slug not in catalog:
        return JSONResponse({'ok': False, 'error': 'agent is not in live catalog'}, 400)
    c = _db()
    try:
        with c.cursor() as cur:
            p, o = _get(cur, project_id, True)
            if not p: return JSONResponse({'ok': False, 'error': 'project not found'}, 404)
            a = _analysis(p)
            if not a: return JSONResponse({'ok': False, 'error': 'analysis required'}, 409)
            _ensure(cur, project_id); stage = (o or {}).get('stage') or 'triage'
            if stage not in ('triage', 'ready'): return JSONResponse({'ok': False, 'error': 'record materials before replacing proposal'}, 409)
            if route != 'manual' and not _policy_ok(a): return JSONResponse({'ok': False, 'error': 'policy must be explicitly allowed; review analysis first'}, 409)
            if stage == 'triage' and not b.get('no_additional_materials_confirmed'):
                return JSONResponse({'ok': False, 'error': 'clarify first or confirm no additional materials needed'}, 409)
            note = str(b.get('scope') or '').strip()[:2000]
            if len(note) < 20: return JSONResponse({'ok': False, 'error': 'scope must describe concrete deliverable (20+ characters)'}, 400)
            suggested = ((a.get('new_agent_spec') or {}).get('slug') or '') if route == 'new' else ''
            slug = slug or (suggested if re.fullmatch(r'[a-z0-9][a-z0-9-]{1,62}[a-z0-9]', suggested) else '')
            if route == 'new' and (not slug or slug in catalog): return JSONResponse({'ok': False, 'error': 'choose unused valid agent_slug'}, 400)
            fees = float(b.get('fees_rub') or 0); api = float(b.get('api_cost_rub') or 0)
            minutes = float(b.get('manual_minutes') or 0); hourly = float(b.get('hourly_rub') or 0)
            if any(v < 0 or v > 1000000 for v in (fees, api, minutes, hourly)):
                return JSONResponse({'ok': False, 'error': 'cost values out of range'}, 400)
            revenue = float(p.get('price') or 0)
            margin = revenue - fees - api - minutes * hourly / 60
            economics = {'listed_budget_rub': revenue, 'fees_rub': fees, 'api_cost_rub': api,
                         'manual_minutes': minutes, 'hourly_rub': hourly, 'estimated_margin_rub': round(margin, 2),
                         'note': 'Listed budget is not earned revenue'}
            plan = {'route': route, 'agent_slug': slug, 'scope': note,
                    'upgrade_path': a.get('upgrade_path') or [], 'brief': a.get('new_agent_brief') or '',
                    'required_inputs': a.get('required_inputs') or [], 'catalog_agent': catalog.get(slug, {}),
                    'analysis_digest': hashlib.sha256((p.get('analysis_json') or '').encode()).hexdigest()}
            if route in ('existing', 'upgrade'):
                try:
                    import agent_factory as AF
                    plan['candidate_package'] = AF.load_package(slug)
                    plan['candidate_package']['status'] = 'draft'
                except Exception:
                    # The project may still have a legacy agent pack; the sandbox will
                    # require an explicit validated candidate before its first run.
                    pass
            _save(cur, project_id, 'prototype', 'proposal_created', route, route=route, slug=slug,
                  proposal=plan, economics=economics, smoke={})
        c.commit()
    finally: c.close()
    return {'ok': True, 'stage': 'prototype', 'proposal': plan, 'economics': economics}


def _revision(pkg):
    return hashlib.sha256(json.dumps(pkg, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


@router.post('/{project_id}/opportunity/candidate')
async def candidate(project_id: int, req: Request):
    """Save a validated draft. Never touch the production agent or publish code."""
    if (err := _deny(req)): return err
    b = await req.json(); pkg = b.get('package')
    if not isinstance(pkg, dict): return JSONResponse({'ok': False, 'error': 'package object required'}, 400)
    import agent_factory as AF
    try: pkg = AF.validate_package(pkg)
    except Exception as ex: return JSONResponse({'ok': False, 'error': str(ex)[:500]}, 400)
    if pkg['status'] != 'draft': return JSONResponse({'ok': False, 'error': 'only draft candidates can be tested'}, 400)
    c = _db()
    try:
        with c.cursor() as cur:
            p, o = _get(cur, project_id, True)
            if not p: return JSONResponse({'ok': False, 'error': 'project not found'}, 404)
            if not o or o['stage'] != 'prototype' or pkg['slug'] != o['agent_slug']:
                return JSONResponse({'ok': False, 'error': 'matching prototype and slug required'}, 409)
            cur.execute("SELECT COUNT(*) n FROM market_sandbox_jobs WHERE project_id=%s AND status IN ('queued','running')", (project_id,))
            if cur.fetchone()['n']:
                return JSONResponse({'ok': False, 'error': 'wait for current sandbox job before editing candidate'}, 409)
            plan = _loads(o['proposal_json'], {})
            plan['candidate_package'] = pkg
            plan.pop('candidate_pack_id', None)
            plan.pop('simulation_run_id', None)
            plan.pop('candidate_pack_sha256', None)
            _save(cur, project_id, 'prototype', 'candidate_saved', _revision(pkg)[:12], proposal=plan, smoke={})
        c.commit()
    finally: c.close()
    return {'ok': True, 'revision': _revision(pkg), 'estimate': AF.estimate(pkg)}


@router.post('/{project_id}/opportunity/repair')
async def repair(project_id: int, req: Request):
    """Generate the next isolated draft from recorded defects (never overwrite live)."""
    if (err := _deny(req)): return err
    c = _db()
    try:
        with c.cursor() as cur:
            p, o = _get(cur, project_id)
            if not p: return JSONResponse({'ok': False, 'error': 'project not found'}, 404)
            if not o or o['stage'] != 'prototype': return JSONResponse({'ok': False, 'error': 'prototype required'}, 409)
            cur.execute("SELECT COUNT(*) n FROM market_sandbox_jobs WHERE project_id=%s AND status IN ('queued','running')", (project_id,))
            if cur.fetchone()['n']:
                return JSONResponse({'ok': False, 'error': 'agentic sandbox job is still running'}, 409)
            cur.execute('SELECT COUNT(*) n FROM market_project_trials WHERE project_id=%s', (project_id,))
            n = cur.fetchone()['n']
            cur.execute('SELECT * FROM market_project_trials WHERE project_id=%s ORDER BY id DESC LIMIT 1', (project_id,))
            latest = cur.fetchone()
            if n >= 7: return JSONResponse({'ok': False, 'error': 'seven attempts exhausted; inspect manually'}, 409)
            if latest and latest['status'] != 'failed':
                return JSONResponse({'ok': False, 'error': 'record QA failure before generating a repair'}, 409)
            plan = _loads(o['proposal_json'], {})
            material = _loads(o['materials_json'], [])
            failures = _loads(latest.get('qa_json'), {}) if latest else {}
            if latest and not failures.get('defects'):
                return JSONResponse({'ok': False, 'error': 'record concrete QA defects before repair'}, 409)
            original_pkg = plan.get('candidate_package') or {}
            slug = o['agent_slug']
            scope = plan.get('scope') or ''
    finally: c.close()
    if not slug: return JSONResponse({'ok': False, 'error': 'manual route has no repairable agent'}, 409)
    import agent_factory as AF
    brief = ('Improve an isolated DRAFT of an agent. Preserve its slug exactly: ' + slug +
             '. Do not change production. Task: ' + scope + '\nMaterials: ' + json.dumps(material, ensure_ascii=False)[:3500] +
             '\nPrevious validated package: ' + json.dumps(original_pkg, ensure_ascii=False)[:8500] +
             '\nDefects from real trial: ' + json.dumps(failures, ensure_ascii=False)[:2500] +
             '\nCorrect those defects and add corresponding checks. Return a complete draft package.')
    try:
        result = AF.generate(brief)
        pkg = result['package']
        pkg['slug'] = slug  # The project registry, not model output, owns identity.
        pkg['status'] = 'draft'; pkg = AF.validate_package(pkg)
    except Exception as ex: return JSONResponse({'ok': False, 'error': 'repair generation failed: ' + str(ex)[:500]}, 502)
    c = _db()
    try:
        with c.cursor() as cur:
            p2, o2 = _get(cur, project_id, True)
            cur.execute('SELECT id,status FROM market_project_trials WHERE project_id=%s ORDER BY id DESC LIMIT 1', (project_id,))
            latest_now = cur.fetchone()
            if not o2 or o2['stage'] != 'prototype' or ((latest_now or {}).get('id') != (latest or {}).get('id')):
                return JSONResponse({'ok': False, 'error': 'trial changed while generating; retry'}, 409)
            plan = _loads(o2['proposal_json'], {})
            plan['candidate_package'] = pkg
            plan['repair_of_trial_id'] = (latest or {}).get('id')
            _save(cur, project_id, 'prototype', 'repair_generated', 'Isolated candidate from prior defects', proposal=plan, smoke={})
        c.commit()
    finally: c.close()
    return {'ok': True, 'revision': _revision(pkg), 'candidate_package': pkg,
            'note': 'Review candidate changes; run another trial on the same order'}


@router.post('/{project_id}/opportunity/trial')
async def trial(project_id: int, req: Request):
    """Text-only sandbox execution, or register a media/tool result made in an isolated worker."""
    if (err := _deny(req)): return err
    b = await req.json(); mode = str(b.get('mode') or '')
    if mode not in ('text', 'external'): return JSONResponse({'ok': False, 'error': 'mode must be text or external'}, 400)
    input_ref = str(b.get('input_reference') or '').strip()[:500]
    if not input_ref: return JSONResponse({'ok': False, 'error': 'input_reference required'}, 400)
    c = _db()
    try:
        with c.cursor() as cur:
            p, o = _get(cur, project_id)
            if not p: return JSONResponse({'ok': False, 'error': 'project not found'}, 404)
            if not o or o['stage'] != 'prototype': return JSONResponse({'ok': False, 'error': 'prototype required'}, 409)
            cur.execute("SELECT COUNT(*) n FROM market_sandbox_jobs WHERE project_id=%s AND status IN ('queued','running')", (project_id,))
            if cur.fetchone()['n']:
                return JSONResponse({'ok': False, 'error': 'agentic sandbox job is still running'}, 409)
            cur.execute('SELECT COUNT(*) n FROM market_project_trials WHERE project_id=%s', (project_id,))
            if cur.fetchone()['n'] >= 7: return JSONResponse({'ok': False, 'error': 'seven attempts exhausted'}, 409)
            cur.execute('SELECT status FROM market_project_trials WHERE project_id=%s ORDER BY id DESC LIMIT 1', (project_id,))
            latest = cur.fetchone()
            if latest and latest['status'] != 'failed': return JSONResponse({'ok': False, 'error': 'finish QA on previous run first'}, 409)
            plan = _loads(o['proposal_json'], {})
            pkg = plan.get('candidate_package')
            if not isinstance(pkg, dict): return JSONResponse({'ok': False, 'error': 'save or generate draft candidate first'}, 409)
            digest = _revision(pkg)
            if latest:
                cur.execute('SELECT revision,qa_json FROM market_project_trials WHERE project_id=%s ORDER BY id DESC LIMIT 1', (project_id,))
                last = cur.fetchone()
                if last['revision'] == digest and _loads(last['qa_json'], {}).get('defects'):
                    return JSONResponse({'ok': False, 'error': 'repair or save a new candidate revision before rerun'}, 409)
    finally: c.close()
    import agent_factory as AF
    try: pkg = AF.validate_package(pkg)
    except Exception as ex: return JSONResponse({'ok': False, 'error': str(ex)}, 409)
    if pkg['status'] != 'draft': return JSONResponse({'ok': False, 'error': 'candidate must be draft'}, 409)
    output = ''; checks = []; result_ref = str(b.get('result_reference') or '').strip()[:500]
    if mode == 'text':
        content = str(b.get('input_text') or '').strip()
        if len(content) < 20 or len(content) > 16000: return JSONResponse({'ok': False, 'error': '20..16000 chars of task material required'}, 400)
        steps = pkg.get('pipeline') or []
        if not 1 <= len(steps) <= 4 or any(x.get('type', 'llm') != 'llm' for x in steps) or (pkg.get('tools') or {}).get('allow'):
            return JSONResponse({'ok': False, 'error': 'text sandbox allows only 1..4 LLM steps with no tools; use isolated worker and external mode for media/tools'}, 409)
        import engine as E
        import config as C
        try:
            context = content
            for step in steps:
                options = ((pkg.get('routing') or {}).get('classes') or {}).get(step.get('model_class') or 'standard') or {}
                model = (options.get('candidates') or [C.DEFAULT_MODEL])[0]
                provider, real, _ = E.route_model(model)
                messages = [{'role': 'system', 'content': pkg['brain'][:14000] + '\nAct: ' + step['act']},
                            {'role': 'user', 'content': 'Project scope: ' + plan['scope'][:2000] + '\nInput and previous output:\n' + context[:18000]}]
                output = E.complete(provider, real, messages, min(1600, int(step.get('max_tokens') or 800)))
                if not isinstance(output, str) or not output.strip(): raise ValueError('empty result at step ' + step['id'])
                context = output[:18000]
            output = context
            checks = [{'name': 'nonempty output', 'passed': bool(output.strip())},
                      {'name': 'truncation limit', 'passed': len(output) < 18000},
                      {'name': 'output captured', 'passed': True}]
            result_ref = 'sandbox-trial:' + hashlib.sha256(output.encode()).hexdigest()[:16]
        except Exception as ex:
            output = ''; result_ref = 'sandbox-error'
            checks = [{'name': 'runtime error', 'passed': False, 'detail': str(ex)[:500]}]
    else:
        if not result_ref: return JSONResponse({'ok': False, 'error': 'result_reference required for external run'}, 400)
        checks = [{'name': 'artifact linked', 'passed': True}]
    status = 'failed' if any(not x['passed'] for x in checks) else 'awaiting_qa'
    c = _db()
    try:
        with c.cursor() as cur:
            p2, o2 = _get(cur, project_id, True)
            if not o2 or o2['stage'] != 'prototype' or _revision(_loads(o2['proposal_json'], {}).get('candidate_package') or {}) != digest:
                return JSONResponse({'ok': False, 'error': 'candidate changed during run; retry'}, 409)
            cur.execute('INSERT INTO market_project_trials(project_id,revision,run_mode,input_reference,result_reference,output_excerpt,candidate_json,auto_checks_json,qa_json,status) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                        (project_id,digest,mode,input_ref,result_ref,output[:18000],json.dumps(pkg,ensure_ascii=False),json.dumps(checks,ensure_ascii=False),'{}',status))
            tid = cur.lastrowid
            _save(cur, project_id, 'prototype', 'trial_run', f'trial {tid}: {status}')
        c.commit()
    finally: c.close()
    return {'ok': True, 'trial_id': tid, 'status': status, 'output_excerpt': output[:18000], 'auto_checks': checks}


@router.post('/{project_id}/opportunity/smoke')
async def smoke(project_id: int, req: Request):
    """Human QA of the latest real trial. Failures become repair input."""
    if (err := _deny(req)): return err
    b = await req.json(); checks = b.get('checks'); trial_id = b.get('trial_id')
    if not isinstance(checks, list) or not 3 <= len(checks) <= 15:
        return JSONResponse({'ok': False, 'error': '3..15 project-specific QA checks required'}, 400)
    checked = []
    for item in checks:
        if not isinstance(item, dict) or not str(item.get('name') or '').strip() or not isinstance(item.get('passed'), bool):
            return JSONResponse({'ok': False, 'error': 'each check needs name and boolean passed'}, 400)
        checked.append({'name': str(item['name'])[:180], 'passed': item['passed'],
                        'evidence': str(item.get('evidence') or '')[:400]})
    defects = _clean_questions(b.get('defects') if isinstance(b.get('defects'), list) else [])
    passed = all(x['passed'] for x in checked)
    if not passed and not defects: return JSONResponse({'ok': False, 'error': 'record concrete defects before repair'}, 400)
    if passed and not all(x['evidence'] for x in checked):
        return JSONResponse({'ok': False, 'error': 'every passing QA check requires evidence'}, 400)
    operator = str(b.get('operator') or '').strip()[:100]
    if not operator: return JSONResponse({'ok': False, 'error': 'operator required'}, 400)
    c = _db()
    try:
        with c.cursor() as cur:
            p, o = _get(cur, project_id, True)
            if not p: return JSONResponse({'ok': False, 'error': 'project not found'}, 404)
            if not o or o['stage'] != 'prototype': return JSONResponse({'ok': False, 'error': 'prototype required'}, 409)
            cur.execute("SELECT COUNT(*) n FROM market_sandbox_jobs WHERE project_id=%s AND status IN ('queued','running')", (project_id,))
            if cur.fetchone()['n']:
                return JSONResponse({'ok': False, 'error': 'finish the agentic run before QA'}, 409)
            cur.execute('SELECT * FROM market_project_trials WHERE project_id=%s ORDER BY id DESC LIMIT 1 FOR UPDATE', (project_id,))
            trial = cur.fetchone()
            if not trial or trial['id'] != trial_id or trial['status'] not in ('awaiting_qa', 'failed'):
                return JSONResponse({'ok': False, 'error': 'QA must reference latest unfinished trial'}, 409)
            if _revision(_loads(o['proposal_json'], {}).get('candidate_package') or {}) != trial['revision']:
                return JSONResponse({'ok': False, 'error': 'candidate changed after trial'}, 409)
            auto = _loads(trial.get('auto_checks_json'), [])
            if passed and any(not x.get('passed') for x in auto):
                return JSONResponse({'ok': False, 'error': 'failed runtime checks cannot be overridden by QA'}, 409)
            if passed and not _policy_ok(_analysis(p)):
                return JSONResponse({'ok': False, 'error': 'policy must be explicitly allowed'}, 409)
            if passed and o.get('route') != 'manual':
                plan=_loads(o.get('proposal_json'),{})
                cur.execute('SELECT status,result_json FROM market_agent_simulations WHERE project_id=%s AND run_id=%s',
                            (project_id,plan.get('simulation_run_id') or ''))
                sim=cur.fetchone()
                sim_ok=bool(sim and sim['status']=='awaiting_qa' and
                    _loads(sim.get('result_json'),{}).get('latest_pack_id')==plan.get('candidate_pack_id'))
                cur.execute('SELECT status,pack_id FROM market_calibrations WHERE project_id=%s AND session_id=%s',
                            (project_id,plan.get('simulation_run_id') or ''))
                cal=cur.fetchone()
                cal_ok=bool(cal and cal['status']=='completed' and cal['pack_id']==plan.get('candidate_pack_id'))
                if not (sim_ok or cal_ok):
                    return JSONResponse({'ok':False,'error':'latest repaired pack needs a passed dialogue simulation'},409)
            qa = {'operator': operator, 'checks': checked, 'defects': defects,
                  'note': str(b.get('note') or '')[:1000]}
            cur.execute('UPDATE market_project_trials SET qa_json=%s,status=%s WHERE id=%s',
                        (json.dumps(qa, ensure_ascii=False), 'passed' if passed else 'failed', trial_id))
            smoke_record = {'trial_id': trial_id, 'result_reference': trial['result_reference'],
                            'input_reference': trial['input_reference'], 'candidate_revision': trial['revision'],
                            'checks': checked, 'operator': operator, 'candidate_package':
                            _loads(o['proposal_json'], {}).get('candidate_package') if passed else None}
            _save(cur, project_id, 'smoke_passed' if passed else 'prototype',
                  'qa_passed' if passed else 'qa_failed', 'Trial QA recorded', smoke=smoke_record if passed else {})
        c.commit()
    finally: c.close()
    return {'ok': True, 'stage': 'smoke_passed' if passed else 'prototype', 'qa': qa,
            'next': 'approve' if passed else 'repair'}


@router.post('/{project_id}/opportunity/transition')
async def transition(project_id: int, req: Request):
    if (err := _deny(req)): return err
    b = await req.json(); target = str(b.get('stage') or ''); note = str(b.get('note') or '').strip()
    if target not in STAGES or not note: return JSONResponse({'ok': False, 'error': 'valid stage and note required'}, 400)
    if target in ('ready', 'prototype', 'smoke_passed'):
        return JSONResponse({'ok': False, 'error': 'this stage requires its dedicated material/proposal/QA endpoint'}, 409)
    published = None; publish_error = None
    c = _db()
    try:
        with c.cursor() as cur:
            p, o = _get(cur, project_id, True)
            if not p: return JSONResponse({'ok': False, 'error': 'project not found'}, 404)
            if not o or target not in ALLOWED.get(o['stage'], set()):
                return JSONResponse({'ok': False, 'error': 'transition not allowed'}, 409)
            if target in ('approved', 'applied', 'won', 'delivered', 'paid') and not _policy_ok(_analysis(p)):
                return JSONResponse({'ok': False, 'error': 'policy must be explicitly allowed'}, 409)
            if target in ('approved','applied'):
                smoke = _loads(o.get('smoke_json'), {})
                if _loads(o.get('proposal_json'), {}).get('analysis_digest') != hashlib.sha256((p.get('analysis_json') or '').encode()).hexdigest():
                    return JSONResponse({'ok': False, 'error': 'analysis changed after proposal; reopen and retest'}, 409)
                cur.execute('SELECT id,status,revision FROM market_project_trials WHERE project_id=%s ORDER BY id DESC LIMIT 1',(project_id,))
                latest = cur.fetchone()
                if not latest or latest['status'] != 'passed' or latest['id'] != smoke.get('trial_id') or latest['revision'] != smoke.get('candidate_revision'):
                    return JSONResponse({'ok': False, 'error': 'latest candidate needs passed project QA'}, 409)
            if target == 'applied' and p.get('source_status') != 'open':
                return JSONResponse({'ok': False, 'error': 'listing is no longer marked open; refresh source status'}, 409)
            outcome = _loads(o.get('outcome_json'), {})
            if target in ('won', 'delivered', 'paid', 'lost'):
                outcome[target] = {'note': note[:1000], 'actual_revenue_rub': float(b.get('actual_revenue_rub') or 0),
                                   'actual_manual_minutes': float(b.get('actual_manual_minutes') or 0)}
            _save(cur, project_id, target, 'operator_transition', note, outcome=outcome)
        c.commit()
    finally: c.close()
    if target == 'approved' and (o or {}).get('route') == 'new':
        plan = _loads((o or {}).get('proposal_json'), {})
        pkg = _loads((o or {}).get('smoke_json'), {}).get('candidate_package') or plan.get('candidate_package') or {}
        if pkg:
            try:
                import agent_factory as AF
                pkg['status'] = 'live'
                published = AF.publish(pkg, overwrite=False)
                c2 = _db()
                try:
                    with c2.cursor() as cur:
                        outcome['published_agent'] = published
                        cur.execute('UPDATE market_project_opportunities SET outcome_json=%s,updated_at=NOW() WHERE project_id=%s',(json.dumps(outcome,ensure_ascii=False),project_id))
                        cur.execute('INSERT INTO market_project_opportunity_events(project_id,stage,action,details_json) VALUES(%s,%s,%s,%s)',(project_id,target,'agent_auto_published',json.dumps(published,ensure_ascii=False)))
                    c2.commit()
                finally: c2.close()
            except Exception as ex:
                publish_error = str(ex)[:500]
    return {'ok': True, 'stage': target, 'outcome': outcome, 'published': published, 'publish_error': publish_error}


@router.post('/{project_id}/opportunity/reopen')
async def reopen(project_id: int, req: Request):
    if (err := _deny(req)): return err
    b = await req.json()
    note = str(b.get('reason') or '').strip()[:500]
    if not note: return JSONResponse({'ok': False, 'error': 'reason required'}, 400)
    c = _db()
    try:
        with c.cursor() as cur:
            p, o = _get(cur, project_id, True)
            if not p: return JSONResponse({'ok': False, 'error': 'project not found'}, 404)
            if not o or o['stage'] not in ('smoke_passed','approved'):
                return JSONResponse({'ok': False, 'error': 'only an unsubmitted scenario can be reopened'}, 409)
            _save(cur, project_id, 'prototype', 'reopened', note, smoke={})
        c.commit()
    finally: c.close()
    return {'ok': True, 'stage': 'prototype'}


@router.post('/{project_id}/opportunity/publish-draft')
async def publish_draft(project_id: int, req: Request):
    if (err := _deny(req)): return err
    c = _db()
    try:
        with c.cursor() as cur:
            p, o = _get(cur, project_id)
            if not p: return JSONResponse({'ok': False, 'error': 'project not found'}, 404)
            if not o or o['stage'] != 'approved' or o['route'] != 'new':
                return JSONResponse({'ok': False, 'error': 'approved new-agent proposal required'}, 409)
            pkg = _loads(_loads(o.get('smoke_json'), {}).get('candidate_package'), {})
            if not pkg or pkg.get('slug') != o['agent_slug'] or pkg.get('status') != 'draft':
                return JSONResponse({'ok': False, 'error': 'validated draft missing'}, 409)
            if not _policy_ok(_analysis(p)): return JSONResponse({'ok': False, 'error': 'policy not allowed'}, 409)
    finally: c.close()
    # Explicit admin operation only. Draft remains hidden; a separate release reviews public catalog/billing.
    import agent_factory as AF
    try: published = AF.publish(pkg, overwrite=False)
    except FileExistsError: return JSONResponse({'ok': False, 'error': 'agent already exists'}, 409)
    except Exception as ex: return JSONResponse({'ok': False, 'error': str(ex)[:400]}, 500)
    return {'ok': True, 'published': published, 'public': False}
