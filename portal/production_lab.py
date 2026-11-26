"""JobLock MVP6 Production Lab.

Versioned agents, smoke/eval loop, failure inbox, financial ledger and budget guards.
Candidate versions never become production without an explicit publish call.
"""
from __future__ import annotations
import json, re, uuid, datetime
from pathlib import Path
import pymysql, yaml
import config as C
import engine as E
import agent_factory as AF
import pricing as P

DB=dict(C.DB,cursorclass=pymysql.cursors.DictCursor,autocommit=True)
def db(): return pymysql.connect(**DB)
def _json(x): return json.dumps(x,ensure_ascii=False)
def _load_json(s, default=None):
    try:return json.loads(s or '')
    except Exception:return default if default is not None else {}

def current_package(slug:str)->dict:
    return AF.load_package(slug)

def snapshot_version(slug:str, channel='production', note='snapshot')->dict:
    pkg=current_package(slug)
    version_id='VER-'+uuid.uuid4().hex[:12]
    c=db()
    try:
        with c.cursor() as cur:
            if channel=='production':
                cur.execute("UPDATE agent_versions SET channel='archived' WHERE agent_slug=%s AND channel='production'",(slug,))
            cur.execute("INSERT INTO agent_versions(version_id,agent_slug,channel,package_json,note) VALUES(%s,%s,%s,%s,%s)",
                        (version_id,slug,channel,_json(pkg),note[:500]))
    finally:c.close()
    return {'version_id':version_id,'agent_slug':slug,'channel':channel,'package':pkg}

def ensure_production_version(slug:str)->dict:
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM agent_versions WHERE agent_slug=%s AND channel='production' ORDER BY id DESC LIMIT 1",(slug,))
            r=cur.fetchone()
    finally:c.close()
    if r:return version_row(r)
    return snapshot_version(slug,'production','bootstrap from current agent package')

def version_row(r:dict)->dict:
    x=dict(r); x['package']=_load_json(x.pop('package_json',None),{})
    for k in ('created','published_at'):
        if hasattr(x.get(k),'isoformat'):x[k]=x[k].isoformat(timespec='seconds')
    return x

def list_versions(slug:str)->list[dict]:
    ensure_production_version(slug)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM agent_versions WHERE agent_slug=%s ORDER BY id DESC LIMIT 50",(slug,)); rows=cur.fetchall()
    finally:c.close()
    return [version_row(r) for r in rows]

def create_candidate(slug:str,pkg:dict,note='candidate')->dict:
    p=AF.validate_package(pkg)
    if p['slug']!=slug: raise ValueError('candidate slug mismatch')
    vid='VER-'+uuid.uuid4().hex[:12]
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("INSERT INTO agent_versions(version_id,agent_slug,channel,package_json,note) VALUES(%s,%s,'candidate',%s,%s)",(vid,slug,_json(p),note[:500]))
    finally:c.close()
    return {'version_id':vid,'agent_slug':slug,'channel':'candidate','package':p}

def get_version(version_id:str)->dict:
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM agent_versions WHERE version_id=%s",(version_id,)); r=cur.fetchone()
    finally:c.close()
    if not r: raise ValueError('version not found')
    return version_row(r)

def publish_version(version_id:str)->dict:
    v=get_version(version_id); slug=v['agent_slug']
    smoke_result=run_smoke(slug,v['package'])
    if not smoke_result['passed']:
        raise ValueError('candidate failed smoke tests')
    # archive current package before overwrite
    try:snapshot_version(slug,'archived','automatic pre-publish snapshot')
    except Exception:pass
    AF.publish(v['package'],overwrite=True)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("UPDATE agent_versions SET channel='archived' WHERE agent_slug=%s AND channel='production'",(slug,))
            cur.execute("UPDATE agent_versions SET channel='production',published_at=NOW() WHERE version_id=%s",(version_id,))
    finally:c.close()
    return {'ok':True,'production':version_id,'smoke':smoke_result}

def rollback(version_id:str)->dict:
    # rollback is deliberately the same guarded publish operation
    return publish_version(version_id)

def _tool_ids(pkg):
    return ((pkg.get('tools') or {}).get('allow') or [])

