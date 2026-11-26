from __future__ import annotations
import json, re
import engine as E

def _terms(s:str):
    return set(re.findall(r'[\wа-яА-ЯёЁ]{3,}', (s or '').lower()))

def resolve_user_id(order_number:str)->str:
    c=E.db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT user_id,client FROM orders WHERE number=%s LIMIT 1',(order_number,))
            r=cur.fetchone() or {}
            return str(r.get('user_id') or r.get('client') or '')[:96]
    finally: c.close()

def remember(order_number:str, agent_slug:str, content:str, scope:str='project', importance:int=50):
    content=' '.join(str(content or '').split()).strip()
    if not content: return
    uid=resolve_user_id(order_number)
    if not uid: return
    c=E.db()
    try:
        with c.cursor() as cur:
            cur.execute('INSERT INTO agent_memory(user_id,agent_slug,scope,content,importance,source_order) VALUES(%s,%s,%s,%s,%s,%s)',(uid,agent_slug,scope,content[:4000],max(0,min(100,int(importance))),order_number))
    finally:c.close()

def recall(order_number:str, agent_slug:str, query:str, limit:int=6):
    uid=resolve_user_id(order_number)
    if not uid:return []
    c=E.db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT id,scope,content,importance,source_order,updated FROM agent_memory WHERE user_id=%s AND (agent_slug=%s OR agent_slug="*") ORDER BY importance DESC,updated DESC LIMIT 120',(uid,agent_slug))
            rows=cur.fetchall() or []
    finally:c.close()
    q=_terms(query)
    scored=[]
    for r in rows:
        t=_terms(r.get('content') or '')
        overlap=len(q&t)
        score=overlap*10+float(r.get('importance') or 0)/10
        if not q or overlap or float(r.get('importance') or 0)>=80: scored.append((score,r))
    return [r for _,r in sorted(scored,key=lambda x:x[0],reverse=True)[:limit]]

def conversation(order_number:str, limit:int=16):
    p=E.order_conv(order_number)
    out=[]
    if p.exists():
        for ln in p.read_text(encoding='utf-8',errors='replace').splitlines()[-limit:]:
            try:
                r=json.loads(ln); txt=str(r.get('text') or '').strip()
                if txt: out.append({'role':'user' if r.get('sender')=='client' else 'assistant','content':txt})
            except Exception: pass
    return out
