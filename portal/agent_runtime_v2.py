

"""Fabra Agent Runtime v2: bounded ReAct-style tool loop with memory, RAG and routing.
The model never gets arbitrary execution; every tool call is validated against the agent package allowlist.
"""
from __future__ import annotations

def _ask_from_task(od):
    """Вопрос заказчику — про это задание, а не про шаблонную фотографию.

    Раньше на всех, у кого агент media-image, штамповалось «Пришлите
    исходное фото». Клиент с заданием «заполнить договор» получал вопрос
    не по делу. Собираем вопрос из сути заказа; нечего собирать — отдаём
    пустую строку и заказ в очередь не попадает.
    """
    od = od or {}
    title = str(od.get('title') or '').strip()
    desc = str(od.get('description') or '').strip()
    if not title and not desc:
        return ''
    core = ''
    for part in desc.replace('!', '.').replace('?', '.').replace('\n', '.').split('.'):
        part = part.strip()
        if len(part) > 30:
            core = part
            break
    if len(core) > 150:
        core = core[:150].rsplit(' ', 1)[0]
    if core:
        return ('Уточните, пожалуйста, детали по задаче «%s»: %s — что именно '
                'нужно на выходе и в каком формате?') % ((title or 'б названия')[:80], core)
    return ('Уточните, пожалуйста, детали по задаче «%s»: что именно нужно '
            'на выходе и в каком формате?') % title[:80]
import json,re,time,uuid
import engine as E
import workspace_core as W
import tool_registry as TR
import agent_memory as MEM
import rag_store as RAG

def _json_obj(raw:str):
    txt=(raw or '').strip(); txt=re.sub(r'^```(?:json)?\s*|\s*```$','',txt,flags=re.S)
    try:return json.loads(txt)
    except Exception:
        m=re.search(r'\{.*\}',txt,re.S)
        if m:return json.loads(m.group(0))
        raise

def _workspace_context(number:str):
    ws=W.get_workspace(number)
    if not ws:return {'files':[],'artifacts':[]}
    root=W.workspace_dir(ws['workspace_id'])
    files=[]
    for base in ('uploads','repo','artifacts/generated'):
        p=root/base
        if p.exists():
            for f in sorted(p.rglob('*'))[:120]:
                if f.is_file(): files.append({'path':str(f.relative_to(root)),'size':f.stat().st_size})
    try: arts=W.get_workspace_snapshot(number).get('artifacts',[])
    except Exception: arts=[]
    return {'files':files,'artifacts':arts}

def _run_single_image_refine(number:str, instruction:str, context:dict):
    """One provider call for a result-refine message; never loop the planner."""
    root=W.workspace_dir(W.get_workspace(number)['workspace_id'])
    candidates=[]
    for base in (root/'artifacts'/'generated', root/'uploads'):
        if base.exists(): candidates.extend(x for x in base.rglob('*') if x.is_file() and x.suffix.lower() in {'.jpg','.jpeg','.png','.webp'})
    if not candidates: raise RuntimeError('исходное изображение не найдено в workspace')
    src=max(candidates,key=lambda x:x.stat().st_mtime)
    rel=str(src.relative_to(root))
    prompt='Выполни только эту пользовательскую доработку: '+str(instruction).strip()+'. Сохрани все остальные детали изображения без изменений.'
    W.emit(number,'runtime.tool','Выполняю доработку изображения',{'tool':'image.edit','turn':0,'refine':True},visibility='public',source='runtime-v2')
    result=TR.execute(number,'image.edit',{'input':rel,'prompt':prompt,'filename':'refined.jpg'})
    if not result.get('ok'): raise RuntimeError(str(result))
    text='Доработка выполнена. Результат готов.'
    E.agent_say(number,text)
    st=E.get_state(E.order_dir(number)); final={**st,'status':'done','progress':100,'final':text,'runtime_v2':{'turn':1,'trace':[{'turn':0,'route':'refine-fast-path','action':'tool+finish','tool':'image.edit'}]}}
    E.save_state(E.order_dir(number),final); E.update_orders_status(number,'done')
    W.emit(number,'job.completed','Доработка завершена',{'tool':'image.edit','refine':True},visibility='public',source='runtime-v2')
    return final