def run_smoke(slug:str,pkg:dict|None=None)->dict:
    p=AF.validate_package(pkg or current_package(slug))
    checks=[]
    def add(name,ok,detail=''):
        checks.append({'name':name,'ok':bool(ok),'detail':str(detail)[:500]})
    add('dsl.validate',True,f"schema v{p.get('schema_version')}")
    add('pipeline.nonempty',bool(p.get('pipeline')),f"{len(p.get('pipeline') or [])} steps")
    ids=[s.get('id') for s in p.get('pipeline') or []]
    add('pipeline.unique_ids',len(ids)==len(set(ids)),','.join(ids))
    try:
        import tool_registry as TR
        known={x['id'] for x in TR.manifest(include_sandbox=p.get('status')=='draft')}; missing=[x for x in _tool_ids(p) if x not in known]
        add('tools.registered',not missing,', '.join(missing) if missing else 'all registered')
    except Exception as ex:add('tools.registered',False,ex)
    try:
        cat=AF.model_map(False)
        candidates=[]
        for cfg in (p.get('routing') or {}).get('classes',{}).values(): candidates += cfg.get('candidates') or []
        missing=[x for x in candidates if cat and x not in cat]
        add('models.available',not missing,', '.join(missing[:8]) if missing else 'catalog ok')
    except Exception as ex:add('models.available',False,ex)
    try:
        est=AF.estimate(p); add('pricing.estimate',est.get('cost_rub',0)>=0,f"COGS ≈ {est.get('cost_rub')} ₽")
    except Exception as ex:add('pricing.estimate',False,ex)
    interaction=p.get('interaction') or {}
    add('interaction.no_loop',int(interaction.get('max_questions') or 0)<=1,'max_questions <= 1')
    passed=all(x['ok'] for x in checks)
    run_id='SMK-'+uuid.uuid4().hex[:12]
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("INSERT INTO agent_eval_runs(run_id,agent_slug,kind,passed,score,result_json) VALUES(%s,%s,'smoke',%s,%s,%s)",
                        (run_id,slug,1 if passed else 0,100 if passed else round(100*sum(x['ok'] for x in checks)/max(1,len(checks)),2),_json({'checks':checks})))
    finally:c.close()
    return {'run_id':run_id,'passed':passed,'score':round(100*sum(x['ok'] for x in checks)/max(1,len(checks)),2),'checks':checks}

def list_eval_cases(slug:str)->list[dict]:
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM agent_eval_cases WHERE agent_slug=%s AND active=1 ORDER BY id DESC",(slug,)); rows=cur.fetchall()
    finally:c.close()
    for r in rows:
        r['expect']=_load_json(r.pop('expect_json',None),{})
        if hasattr(r.get('created'),'isoformat'):r['created']=r['created'].isoformat(timespec='seconds')
    return rows

def create_eval_case(slug:str,input_text:str,expect:dict|None=None,source_order='',title='')->dict:
    eid='EVAL-'+uuid.uuid4().hex[:12]
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("INSERT INTO agent_eval_cases(eval_id,agent_slug,title,input_text,expect_json,source_order,active) VALUES(%s,%s,%s,%s,%s,%s,1)",
                        (eid,slug,(title or input_text[:90])[:190],input_text,_json(expect or {}),source_order[:40]))
    finally:c.close()
    return {'eval_id':eid}

def _run_case(pkg:dict, case:dict)->dict:
    p=AF.validate_package(pkg)
    model=AF.choose_model(p,'standard')
    prov,real,_=E.route_model(model)
    prompt=str(case.get('input_text') or '')
    out=E.complete(prov,real,[{'role':'system','content':p['brain']+'\nВыполни задачу сразу. Не раскрывай скрытые рассуждения.'},{'role':'user','content':prompt}],max_tokens=2200)
    ex=case.get('expect') or {}
    assertions=[]
    def a(name,ok,detail=''): assertions.append({'name':name,'ok':bool(ok),'detail':detail})
    n=len(out)
    if ex.get('min_chars') is not None:a('min_chars',n>=int(ex['min_chars']),str(n))
    if ex.get('max_chars') is not None:a('max_chars',n<=int(ex['max_chars']),str(n))
    if ex.get('no_clarification'):
        low=out.lower(); bad=('уточните','подскажите, пожалуйста','для кого пишем','какой регион')
        a('no_clarification',not any(x in low for x in bad),out[:160])
    for s in ex.get('must_contain') or []:a('contains:'+s,str(s).lower() in out.lower(),'')
    for s in ex.get('must_not_contain') or []:a('not_contains:'+s,str(s).lower() not in out.lower(),'')
    if not assertions:a('nonempty',len(out.strip())>20,str(n))
    passed=all(x['ok'] for x in assertions)
    return {'passed':passed,'score':round(100*sum(x['ok'] for x in assertions)/len(assertions),2),'output':out[:12000],'assertions':assertions,'model':real}

