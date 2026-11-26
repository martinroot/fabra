#!/usr/bin/env python3
"""Offline production smoke checks for the eight public Fabra agents."""
from __future__ import annotations
import hashlib, json, os, py_compile, re, subprocess, sys
from pathlib import Path
import yaml

ROOT=Path(__file__).resolve().parents[1]
DATA=Path(os.getenv('JOBLOCK_DATA_DIR') or os.getenv('JOBLOCK_DATA') or str(ROOT.parent/'data'))/'agents'
PACK=ROOT/'agents'
ACTIVE={
    'hair-style':7,'interior-design':6,'landscape-design':6,'logo-creator':10,
    'music-vocal':19,'neuro-photo':8,'photo-restore':9,'presentation-maker':41,
}
IMAGE={'hair-style','interior-design','landscape-design','logo-creator','neuro-photo','photo-restore'}
checks=[];warnings=[]
def check(name, ok, detail=''):
    checks.append({'check':name,'ok':bool(ok),'detail':str(detail)})
def warn(name, detail=''):
    warnings.append({'check':name,'detail':str(detail)})
def null_paths(value,path=''):
    out=[]
    if isinstance(value,dict):
        for k,v in value.items():
            if v is None:out.append(path+'/'+str(k))
            out.extend(null_paths(v,path+'/'+str(k)))
    elif isinstance(value,list):
        for i,v in enumerate(value):out.extend(null_paths(v,path+'/'+str(i)))
    return out

loaded={}
for slug,price in ACTIVE.items():
    for base,label in ((DATA,'runtime'),(PACK,'package')):
        path=base/slug/'agent.yaml'
        try:data=yaml.safe_load(path.read_text(encoding='utf-8'))
        except Exception as ex:
            check(f'{slug}:{label}:yaml',False,ex);continue
        loaded[(slug,label)]=data
        check(f'{slug}:{label}:identity',data.get('slug')==slug and data.get('status')=='live')
        check(f'{slug}:{label}:price',float((data.get('product') or {}).get('price_rub') or 0)==price,(data.get('product') or {}).get('price_rub'))
        check(f'{slug}:{label}:no-null-yaml-keys',not null_paths(data),null_paths(data))
        check(f'{slug}:{label}:pipeline',bool(data.get('pipeline')))
        if slug in IMAGE:
            allow=set(((data.get('tools') or {}).get('allow') or []))
            needed='image.generate' if slug=='logo-creator' else 'image.edit'
            check(f'{slug}:{label}:image-tool',needed in allow,sorted(allow))
            check(f'{slug}:{label}:tool-pipeline',any(x.get('type')=='tool_agent' for x in data.get('pipeline') or []))
    a=(DATA/slug/'agent.yaml').read_bytes();b=(PACK/slug/'agent.yaml').read_bytes()
    check(f'{slug}:runtime-package-match',hashlib.sha256(a).digest()==hashlib.sha256(b).digest())

p=loaded.get(('presentation-maker','runtime'),{})
check('presentation:aspect-ratio',(p.get('ui') or {}).get('presentation',{}).get('aspect_ratio')=='16:9')
check('presentation:themes',len((p.get('ui') or {}).get('presentation',{}).get('themes') or [])>=8)

app=(ROOT/'srv/portal/app.py').read_text(encoding='utf-8')
commerce=(ROOT/'srv/portal/commerce.py').read_text(encoding='utf-8')
flow=(ROOT/'srv/portal/presentation_flow.py').read_text(encoding='utf-8')
check('payment:server-price','configured or cfg.get' in app and "b.get('amount_rub')" not in app[app.find("@app.post('/api/checkout/create')"):app.find("@app.post('/api/payments/create')")])
check('payment:create-auth',"async def payment_create" in app and "if not u:return JSONResponse({'ok':False,'error':'auth required'},401)" in app)
check('payment:return-url-allowlist',"invalid payment return URL" in commerce)
check('payment:webhook-amount-check','payment amount mismatch' in commerce and 'unknown payment' in commerce)
check('payment:required-by-default',app.count("JOBLOCK_REQUIRE_PAYMENT','1'")>=2)
check('payment:webhook-retry-status',"503 if ('verification failed' in error or 'credit failed' in error)" in app)
check('orders:access-guard','def _order_access(' in app and app.count('_order_access(req,number)')>=10)
check('uploads:preorder-limits',"len(recent)>=30" in app and "20*1024*1024" in app)
check('presentation:chat-route',"@app.post('/api/presentation/{number}/chat')" in app)
check('presentation:source-preserved','"source_text":_text' in flow and '_material_context(number,state)' in flow)
check('presentation:notes-export','notes_slide.notes_text_frame.text' in flow)
check('presentation:no-generic-runner',app.count("slug!='presentation-maker'")>=1 and "agent_slug!='presentation-maker'" in commerce)
check('music:master-through-checkout',"'master':_checkout_master" in app and "'master': pp.get('master')" in commerce)

for rel in ('srv/portal/app.py','srv/portal/commerce.py','srv/portal/presentation_flow.py','srv/portal/wallet.py','srv/portal/auth.py'):
    try:py_compile.compile(str(ROOT/rel),doraise=True);check('python:'+rel,True)
    except Exception as ex:check('python:'+rel,False,ex)
for rel in ('front/assets/agent-native.js','front/assets/presentation-flow.js','front/assets/wallet.js'):
    r=subprocess.run(['node','--check',str(ROOT/rel)],capture_output=True,text=True)
    check('javascript:'+rel,r.returncode==0,r.stderr.strip())

for (slug,label),data in loaded.items():
    if label!='runtime':continue
    text=json.dumps(data,ensure_ascii=False)
    for asset in sorted(set(re.findall(r'/[^"\s]+\.(?:jpg|jpeg|png|webp)',text,re.I))):
        if not (ROOT/'front'/asset.removeprefix('/')).is_file():
            warn(f'{slug}:asset-not-in-code-archive',asset)

failed=[x for x in checks if not x['ok']]
report={'ok':not failed,'active_agents':list(ACTIVE),'checks':len(checks),'failed':failed,'warnings':warnings}
print(json.dumps(report,ensure_ascii=False,indent=2))
sys.exit(1 if failed else 0)
