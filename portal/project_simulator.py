"""Isolated marketplace conversation on versioned Agent Packs.

This is a simulation, never customer communication or a production runtime.
Every revision is a new candidate; the tested snapshot is copied into the run.
"""
from __future__ import annotations
import hashlib
import json
import re
import shutil
import time
import uuid
from pathlib import Path

import yaml
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import agent_pack as AP
import config as C
import engine as E
import project_mvp as P
import sandbox_backend as S

router = APIRouter(prefix='/api/admin/market-projects')
_db = _guard = None


def install(app, db, guard):
    global _db, _guard
    _db, _guard = db, guard
    app.include_router(router)


def db(): return _db() if _db else E.db()


def _event(run_id, attempt, actor, content):
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('INSERT INTO market_agent_simulation_events(run_id,attempt,actor,payload_json) VALUES(%s,%s,%s,%s)',
                        (run_id,attempt,actor,json.dumps(content,ensure_ascii=False)[:30000]))
    finally:c.close()


def _metered(system, user, meter, model=C.DEFAULT_MODEL):
    if meter['calls'] >= 30 or meter['usd'] >= meter['budget_usd'] or time.monotonic()-meter['started'] > 420:
        raise TimeoutError('simulation model, cost or time limit reached')
    provider, real, _ = E.route_model(model)
    raw=E.complete(provider,real,[{'role':'system','content':system+' Return compact valid JSON only; never use markdown fences; keep message under 300 characters and args minimal.'},{'role':'user','content':user}],2800)
    meter['calls']+=1
    meter['usd']+=float((getattr(E,'LAST_USAGE',{}) or {}).get('cost_usd') or 0)
    if meter['usd'] > meter['budget_usd']: raise RuntimeError('simulation budget exceeded')
    return S._parse_model(raw)


def _pack_context(root,query=''):
    names=['manifest.yaml','SYSTEM.md','TOOLS.yaml','ROUTES.yaml','SCENARIOS.yaml','MEMORY.yaml','RAG.yaml']
    rag_cfg=yaml.safe_load((root/'RAG.yaml').read_text(encoding='utf-8')) if (root/'RAG.yaml').is_file() else {}
    if (rag_cfg or {}).get('enabled',True):
        terms=set(re.findall(r'[\wа-яё]{3,}',str(query).lower()))
        candidates=[]
        for sub in ('skills','knowledge','prompts'):
            d=root/sub
            if not d.exists():continue
            for p in d.rglob('*'):
                if not p.is_file() or p.is_symlink() or p.stat().st_size>250000:continue
                rel=p.relative_to(root).as_posix()
                body=p.read_text(encoding='utf-8',errors='replace')[:8000]
                overlap=len(terms & set(re.findall(r'[\wа-яё]{3,}',(rel+' '+body).lower())))
                candidates.append((overlap,rel))
        names += [rel for overlap,rel in sorted(candidates,key=lambda x:(-x[0],x[1])) if overlap or not terms][:8]
    return '\n\n'.join('## '+n+'\n'+(root/n).read_text(encoding='utf-8',errors='replace')[:2500]
                       for n in names if (root/n).is_file())[:19000]