def run_evals(slug:str,version_id:str='')->dict:
    pkg=get_version(version_id)['package'] if version_id else current_package(slug)
    cases=list_eval_cases(slug)
    results=[]
    for case in cases[:30]:
        try:r=_run_case(pkg,case)
        except Exception as ex:r={'passed':False,'score':0,'output':'','assertions':[{'name':'runtime','ok':False,'detail':str(ex)}]}
        results.append({'eval_id':case['eval_id'],'title':case['title'],**r})
    score=round(sum(x['score'] for x in results)/len(results),2) if results else 100.0
    passed=all(x['passed'] for x in results) if results else True
    rid='EVR-'+uuid.uuid4().hex[:12]
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("INSERT INTO agent_eval_runs(run_id,agent_slug,version_id,kind,passed,score,result_json) VALUES(%s,%s,%s,'semantic',%s,%s,%s)",
                        (rid,slug,version_id,1 if passed else 0,score,_json({'results':results})))
    finally:c.close()
    return {'run_id':rid,'passed':passed,'score':score,'cases':results}

def feedback(order_number:str,rating:int,reason:str='',note:str='')->dict:
    rating=max(1,min(5,int(rating)))
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("INSERT INTO job_feedback(order_number,rating,reason,note) VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE rating=VALUES(rating),reason=VALUES(reason),note=VALUES(note),updated=NOW()",(order_number,rating,reason[:64],note[:1000]))
    finally:c.close()
    return {'ok':True}

def failures(limit=100)->list[dict]:
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("""SELECT o.number,o.job,o.status,o.result,o.created,COALESCE(f.rating,0) rating,COALESCE(f.reason,'') reason,COALESCE(f.note,'') feedback
                         FROM orders o LEFT JOIN job_feedback f ON f.order_number=o.number
                         WHERE o.status='failed' OR (f.rating>0 AND f.rating<=2)
                         ORDER BY o.id DESC LIMIT %s""",(int(limit),)); rows=cur.fetchall()
    finally:c.close()
    for r in rows:
        if hasattr(r.get('created'),'isoformat'):r['created']=r['created'].isoformat(timespec='seconds')
    return rows

def eval_from_job(number:str,reason='regression')->dict:
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT number,job,payload,amount FROM orders WHERE number=%s",(number,)); r=cur.fetchone()
    finally:c.close()
    if not r:raise ValueError('order not found')
    payload=_load_json(r.get('payload'),{}) if isinstance(r.get('payload'),str) else (r.get('payload') or {})
    text=''
    for k in ('text','description','task','title'):
        if payload.get(k): text=str(payload[k]); break
    expect={'no_clarification':True}
    return create_eval_case(r['job'],text or 'Повтори задачу из заказа '+number,expect,number,reason)

def optimize(slug:str)->dict:
    prod=ensure_production_version(slug); pkg=prod['package']
    cases=list_eval_cases(slug)
    bad=[x for x in failures(50) if x.get('job')==slug]
    context={'bad_orders':bad[:12],'eval_cases':cases[:20]}
    system='''Ты JobLock Agent Optimizer. Улучши существующий Agent DSL package по реальным regression cases. Верни ТОЛЬКО полный JSON package. Не меняй slug. Не добавляй несуществующие tools. Сохраняй обратную совместимость. Главная цель: выше pass rate, меньше лишних уточнений, ниже стоимость без потери качества.'''
    prov,real,_=E.route_model(C.FACTORY_MODEL or C.DEFAULT_MODEL)
    raw=E.complete(prov,real,[{'role':'system','content':system},{'role':'user','content':'CURRENT PACKAGE:\n'+_json(pkg)+'\n\nFAILURES/EVALS:\n'+_json(context)}],max_tokens=6000)
    txt=raw.strip(); txt=re.sub(r'^```(?:json)?\s*|\s*```$','',txt,flags=re.S)
    candidate=AF.validate_package(json.loads(txt))
    if candidate['slug']!=slug:raise ValueError('optimizer changed slug')
    v=create_candidate(slug,candidate,'generated by Agent Optimizer using real failures/evals')
    v['smoke']=run_smoke(slug,candidate); v['optimizer_model']=real
    return v

def test_registry()->dict:
    path=C.DATA_DIR/'agent-test-registry.json'
    try: data=_load_json(path.read_text(encoding='utf-8'),{})
    except Exception: data={}
    return data if isinstance(data,dict) else {'version':1,'agents':[]}

