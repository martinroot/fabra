from __future__ import annotations
import re
from pathlib import Path
import engine as E

def _terms(s:str): return set(re.findall(r'[\wа-яА-ЯёЁ]{3,}',(s or '').lower()))

def retrieve(agent_slug:str, query:str, limit:int=6):
    rows=[]
    c=E.db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT chunk_id,title,content,source,tags FROM agent_knowledge WHERE agent_slug=%s AND active=1 ORDER BY id DESC LIMIT 250',(agent_slug,))
            rows=cur.fetchall() or []
    finally:c.close()
    # package docs are always eligible without DB seeding
    try:
        root=E.AGENTS_DIR/agent_slug
        for name in ('SYSTEM.md','AGENT.md','agent.yaml','pipeline.yaml','io.yaml','RAG.yaml'):
            p=root/name
            if p.exists(): rows.append({'chunk_id':'file:'+name,'title':name,'content':p.read_text(encoding='utf-8',errors='replace')[:12000],'source':str(p),'tags':'package'})
        for sub in ('skills','knowledge'):
            d=root/sub
            if d.exists():
                for p in sorted(d.rglob('*'))[:120]:
                    if p.is_file() and p.suffix.lower() in ('.md','.txt','.yaml','.yml'):
                        rel=p.relative_to(root).as_posix(); rows.append({'chunk_id':'file:'+rel,'title':rel,'content':p.read_text(encoding='utf-8',errors='replace')[:16000],'source':str(p),'tags':'package '+sub})
    except Exception: pass
    q=_terms(query); scored=[]
    for r in rows:
        c=str(r.get('content') or '')
        t=_terms(c); ov=len(q&t)
        if ov or not q:
            scored.append((ov + (2 if 'AGENT.md' in str(r.get('title')) else 0),r))
    return [r for _,r in sorted(scored,key=lambda x:x[0],reverse=True)[:limit]]