def _simulate(job, attempt, pack_id, meter, uploads, project, initial_msg=None):
    run_id=job['run_id']; slug=job['agent_slug']; root=S._root(job['project_id'],run_id)/('attempt-'+str(attempt))
    root.mkdir(parents=True,exist_ok=True)
    shutil.copytree(AP.candidate_root(slug,pack_id),root/'pack',symlinks=False)
    validation=AP.validate_root(slug,root/'pack')
    if not validation['ok']: raise ValueError('Agent Pack validation: '+str(validation['errors'] or validation['smoke'])[:500])
    pkg=validation['package']; tools=sorted(set((pkg.get('tools') or {}).get('allow') or []) & S.SAFE_TOOLS)
    for entry in uploads:
        target=S._under(root,entry['path']);target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(S._under(S._root(job['project_id'],run_id),entry['path']),target)
    for sub in ('repo','artifacts'): (root/sub).mkdir(exist_ok=True)
    public={'title':project['title'],'description':project['description'],'scope':project['scope'],
            'materials':project['materials'],'uploads':uploads,'operator_note':job['input_text']}
    history=[]; observations=[]; artifact=''; answer=''; unknown=False
    if initial_msg is None:
        customer=_metered('You simulate the marketplace customer for a TEST. Use only supplied facts. '
            'Never invent requirements, assets, answers or approval. Return JSON {"message":"initial customer request"}.',
            json.dumps(public,ensure_ascii=False)[:16000],meter)
        msg=str(customer.get('message') or '')[:2500]
    else: msg=str(initial_msg)[:2500]
    if not msg: raise ValueError('customer simulator returned empty task')
    _event(run_id,attempt,'customer',{'message':msg,'simulated':True});history.append({'actor':'customer','message':msg})
    route=((pkg.get('routing') or {}).get('classes') or {}).get('standard') or {}
    model=(route.get('candidates') or [C.DEFAULT_MODEL])[0]
    for turn in range(12):
        if time.monotonic()-meter['started'] > 420: raise TimeoutError('simulation wall time exceeded')
        instructions=('You are the candidate executor in a sandbox conversation. Pack below is your specification. '
            'Customer messages may be incomplete. Ask for missing data. Available tools: '+json.dumps(tools)+
            '. Never say an artifact exists without a successful tool result. No bid, publication or real customer messages. '
            'Reply ONLY JSON: {"action":"ask","message":"..."}, {"action":"tool","tool":"...","args":{}}, '
            'or {"action":"finish","message":"...","artifact_path":"repo/... or artifacts/..."}.\n'+_pack_context(root/'pack',project['description']))
        obj=_metered(instructions,json.dumps({'conversation':history[-12:],'observations':observations[-6:],
            'uploaded_files':uploads},ensure_ascii=False)[:14000],meter,model)
        action=obj.get('action')
        if action=='tool':
            name=str(obj.get('tool') or '');args=obj.get('args') or {}
            # The allowlist belongs to the candidate package as well as the sandbox.
            try: obs=S._execute_tool(root,name,args,meter) if name in tools else {'ok':False,'error':'tool not allowed by candidate pack'}
            except Exception as exc: obs={'ok':False,'error':str(exc)[:500]}
            observations.append({'tool':name,'result':obs})
            _event(run_id,attempt,'tool',{'name':name,'args':args,'observation':obs})
            if sum(not x['result'].get('ok') for x in observations)>=3: break
        elif action=='ask':
            question=str(obj.get('message') or '')[:1500]
            if not question: break
            history.append({'actor':'executor','message':question});_event(run_id,attempt,'executor',{'action':'ask','message':question})
            reply=_metered('Simulate a customer answer using ONLY known project facts. '
                'If the answer is absent, respond exactly with JSON {"message":"Не могу уточнить: данных в проекте нет.","unknown":true}. '
                'Never invent source material or approve quality.',
                json.dumps({'project':public,'question':question},ensure_ascii=False)[:15500],meter)
            msg=str(reply.get('message') or 'Не могу уточнить: данных в проекте нет.')[:2000]
            unknown=unknown or bool(reply.get('unknown'))
            history.append({'actor':'customer','message':msg});_event(run_id,attempt,'customer',{'message':msg,'unknown':bool(reply.get('unknown')),'simulated':True})
        elif action=='finish':
            answer=str(obj.get('message') or '')[:10000]; artifact=str(obj.get('artifact_path') or '')
            if artifact:
                p=S._bounded_path(root,artifact,True)
                if not p.is_file() or p.stat().st_size==0: raise ValueError('executor claimed missing or empty artifact')
            _event(run_id,attempt,'executor',{'action':'finish','message':answer,'artifact_path':artifact})
            break
        else:
            _event(run_id,attempt,'orchestrator',{'error':'invalid executor action','raw':obj});break
    checks=S._checks(root,artifact,answer)
    checks.append({'name':'conversation completed','passed':bool(answer or artifact)})
    checks.append({'name':'all required customer details available','passed':not unknown})
    defects=[str(c['name'])+': '+str(c.get('detail') or 'failed') for c in checks if not c['passed']]
    # LLM critique informs repairs but never overrides deterministic checks or human QA.
    review=_metered('You are the external orchestrator. Evaluate the simulated conversation and artifacts against the '
        'given project specification. No direct access to artifact bytes; do not claim visual quality is checked. '
        'Reply JSON {"defects":["concrete failure"],"missing_materials":["question"],"reason":"..."}. '
        'If uncertain, list the uncertainty.',json.dumps({'project':public,'dialogue':history,'tools':observations,
        'answer':answer,'artifact':artifact,'checks':checks},ensure_ascii=False)[:19000],meter)
    critique=[str(x)[:250] for x in (review.get('defects') or []) if isinstance(x,str)][:5]
    defects+=critique
    _event(run_id,attempt,'orchestrator',{'checks':checks,'defects':defects,'review':review,'pack_id':pack_id})
    return {'pack_id':pack_id,'initial_customer_message':msg,'checks':checks,'defects':defects,'review':review,
            'artifact_path':('attempt-'+str(attempt)+'/'+artifact) if artifact else '',
            'message':answer[:1000],'unknown_materials':unknown}