def _write_batch(batch_id:str, data:dict)->dict:
    d=C.DATA_DIR/'test-runs'; d.mkdir(parents=True,exist_ok=True)
    p=d/(batch_id+'.json'); p.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
    data['report_path']=str(p); return data

def run_smoke_all()->dict:
    reg=test_registry(); rows=[x for x in (reg.get('agents') or []) if x.get('active',True)]
    batch_id='BATCH-SMK-'+uuid.uuid4().hex[:12]; results=[]
    for row in rows:
        slug=str(row.get('slug') or '')
        try:
            r=run_smoke(slug); results.append({'slug':slug,'title':row.get('title',''),'status':'passed' if r.get('passed') else 'failed','smoke':r,'chat_exercised':False,'chat_status':'unexercised','chat_reason':'static smoke batch does not spend provider budget'})
        except Exception as ex:
            results.append({'slug':slug,'title':row.get('title',''),'status':'failed','smoke':{'passed':False,'score':0,'checks':[{'name':'runner','ok':False,'detail':str(ex)}]},'chat_exercised':False,'chat_status':'unexercised','chat_reason':'static smoke failed'})
    counts={k:sum(1 for x in results if x['status']==k) for k in ('passed','failed','blocked')}
    counts['unexercised_chat']=sum(1 for x in results if x['chat_status']=='unexercised')
    report={'batch_id':batch_id,'kind':'smoke-all','registry_count':len(rows),'counts':counts,'results':results,'created':datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')}
    return _write_batch(batch_id,report)

def list_test_batches(limit=20)->list[dict]:
    d=C.DATA_DIR/'test-runs'
    if not d.exists(): return []
    out=[]
    for p in sorted(d.glob('BATCH-*.json'),key=lambda x:x.stat().st_mtime,reverse=True)[:int(limit)]:
        try: out.append(json.loads(p.read_text(encoding='utf-8')))
        except Exception: pass
    return out

def get_test_batch(batch_id:str)->dict:
    p=C.DATA_DIR/'test-runs'/(str(batch_id)+'.json')
    if not p.is_file(): raise ValueError('batch not found')
    return json.loads(p.read_text(encoding='utf-8'))

def budget_policy(slug:str)->dict:
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM agent_budget_policy WHERE agent_slug=%s",(slug,)); r=cur.fetchone()
    finally:c.close()
    return dict(r) if r else {'agent_slug':slug,'max_retail_rub':500.0,'max_provider_rub':150.0,'max_model_calls':40,'max_tool_calls':60,'max_runtime_sec':900}

def usage_from_log(number:str)->dict:
    d=E.order_dir(number); provider_usd=0.0; calls=0
    p=d/'log.jsonl'
    if p.exists():
        for ln in p.read_text(encoding='utf-8',errors='ignore').splitlines():
            try:r=json.loads(ln)
            except Exception:continue
            if (r.get('tok_in') or r.get('tok_out') or r.get('cost_usd')) and r.get('type') in ('step','usage','followup'):
                provider_usd+=float(r.get('cost_usd') or 0); calls+=1
    return {'provider_rub':provider_usd*C.RUB_PER_USD,'model_calls':calls}

def check_budget(number:str,slug:str)->dict:
    pol=budget_policy(slug); u=usage_from_log(number)
    # retail approximation uses agent markup; exact retail remains pricing.order_totals
    retail=u['provider_rub']*float(P.agent_rule(slug).get('agent_markup') or 1)*float(__import__('os').getenv('JOBLOCK_DEFAULT_MODEL_MARKUP','3'))
    ok=(u['provider_rub']<float(pol['max_provider_rub']) and retail<float(pol['max_retail_rub']) and u['model_calls']<int(pol['max_model_calls']))
    return {'ok':ok,'usage':{**u,'retail_estimate_rub':round(retail,2)},'policy':{k:(float(v) if hasattr(v,'as_tuple') else v) for k,v in pol.items()}}

def reconcile_order(number:str)->dict:
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT job,amount FROM orders WHERE number=%s",(number,)); row=cur.fetchone()
    finally:c.close()
    if not row:return {'ok':False}
    u=usage_from_log(number); ar=P.agent_rule(row['job']); mr=float(__import__('os').getenv('JOBLOCK_DEFAULT_MODEL_MARKUP','3'))
    # Reconcile against the explicit Fabra product price, not provider COGS.
    retail=float(row.get('amount') or 0) if float(row.get('amount') or 0)>0 else (max(u['provider_rub']*mr*float(ar.get('agent_markup') or 1),float(ar.get('min_charge_rub') or 0)) if u['provider_rub'] else 0)
    entries=[('provider_cost',-round(u['provider_rub'],4),'Provider COGS'),('retail_charge',round(retail,2),'Customer charge')]
    c=db()
    try:
        with c.cursor() as cur:
            for kind,amount,note in entries:
                cur.execute("INSERT IGNORE INTO financial_ledger(entry_key,order_number,kind,amount_rub,note) VALUES(%s,%s,%s,%s,%s)",(f'{number}:{kind}',number,kind,amount,note))
    finally:c.close()
    return {'ok':True,'provider_rub':round(u['provider_rub'],4),'retail_rub':round(retail,2)}

def dashboard(slug:str)->dict:
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT COUNT(*) jobs,SUM(status IN ('done','paid')) completed,SUM(status='failed') failed,AVG(CASE WHEN status IN ('done','paid') THEN amount END) avg_amount FROM orders WHERE job=%s",(slug,)); m=cur.fetchone() or {}
            cur.execute("SELECT AVG(rating) avg_rating,SUM(rating<=2) bad_ratings FROM job_feedback f JOIN orders o ON o.number=f.order_number WHERE o.job=%s",(slug,)); fb=cur.fetchone() or {}
            cur.execute("SELECT COALESCE(SUM(CASE WHEN kind='retail_charge' THEN amount_rub ELSE 0 END),0) revenue,COALESCE(-SUM(CASE WHEN kind='provider_cost' THEN amount_rub ELSE 0 END),0) cogs FROM financial_ledger l JOIN orders o ON o.number=l.order_number WHERE o.job=%s",(slug,)); fin=cur.fetchone() or {}
            cur.execute("SELECT run_id,kind,passed,score,created FROM agent_eval_runs WHERE agent_slug=%s ORDER BY id DESC LIMIT 8",(slug,)); runs=cur.fetchall()
    finally:c.close()
    for r in runs:
        if hasattr(r.get('created'),'isoformat'):r['created']=r['created'].isoformat(timespec='seconds')
    conv=(float(m.get('completed') or 0)/max(1,float(m.get('jobs') or 0)))*100
    return {'agent':slug,'metrics':{'jobs':int(m.get('jobs') or 0),'completed':int(m.get('completed') or 0),'failed':int(m.get('failed') or 0),'success_rate':round(conv,1),'avg_rating':round(float(fb.get('avg_rating') or 0),2),'revenue_rub':round(float(fin.get('revenue') or 0),2),'cogs_rub':round(float(fin.get('cogs') or 0),2)},'versions':list_versions(slug),'eval_runs':runs,'budget':budget_policy(slug),'rollout':rollout(slug)}

def rollout(slug:str)->dict:
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM agent_rollouts WHERE agent_slug=%s",(slug,)); r=cur.fetchone()
    finally:c.close()
    return dict(r) if r else {'agent_slug':slug,'candidate_version_id':'','percent':0,'enabled':0}

def set_rollout(slug:str,version_id:str,percent:int)->dict:
    percent=max(0,min(100,int(percent)))
    if version_id:
        v=get_version(version_id)
        if v['agent_slug']!=slug: raise ValueError('candidate belongs to another agent')
        if v['channel']=='production': percent=0
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("INSERT INTO agent_rollouts(agent_slug,candidate_version_id,percent,enabled) VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE candidate_version_id=VALUES(candidate_version_id),percent=VALUES(percent),enabled=VALUES(enabled)",(slug,version_id,percent,1 if version_id and percent>0 else 0))
    finally:c.close()
    return rollout(slug)

def resolve_package(slug:str,order_number:str)->tuple[dict,str]:
    """Deterministic canary assignment per order. Returns (package, channel)."""
    import hashlib
    r=rollout(slug)
    if r.get('enabled') and r.get('candidate_version_id') and int(r.get('percent') or 0)>0:
        bucket=int(hashlib.sha1((slug+'|'+order_number).encode()).hexdigest()[:8],16)%100
        if bucket < int(r['percent']):
            try:return get_version(r['candidate_version_id'])['package'],'candidate'
            except Exception:pass
    return current_package(slug),'production'

def compare_candidate(slug:str,version_id:str)->dict:
    prod=ensure_production_version(slug)
    p=run_evals(slug,prod['version_id'])
    c=run_evals(slug,version_id)
    return {'production':{'version_id':prod['version_id'],'score':p['score'],'passed':p['passed']},'candidate':{'version_id':version_id,'score':c['score'],'passed':c['passed']},'delta_score':round(c['score']-p['score'],2)}
