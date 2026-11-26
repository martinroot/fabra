"""xAI Grok cover generation for marketplace agent cards."""
from __future__ import annotations
import json, uuid
from pathlib import Path
import httpx, pymysql
import config as C
DB=dict(C.DB,cursorclass=pymysql.cursors.DictCursor,autocommit=True)
def db():return pymysql.connect(**DB)
_VALID_ASPECT={'16:9','9:16','1:1','4:3','3:4','3:2','2:3','2:1','1:2','19.5:9','9:19.5','20:9','9:20','auto'}
def _aspect(raw):
    v=str(raw or '').strip().lower()
    if v not in _VALID_ASPECT: return '16:9'
    return v
BRAND='Premium AI service marketplace cover, dark graphite background, one clear central visual metaphor, cinematic soft light, restrained premium composition, no text, no letters, no logos, no UI screenshot.'
def generate(slug:str,prompt:str='',quality='low',aspect_ratio='16:9',n=1)->dict:
    if not C.XAI_API_KEY:raise RuntimeError('XAI_API_KEY is not configured')
    from agent_factory import load_package
    pkg=load_package(slug)
    base=prompt.strip() or f"Cover for service: {pkg.get('title')}. {((pkg.get('product') or {}).get('description') or '')}"
    full=BRAND+' '+base[:3000]
    body={'model':'grok-imagine-image-2.0','prompt':full,'n':max(1,min(int(n),4))}
    body['aspect_ratio']=_aspect(aspect_ratio)
    r=httpx.post('https://api.x.ai/v1/images/generations',headers={'Authorization':'Bearer '+C.XAI_API_KEY,'Content-Type':'application/json'},json=body,timeout=120)
    r.raise_for_status(); data=r.json(); items=[]
    outdir=C.DATA_DIR/'covers'; outdir.mkdir(parents=True,exist_ok=True)
    usage=data.get('usage') or {}; cost_ticks=int(usage.get('cost_in_usd_ticks') or 0); total_cost=cost_ticks/10_000_000_000 if cost_ticks else 0.0
    for i,item in enumerate(data.get('data') or []):
        url=item.get('url');
        if not url:continue
        ext='.png' if 'png' in str(item.get('mime_type') or '') else '.jpg'
        aid='COV-'+uuid.uuid4().hex[:12]; dst=outdir/f'{slug}-{aid}{ext}'
        img=httpx.get(url,timeout=120); img.raise_for_status(); dst.write_bytes(img.content)
        public='/portal/api/covers/'+aid
        c=db()
        try:
            with c.cursor() as cur:
                cur.execute("INSERT INTO cover_assets(cover_id,agent_slug,model,prompt,quality,aspect_ratio,path,public_url,cost_usd,status) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,'candidate')",(aid,slug,'grok-imagine-image-2.0',full,quality,aspect_ratio,str(dst),public,total_cost/max(1,len(data.get('data') or []))))
        finally:c.close()
        items.append({'cover_id':aid,'url':public,'model':'grok-imagine-image-2.0','cost_usd':round(total_cost/max(1,len(data.get('data') or [])),4)})
    return {'ok':True,'covers':items,'prompt':full,'usage':usage}
def list_covers(slug:str)->list[dict]:
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT cover_id,model,prompt,quality,aspect_ratio,public_url,cost_usd,status,created FROM cover_assets WHERE agent_slug=%s ORDER BY id DESC LIMIT 40",(slug,)); rows=cur.fetchall()
    finally:c.close()
    for r in rows:
        if hasattr(r.get('created'),'isoformat'):r['created']=r['created'].isoformat(timespec='seconds')
        if hasattr(r.get('cost_usd'),'as_tuple'):r['cost_usd']=float(r['cost_usd'])
    return rows
def select(slug:str,cover_id:str)->dict:
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("UPDATE cover_assets SET status='candidate' WHERE agent_slug=%s AND status='active'",(slug,))
            cur.execute("UPDATE cover_assets SET status='active' WHERE agent_slug=%s AND cover_id=%s",(slug,cover_id))
            if cur.rowcount!=1:raise ValueError('cover not found')
            cur.execute("SELECT public_url FROM cover_assets WHERE cover_id=%s",(cover_id,)); r=cur.fetchone()
    finally:c.close()
    return {'ok':True,'cover_id':cover_id,'url':r['public_url']}
def active(slug:str)->str:
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT public_url FROM cover_assets WHERE agent_slug=%s AND status='active' ORDER BY id DESC LIMIT 1",(slug,)); r=cur.fetchone()
    finally:c.close()
    return (r or {}).get('public_url') or ''

def active_map(slugs:list[str])->dict:
    slugs=[str(x) for x in slugs if x]
    if not slugs:return {}
    marks=','.join(['%s']*len(slugs)); c=db()
    try:
        with c.cursor() as cur:
            cur.execute(f"SELECT agent_slug,public_url FROM cover_assets WHERE agent_slug IN ({marks}) AND status='active' ORDER BY id DESC",tuple(slugs))
            rows=cur.fetchall()
    finally:c.close()
    out={}
    for row in rows: out.setdefault(row['agent_slug'],row.get('public_url') or '')
    return out


def edit_from_bytes(slug:str,image_bytes:bytes,mime_type:str,prompt:str,quality='low',aspect_ratio='16:9')->dict:
    if not C.XAI_API_KEY:raise RuntimeError('XAI_API_KEY is not configured')
    import base64
    if not image_bytes:raise ValueError('image required')
    mime_type=mime_type if mime_type in ('image/jpeg','image/png','image/webp') else 'image/jpeg'
    data_uri='data:'+mime_type+';base64,'+base64.b64encode(image_bytes).decode('ascii')
    full=(BRAND+' '+(prompt or 'Adapt this source image into a premium marketplace service cover. Keep the important subject recognizable.')).strip()
    body={'model':'grok-imagine-image-2.0','prompt':full,'image':{'url':data_uri,'type':'image_url'}}
    body['aspect_ratio']=_aspect(aspect_ratio)
    r=httpx.post('https://api.x.ai/v1/images/edits',headers={'Authorization':'Bearer '+C.XAI_API_KEY,'Content-Type':'application/json'},json=body,timeout=180)
    r.raise_for_status(); data=r.json(); outdir=C.DATA_DIR/'covers'; outdir.mkdir(parents=True,exist_ok=True)
    usage=data.get('usage') or {}; cost_ticks=int(usage.get('cost_in_usd_ticks') or 0); total_cost=cost_ticks/10_000_000_000 if cost_ticks else 0.0
    items=[]
    for item in data.get('data') or []:
        url=item.get('url')
        if not url:continue
        ext='.png' if 'png' in str(item.get('mime_type') or '') else '.jpg'; aid='COV-'+uuid.uuid4().hex[:12]; dst=outdir/f'{slug}-{aid}{ext}'
        img=httpx.get(url,timeout=120);img.raise_for_status();dst.write_bytes(img.content);public='/portal/api/covers/'+aid
        c=db()
        try:
            with c.cursor() as cur:cur.execute("INSERT INTO cover_assets(cover_id,agent_slug,model,prompt,quality,aspect_ratio,path,public_url,cost_usd,status) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,'candidate')",(aid,slug,'grok-imagine-image-2.0',full,quality,aspect_ratio,str(dst),public,total_cost))
        finally:c.close()
        items.append({'cover_id':aid,'url':public,'model':'grok-imagine-image-2.0','cost_usd':round(total_cost,4)})
    return {'ok':True,'covers':items,'prompt':full,'usage':usage}