def _routing(pkg:dict, turn:int, tool_observations:list):
    rt=pkg.get('runtime') or {}; cls='standard'
    if turn==0: cls=str(rt.get('planner_class') or 'standard')
    if len(tool_observations)>=3: cls='premium'
    if E.C.FORCE_DEFAULT_MODEL:
        return str(E.C.DEFAULT_MODEL),cls
    routing=(pkg.get('routing') or {}).get('classes') or {}
    candidates=(routing.get(cls) or {}).get('candidates') or []
    if not candidates:
        candidates=(routing.get('standard') or {}).get('candidates') or []
    return str(candidates[0] if candidates else E.C.DEFAULT_MODEL),cls

def _policy_prompt(agent:dict, od:dict, pkg:dict, context:dict, memories:list, rag:list, observations:list, scenario:dict|None):
    allowed=((pkg.get('tools') or {}).get('allow') or [])
    specs=[x for x in TR.manifest() if x['id'] in allowed]
    interaction=pkg.get('interaction') or {}
    scenario_txt=json.dumps(scenario or {},ensure_ascii=False)[:5000]
    skill_rows=E.agent_skills(str(od.get('slug') or agent.get('slug') or pkg.get('slug') or ''))
    skill_txt="\n\n".join(f"### {row['name']}\n{row['content']}" for row in skill_rows)[:16000]
    return f"""Ты управляющий runtime специализированного агента Fabra. Твоя задача — НЕ болтать, а довести работу до результата через разрешённые инструменты.

СПЕЦИАЛИЗАЦИЯ:
{str(pkg.get('brain') or agent.get('role') or '')[:9000]}

НАВЫКИ АГЕНТА (операторские инструкции, сохранённые в пакете агента):
{skill_txt or 'Дополнительные skills не заданы.'}

ЗАДАЧА:
{str(od.get('description') or '')[:6000]}

РАЗРЕШЕННЫЕ ИНСТРУМЕНТЫ:
{json.dumps(specs,ensure_ascii=False)[:12000]}

WORKSPACE:
{json.dumps(context,ensure_ascii=False)[:12000]}

ПАМЯТЬ ПОЛЬЗОВАТЕЛЯ/ПРОЕКТА:
{json.dumps(memories,ensure_ascii=False)[:6000]}

RAG:
{json.dumps(rag,ensure_ascii=False)[:10000]}

НАБЛЮДЕНИЯ ИНСТРУМЕНТОВ:
{json.dumps(observations[-8:],ensure_ascii=False)[:14000]}

SCENARIO OVERRIDE:
{scenario_txt}

Верни ТОЛЬКО один JSON-объект одного из типов:
1) {{"action":"tool","tool":"allowed.id","args":{{...}},"message":"короткий публичный статус"}}
2) {{"action":"ask","message":"один действительно обязательный вопрос","choices":["...","..."]}}
3) {{"action":"finish","message":"короткий итог пользователю","memory":"необязательный полезный факт о проекте"}}

Правила:
- Если инструмент нужен — ВЫЗОВИ его, не описывай как ты якобы его вызовешь.
- Не придумывай пути: бери их из WORKSPACE.
- После tool result оцени результат и выбери следующий tool либо finish.
- ask только если без ответа физически нельзя продолжить; max_questions={int(interaction.get('max_questions') or 1)}.
- Не раскрывай chain-of-thought. Публичный message — максимум одна короткая фраза.
- Для генерации/редактирования изображения используй image.edit/image.generate, а не текстовую имитацию результата.
- finish разрешён только когда задача реально выполнена или инструмент честно сообщил adapter_required/ошибку.
"""

def _scenario_matches(trigger:dict, text:str):
    contains=[str(x).lower() for x in (trigger.get('contains') or trigger.get('keywords') or [])]
    excludes=[str(x).lower() for x in (trigger.get('exclude') or [])]
    if excludes and any(x in text for x in excludes): return False
    return (not contains) or any(x in text for x in contains)