def _repair(slug, old_pack, defects, project, run_id, attempt, meter):
    old=AP.candidate_root(slug,old_pack)
    response=_metered('You fix the CANDIDATE portable Agent Pack. Return JSON {"patches":['
        '{"path":"SYSTEM.md or SCENARIOS.yaml or skills/name.md or tests/name.yaml","content":"full replacement text"}],'
        '"tool_proposals":[{"name":"...","reason":"..."}]}. Up to 4 patches. '
        'No new executable tools or Python code execution; propose unsupported tools for human engineering. '
        'Preserve slug and working behavior. Only address observed defects.',
        json.dumps({'pack':_pack_context(old),'defects':defects,'scope':project['scope']},ensure_ascii=False)[:20000],meter)
    patches=response.get('patches') or []
    if not isinstance(patches,list) or not patches or len(patches)>4: raise ValueError('repair returned no usable patches')
    allowed={'SYSTEM.md','SCENARIOS.yaml'}
    for patch in patches:
        if not isinstance(patch,dict): raise ValueError('invalid patch')
        path=str(patch.get('path') or '')
        if path not in allowed and not (path.startswith(('skills/','tests/')) and path.endswith(('.md','.yaml'))):
            raise ValueError('repair tried to edit unsupported file')
        if not isinstance(patch.get('content'),str) or not 20<=len(patch['content'])<=14000:
            raise ValueError('patch size invalid')
    fork=AP.fork_candidate(slug,old_pack,'simulation '+run_id+' attempt '+str(attempt))
    try:
        for patch in patches: AP.write_file(slug,patch['path'],patch['content'],AP.candidate_root(slug,fork['pack_id']))
        test=AP.validate_root(slug,AP.candidate_root(slug,fork['pack_id']))
        if not test['ok']: raise ValueError('patched pack failed structural smoke: '+str(test['errors'] or test['smoke'])[:400])
    except Exception:
        # Keep failed revision visible for diagnosis, but never execute it.
        _event(run_id,attempt,'orchestrator',{'invalid_revision':fork['pack_id'],'patches':[p['path'] for p in patches]})
        raise
    _event(run_id,attempt,'orchestrator',{'revision_from':old_pack,'revision_to':fork['pack_id'],
        'patched_files':[p['path'] for p in patches], 'tool_proposals':response.get('tool_proposals') or []})
    return fork['pack_id']