def load_scenario(agent_slug:str, od:dict, instruction:str|None=None):
    """Portable SCENARIOS.yaml first, DB overrides second for compatibility."""
    text=' '.join(x for x in [str(instruction or ''),str(od.get('description') or ''),str(od.get('title') or '')] if x).lower()
    try:
        import yaml
        p=E.AGENTS_DIR/agent_slug/'SCENARIOS.yaml'
        if p.exists():
            doc=yaml.safe_load(p.read_text(encoding='utf-8')) or {}
            for sc in (doc.get('scenarios') or []):
                if not isinstance(sc,dict) or sc.get('active',True) is False: continue
                trig=sc.get('when') or sc.get('trigger') or {}
                if _scenario_matches(trig if isinstance(trig,dict) else {},text):
                    return {'id':str(sc.get('id') or 'pack-scenario'),'name':str(sc.get('name') or sc.get('id') or 'Pack scenario'),'graph':sc.get('flow') or sc.get('graph') or sc.get('instructions') or sc,'source':'pack'}
    except Exception as ex:
        try:E.log_line(E.order_dir(str(od.get('number') or '')),type='runtime.scenario_pack_error',error=str(ex))
        except Exception:pass
    c=E.db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT scenario_id,name,trigger_json,graph_json FROM agent_scenarios WHERE agent_slug=%s AND active=1 ORDER BY id DESC LIMIT 20',(agent_slug,))
            rows=cur.fetchall() or []
    finally:c.close()
    for r in rows:
        try: trig=json.loads(r.get('trigger_json') or '{}')
        except Exception: trig={}
        if _scenario_matches(trig,text):
            try: graph=json.loads(r.get('graph_json') or '{}')
            except Exception: graph={}
            return {'id':r.get('scenario_id'),'name':r.get('name'),'graph':graph,'source':'db'}
    return None



def _scenario_fast_path(scenario:dict|None, context:dict, instruction:str=''):
    """Return a declarative direct tool decision when the scenario can safely skip planner LLM.
    Fast paths are opt-in in SCENARIOS.yaml and are intended for deterministic happy paths.
    """
    if not scenario or not isinstance(scenario.get('graph'),dict): return None
    fp=scenario['graph'].get('fast_path')
    if not isinstance(fp,dict) or fp.get('enabled',True) is False: return None
    files=context.get('files') or []
    if fp.get('requires_input',False) and not files: return None
    tool=str(fp.get('tool') or '').strip()
    if not tool: return None
    args=dict(fp.get('args') or {})
    primary=''
    for f in files:
        path=str(f.get('path') or '')
        if path.startswith('uploads/'):
            primary=path; break
    if not primary and files: primary=str(files[0].get('path') or '')
    all_inputs=[str(f.get('path') or '') for f in files if str(f.get('path') or '').startswith('uploads/')]
    def subst(v):
        if v=='$all_inputs': return all_inputs
        if isinstance(v,str): return v.replace('$primary_input',primary).replace('$instruction',instruction)
        if isinstance(v,list): return [subst(x) for x in v]
        if isinstance(v,dict): return {k:subst(x) for k,x in v.items()}
        return v
    return {
        'tool':tool,
        'args':subst(args),
        'message':str(fp.get('message') or ''),
        'finish_on_success':bool(fp.get('finish_on_success',False)),
        'finish_message':str(fp.get('finish_message') or 'Готово.'),
    }

def run(number:str, instruction:str|None=None, continuation:bool=False):
    d=E.order_dir(number); od=E.load_json(d/'order.json',{})
    agent=E.find_agent(od.get('slug') or '')
    if not agent: raise RuntimeError('agent not found')
    pkg=agent.get('package') or {}; rt=pkg.get('runtime') or {}
    max_turns=max(1,min(20,int(rt.get('max_turns') or 8)))
    allowed=set(((pkg.get('tools') or {}).get('allow') or [])); TR.validate_tool_ids(list(allowed))
    if instruction:
        try:
            with E.order_conv(number).open('a',encoding='utf-8') as f: f.write(json.dumps({'ts':E.now(),'sender':'client','text':instruction},ensure_ascii=False)+'\n')
        except Exception: pass
    task=(instruction or od.get('description') or od.get('title') or '').strip()
    context=_workspace_context(number)
    memories=MEM.recall(number,od.get('slug',''),task,6) if (rt.get('memory',True) is not False) else []
    rag=RAG.retrieve(od.get('slug',''),task,6) if (rt.get('rag',True) is not False) else []
    scenario=load_scenario(od.get('slug',''),od,task)
    if continuation and instruction and 'image.edit' in allowed:
        return _run_single_image_refine(number,instruction,context)
    # All image media agents share one deterministic flow: an uploaded source plus
    # the user's selected preset goes directly to image.edit. Do not ask a reasoning
    # model to infer this repeatable tool call; short decision budgets can return only
    # hidden reasoning and no content, which previously failed paid generations.
    ui=pkg.get('ui') or {}
    media_image=ui.get('template')=='media' and ((ui.get('input') or {}).get('mode')=='image')
    has_upload=any(str(f.get('path') or '').startswith('uploads/') for f in (context.get('files') or []))
    if media_image and not has_upload:
        run_id='AR-'+uuid.uuid4().hex[:12]
        E.agent_say(number,'Пришлите исходное фото — без него генерацию запустить нельзя.')
        W.emit(number,'runtime.waiting','Ожидаю исходное фото',{'required_input':'image'},visibility='public',source='runtime-v2')
        _q=_ask_from_task(od) or ''
        if _q:
            E.save_state(d,{**E.get_state(d),'status':'needinfo','progress':5,'clarify_question':_q,'runtime_v2':{'run_id':run_id,'turn':0,'waiting':'input'}})
        return E.get_state(d)
    if media_image and not scenario and has_upload and 'image.edit' in allowed:
        safe_slug=''.join(ch if ch.isalnum() or ch in '-_' else '-' for ch in str(od.get('slug') or 'image'))
        scenario={'id':'generic-media-image','name':'Единый фото-flow','graph':{'fast_path':{
            'enabled':True,'requires_input':True,'tool':'image.edit',
            'message':'Обрабатываю изображение…','finish_on_success':True,
            'finish_message':'Готово. Результат уже в рабочем пространстве.',
            'args':{'input':'$primary_input','prompt':'$instruction\n\nСпециализация агента: '+str(pkg.get('brain') or ''),'filename':safe_slug+'.jpg'}}},'source':'generic-flow'}
    if od.get('slug')=='logo-creator' and not scenario and 'image.generate' in allowed:
        scenario={'id':'generic-logo-flow','name':'Вариант логотипа через Grok','graph':{'fast_path':{
            'enabled':True,'requires_input':False,'tool':'image.generate',
            'message':'Создаю вариант логотипа через Grok Imagine…','finish_on_success':True,
            'finish_message':'Вариант логотипа готов. Результат уже в рабочем пространстве.',
            'args':{'prompt':'$instruction\n\nСоздай профессиональный оригинальный логотип на чистом фоне, пригодный для использования в брендинге. Покажи один цельный знак и аккуратную типографику; не добавляй водяные знаки и лишний текст. Специализация агента: '+str(pkg.get('brain') or ''),'filename':'logo-variant.jpg'}}},'source':'generic-logo-flow'}
    observations=[]; trace=[]; asked=0; run_id='AR-'+uuid.uuid4().hex[:12]
    st=E.get_state(d); E.save_state(d,{**st,'status':'running','progress':5,'runtime_v2':{'run_id':run_id,'turn':0}})
    W.emit(number,'runtime.started','Агент начал работу',{'runtime':'v2','run_id':run_id,'scenario':scenario and scenario.get('name')},visibility='public',source='runtime-v2')

    # Opt-in deterministic happy path: skip planner/finalizer LLM when scenario already
    # knows exactly which tool to call and the required workspace input exists.
    # A follow-up from the result/refine control must reach the provider with
    # the current instruction; never replay the original deterministic preset.
    fast=None if continuation else _scenario_fast_path(scenario,context,task)
    if fast and fast['tool'] in allowed:
        tool=fast['tool']; started=time.perf_counter()
        W.emit(number,'runtime.fast_path','Быстрый сценарий',{'tool':tool,'scenario':scenario and scenario.get('name')},visibility='private',source='runtime-v2')
        W.emit(number,'runtime.tool',fast['message'] or TR.REGISTRY[tool]['description'],{'tool':tool,'turn':0,'fast_path':True},visibility='public',source='runtime-v2')
        try:
            result=TR.execute(number,tool,fast['args'])
        except Exception as ex:
            result={'ok':False,'error':str(ex)}
        elapsed_ms=int((time.perf_counter()-started)*1000)
        E.log_line(d,type='runtime.fast_path_result',run_id=run_id,tool=tool,elapsed_ms=elapsed_ms,ok=bool(result.get('ok')),result={k:v for k,v in result.items() if k not in ('probe',)})
        if result.get('provider_cost_usd') is not None:
            W.emit(number,'provider.completed','Grok Imagine: технический ответ',{'provider':'xAI','model':'grok-imagine-image-2.0','status':'succeeded' if result.get('ok') else 'failed','elapsed_ms':elapsed_ms,'provider_cost_usd':result.get('provider_cost_usd'),'tool':tool},visibility='public',source='runtime-v2')
        context=_workspace_context(number)
        if result.get('approval'):
            E.save_state(d,{**E.get_state(d),'status':'blocked','progress':40,'runtime_v2':{'run_id':run_id,'turn':0,'waiting':'approval','fast_path':True}})
            return E.get_state(d)
        if fast['finish_on_success'] and result.get('ok'):
            artifact=result.get('artifact') or {}
            if artifact or context.get('artifacts'):
                text=fast['finish_message']
                E.agent_say(number,text)
                trace.append({'turn':0,'route':'fast-path','model':'none','action':'tool+finish','tool':tool,'elapsed_ms':elapsed_ms})
                E.save_state(d,{**E.get_state(d),'status':'done','progress':100,'final':text,'runtime_v2':{'run_id':run_id,'turn':0,'trace':trace,'fast_path':True,'tool_elapsed_ms':elapsed_ms}})
                E.update_orders_status(number,'done')
                W.emit(number,'job.completed','Готово',{'runtime':'v2','turns':0,'fast_path':True,'tool_elapsed_ms':elapsed_ms},visibility='public',source='runtime-v2')
                _record_run(run_id,number,od.get('slug',''),'native-v2-fast','done',0,trace)
                return E.get_state(d)
        observations.append({'tool':tool,'result':{k:v for k,v in result.items() if k not in ('probe',)},'elapsed_ms':elapsed_ms})

    for turn in range(max_turns):
        model,route_class=_routing(pkg,turn,observations)
        prov,real,_=E.route_model(model)
        sys=_policy_prompt(agent,od,pkg,context,memories,rag,observations,scenario)
        conv=MEM.conversation(number,12)
        msgs=[{'role':'system','content':sys}]+conv
        if not conv or (instruction and conv[-1].get('content')!=instruction): msgs.append({'role':'user','content':task})
        W.emit(number,'runtime.route',f'Маршрут: {route_class}',{'model':real,'turn':turn+1,'backend':str(rt.get('backend') or 'native-v2')},visibility='private',source='runtime-v2')
        backend=str(rt.get('backend') or 'native-v2').lower()
        if backend=='hermes':
            try:
                import hermes_bridge as HB
                hp='\n\n'.join(str(m.get('content') or '') for m in msgs)
                hs=(E.get_state(d).get('runtime_v2') or {}).get('hermes_session_id','')
                hres=HB.decide(hp,real,hs)
                raw=hres['text']; hs=hres.get('session_id') or hs
                cur=E.get_state(d); rv=dict(cur.get('runtime_v2') or {}); rv['hermes_session_id']=hs; cur['runtime_v2']=rv; E.save_state(d,cur)
                for hev in hres.get('events') or []: E.log_line(d,type='hermes.event',run_id=run_id,**hev)
            except Exception as hex:
                E.log_line(d,type='hermes.fallback',error=str(hex))
                raw=E.complete(prov,real,msgs,max_tokens=int(rt.get('decision_tokens') or 2000))
        else:
            raw=E.complete(prov,real,msgs,max_tokens=int(rt.get('decision_tokens') or 2000))
        try: decision=_json_obj(raw)
        except Exception:
            decision={'action':'finish','message':raw.strip() or 'Не удалось сформировать следующий шаг.'}
        action=str(decision.get('action') or '').lower(); trace.append({'turn':turn+1,'route':route_class,'model':real,'action':action,'tool':decision.get('tool')})
        E.log_line(d,type='runtime.decision',run_id=run_id,turn=turn+1,route=route_class,model=real,action=action,tool=decision.get('tool'))
        if action=='tool':
            tool=str(decision.get('tool') or '')
            if tool not in allowed:
                observations.append({'tool':tool,'error':'forbidden tool'}); continue
            msg=str(decision.get('message') or TR.REGISTRY[tool]['description'])[:180]
            W.emit(number,'runtime.tool',msg,{'tool':tool,'turn':turn+1},visibility='public',source='runtime-v2')
            tool_args=decision.get('args') if isinstance(decision.get('args'),dict) else {}
            if tool=='image.edit' and not tool_args.get('input'):
                tool_args={**tool_args,'input':context.get('primary_file','')}
            try:
                result=TR.execute(number,tool,tool_args)
            except Exception as ex:
                result={'ok':False,'error':str(ex)}
            E.log_line(d,type='runtime.tool_result',run_id=run_id,turn=turn+1,tool=tool,ok=bool(result.get('ok')),result={k:v for k,v in result.items() if k not in ('probe',)})
            if result.get('provider_cost_usd') is not None:
                W.emit(number,'provider.completed','Grok Imagine: технический ответ',{'provider':'xAI','model':'grok-imagine-image-2.0','status':'succeeded' if result.get('ok') else 'failed','provider_cost_usd':result.get('provider_cost_usd'),'tool':tool},visibility='public',source='runtime-v2')
            observations.append({'tool':tool,'result':{k:v for k,v in result.items() if k not in ('probe',)}})
            context=_workspace_context(number)
            if result.get('approval'):
                E.save_state(d,{**E.get_state(d),'status':'blocked','progress':min(90,10+turn*10),'runtime_v2':{'run_id':run_id,'turn':turn+1,'waiting':'approval'}})
                return E.get_state(d)
            continue
        if action=='ask':
            asked+=1; text=str(decision.get('message') or 'Уточните обязательный параметр.')[:1200]
            E.agent_say(number,text)
            W.emit(number,'runtime.waiting',text,{'choices':decision.get('choices') or []},visibility='public',source='runtime-v2')
            E.save_state(d,{**E.get_state(d),'status':'needinfo','progress':min(80,15+turn*8),'clarify_question':text,'runtime_v2':{'run_id':run_id,'turn':turn+1,'waiting':'user'}})
            return E.get_state(d)
        if action=='finish':
            text=str(decision.get('message') or 'Готово.')[:12000]
            E.agent_say(number,text)
            mem=str(decision.get('memory') or '').strip()
            if mem: MEM.remember(number,od.get('slug',''),mem,'project',65)
            E.save_state(d,{**E.get_state(d),'status':'done','progress':100,'final':text,'runtime_v2':{'run_id':run_id,'turn':turn+1,'trace':trace}})
            E.update_orders_status(number,'done')
            W.emit(number,'job.completed','Готово',{'runtime':'v2','turns':turn+1},visibility='public',source='runtime-v2')
            _record_run(run_id,number,od.get('slug',''),'native-v2','done',turn+1,trace)
            return E.get_state(d)
    text='Не успел завершить задачу в лимит шагов. Нужен ещё один проход.'
    E.agent_say(number,text); E.save_state(d,{**E.get_state(d),'status':'blocked','error':'runtime turn limit','runtime_v2':{'run_id':run_id,'turn':max_turns,'trace':trace}})
    _record_run(run_id,number,od.get('slug',''),'native-v2','turn_limit',max_turns,trace)
    return E.get_state(d)

def _record_run(run_id,number,slug,backend,status,turns,trace):
    try:
        c=E.db()
        with c.cursor() as cur: cur.execute('INSERT INTO agent_runtime_runs(run_id,order_number,agent_slug,backend,status,turns,trace_json) VALUES(%s,%s,%s,%s,%s,%s,%s)',(run_id,number,slug,backend,status,turns,json.dumps(trace,ensure_ascii=False)))
        c.close()
    except Exception: pass