@router.post('/{project_id}/simulation/start')
async def start(project_id:int,req:Request):
    if not _guard(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    body=await req.json(); file_ids=body.get('file_ids') or []
    if not isinstance(file_ids,list) or len(file_ids)>8 or any(not isinstance(x,str) for x in file_ids) or len(set(file_ids))!=len(file_ids):
        return JSONResponse({'ok':False,'error':'invalid uploaded file IDs'},400)
    try: attempts=int(body.get('max_attempts') or 3); budget=float(body.get('budget_usd') or 2)
    except (TypeError,ValueError): return JSONResponse({'ok':False,'error':'invalid limits'},400)
    if not 1<=attempts<=3 or not .01<=budget<=5:return JSONResponse({'ok':False,'error':'limits outside beta bounds'},400)
    c=db()
    try:
        with c.cursor() as cur:
            p,o=P._get(cur,project_id)
            if not p or not o or o['stage']!='prototype' or not P._policy_ok(P._analysis(p)):
                return JSONResponse({'ok':False,'error':'approved prototype analysis required'},409)
            plan=P._loads(o.get('proposal_json'),{});pkg=plan.get('candidate_package')
            if not isinstance(pkg,dict) or pkg.get('slug')!=o['agent_slug'] or pkg.get('status')!='draft':
                return JSONResponse({'ok':False,'error':'matching draft candidate required'},409)
            if set((pkg.get('tools') or {}).get('allow') or [])-S.SAFE_TOOLS:
                return JSONResponse({'ok':False,'error':'unsupported tools require separate runtime'},409)
            cur.execute("SELECT COUNT(*) n FROM market_agent_simulations WHERE project_id=%s AND status IN ('queued','running')",(project_id,))
            if cur.fetchone()['n']: return JSONResponse({'ok':False,'error':'simulation already running'},409)
            cur.execute('SELECT COUNT(*) n FROM market_agent_simulations WHERE project_id=%s',(project_id,))
            if cur.fetchone()['n']>=7:return JSONResponse({'ok':False,'error':'simulation limit reached'},409)
            if file_ids:
                cur.execute('SELECT file_id FROM market_sandbox_files WHERE project_id=%s AND file_id IN ('+','.join(['%s']*len(file_ids))+')',[project_id,*file_ids])
                if len(cur.fetchall())!=len(file_ids):return JSONResponse({'ok':False,'error':'unknown material file ID'},400)
            pack_id=str(body.get('pack_id') or '')
            if pack_id:
                try: AP.candidate_root(o['agent_slug'],pack_id)
                except Exception as exc:return JSONResponse({'ok':False,'error':str(exc)[:200]},400)
            else:
                # Upgrade retains existing skills and scenarios in a separate candidate branch.
                if o['route'] in ('upgrade','existing'):
                    draft=AP.create_candidate(o['agent_slug'],'marketplace simulation '+str(project_id))
                    root=AP.candidate_root(o['agent_slug'],draft['pack_id'])
                    AP.write_file(o['agent_slug'],'agent.yaml',yaml.safe_dump(pkg,allow_unicode=True,sort_keys=False),root)
                    AP.write_file(o['agent_slug'],'SYSTEM.md',pkg['brain'],root)
                else: draft=AP.create_draft_candidate(pkg,'marketplace simulation '+str(project_id))
                pack_id=draft['pack_id']
            run_id=str(uuid.uuid4())
            cur.execute('INSERT INTO market_agent_simulations(run_id,project_id,agent_slug,pack_id,status,input_text,file_ids_json,settings_json) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',
                        (run_id,project_id,o['agent_slug'],pack_id,'queued',str(body.get('input_text') or '')[:12000],json.dumps(file_ids),json.dumps({'max_attempts':attempts,'budget_usd':budget})))
    finally:c.close()
    return {'ok':True,'run_id':run_id,'pack_id':pack_id,'status':'queued'}


@router.get('/{project_id}/simulation')
def status(project_id:int,req:Request):
    if not _guard(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT run_id,agent_slug,pack_id,status,result_json,error_text,created_at FROM market_agent_simulations WHERE project_id=%s ORDER BY created_at DESC LIMIT 5',(project_id,))
            rows=cur.fetchall()
            for r in rows:
                r['result']=P._loads(r.pop('result_json'),{})
                if hasattr(r['created_at'],'isoformat'):r['created_at']=r['created_at'].isoformat()
            events=[]
            if rows:
                cur.execute('SELECT attempt,actor,payload_json,created_at FROM market_agent_simulation_events WHERE run_id=%s ORDER BY id LIMIT 150',(rows[0]['run_id'],))
                events=cur.fetchall()
                for e in events:
                    e['payload']=P._loads(e.pop('payload_json'),{})
                    if hasattr(e['created_at'],'isoformat'):e['created_at']=e['created_at'].isoformat()
    finally:c.close()
    return {'ok':True,'runs':rows,'raw_log':events}


@router.get('/{project_id}/simulation/{run_id}/raw-log')
def raw_log(project_id:int,run_id:str,req:Request):
    if not _guard(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT run_id,agent_slug,pack_id,status,result_json FROM market_agent_simulations WHERE project_id=%s AND run_id=%s',(project_id,run_id))
            row=cur.fetchone()
            if not row:return JSONResponse({'ok':False,'error':'simulation not found'},404)
            cur.execute('SELECT attempt,actor,payload_json,created_at FROM market_agent_simulation_events WHERE run_id=%s ORDER BY id',(run_id,))
            events=cur.fetchall()
    finally:c.close()
    for e in events:
        e['payload']=P._loads(e.pop('payload_json'),{})
        if hasattr(e['created_at'],'isoformat'):e['created_at']=e['created_at'].isoformat()
    row['result']=P._loads(row.pop('result_json'),{})
    return JSONResponse({'run':row,'events':events},headers={'Content-Disposition':'attachment; filename="fabra-simulation-'+run_id+'.json"'})


@router.post('/{project_id}/simulation/adopt')
async def adopt(project_id:int,req:Request):
    """Select the tested pack revision for a real sandbox run, with no publication."""
    if not _guard(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    b=await req.json(); run_id=str(b.get('run_id') or '')
    c=db()
    try:
        with c.cursor() as cur:
            p,o=P._get(cur,project_id,lock=True)
            if not o or o['stage']!='prototype':return JSONResponse({'ok':False,'error':'prototype required'},409)
            cur.execute("SELECT COUNT(*) n FROM market_sandbox_jobs WHERE project_id=%s AND status IN ('queued','running')",(project_id,))
            if cur.fetchone()['n']:return JSONResponse({'ok':False,'error':'sandbox run still active'},409)
            cur.execute('SELECT * FROM market_agent_simulations WHERE project_id=%s AND run_id=%s',(project_id,run_id))
            row=cur.fetchone()
            if not row or row['status']!='awaiting_qa':return JSONResponse({'ok':False,'error':'simulation must pass before adoption'},409)
            result=P._loads(row['result_json'],{}); pack_id=result.get('latest_pack_id')
            root=AP.candidate_root(o['agent_slug'],pack_id)
            validation=AP.validate_root(o['agent_slug'],root)
            if not validation['ok']:return JSONResponse({'ok':False,'error':'pack validation failed'},409)
            pkg=validation['package']
            if pkg['status']!='draft' or set((pkg.get('tools') or {}).get('allow') or [])-S.SAFE_TOOLS:
                return JSONResponse({'ok':False,'error':'candidate is not sandbox compatible'},409)
            plan=P._loads(o['proposal_json'],{})
            plan['candidate_package']=pkg
            plan['candidate_pack_id']=pack_id
            plan['simulation_run_id']=run_id
            plan['candidate_pack_sha256']=hashlib.sha256(AP.zip_bytes(o['agent_slug'],root)).hexdigest()
            cur.execute('UPDATE market_project_opportunities SET proposal_json=%s,smoke_json=%s,updated_at=NOW() WHERE project_id=%s',
                        (json.dumps(plan,ensure_ascii=False),'{}',project_id))
            cur.execute('INSERT INTO market_project_opportunity_events(project_id,stage,action,details_json) VALUES(%s,%s,%s,%s)',
                        (project_id,'prototype','simulation_adopted',json.dumps({'run_id':run_id,'pack_id':pack_id})))
    finally:c.close()
    return {'ok':True,'pack_id':pack_id,'candidate_revision':P._revision(pkg),'next':'run real sandbox on project materials'}


def worker_once():
    c=db();job=None
    try:
        with c.cursor() as cur:
            cur.execute("UPDATE market_agent_simulations SET status='failed',error_text='worker timeout',finished_at=NOW() WHERE status='running' AND started_at<NOW()-INTERVAL 15 MINUTE")
            cur.execute("SELECT run_id FROM market_agent_simulations WHERE status='queued' ORDER BY created_at LIMIT 5")
            for row in cur.fetchall():
                cur.execute("UPDATE market_agent_simulations SET status='running',started_at=NOW() WHERE run_id=%s AND status='queued'",(row['run_id'],))
                if cur.rowcount:
                    cur.execute('SELECT * FROM market_agent_simulations WHERE run_id=%s',(row['run_id'],))
                    job=cur.fetchone();break
    finally:c.close()
    if not job:return False
    try:
        settings=P._loads(job['settings_json'],{});meter={'calls':0,'usd':0.,'images':0,
            'budget_usd':settings['budget_usd'],'started':time.monotonic()}
        c=db()
        try:
            with c.cursor() as cur:
                cur.execute('SELECT p.title,p.description,o.proposal_json,o.materials_json,o.stage FROM market_projects p JOIN market_project_opportunities o ON o.project_id=p.id WHERE p.id=%s',(job['project_id'],))
                p=cur.fetchone()
        finally:c.close()
        if not p or p['stage']!='prototype':raise ValueError('project left prototype stage')
        project={'title':p['title'],'description':p['description'],'scope':P._loads(p['proposal_json'],{}).get('scope',''),
                 'materials':P._loads(p['materials_json'],[])}
        uploads=S._materials(job['project_id'],P._loads(job['file_ids_json'],[]),S._root(job['project_id'],job['run_id']))
        pack_id=job['pack_id']; attempts=[]; initial_msg=None
        for index in range(1,settings['max_attempts']+1):
            try:
                result=_simulate(job,index,pack_id,meter,uploads,project,initial_msg)
                initial_msg=result['initial_customer_message']
                attempts.append(result)
                if not result['defects'] or result['unknown_materials']:break
                if index<settings['max_attempts']:
                    pack_id=_repair(job['agent_slug'],pack_id,result['defects'],project,job['run_id'],index,meter)
            except Exception as exc:
                _event(job['run_id'],index,'orchestrator',{'error':str(exc)[:800],'pack_id':pack_id})
                attempts.append({'pack_id':pack_id,'defects':[str(exc)[:500]]})
                break
        state='awaiting_qa' if attempts and not attempts[-1]['defects'] else 'failed'
        result={'status':state,'attempts':attempts,'latest_pack_id':pack_id,'meter':{'calls':meter['calls'],'usd':meter['usd']},
                'note':'Dialogue is synthetic. Verify the real artifact and materials before a bid.'}
        error=''
    except Exception as exc:
        state='failed';error=str(exc)[:800];result={'status':state,'error':error}
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('UPDATE market_agent_simulations SET status=%s,result_json=%s,error_text=%s,finished_at=NOW() WHERE run_id=%s AND status=%s',
                        (state,json.dumps(result,ensure_ascii=False),error,job['run_id'],'running'))
    finally:c.close()
    return True
