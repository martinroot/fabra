"""Optional Hermes Agent decision backend.
Hermes may use its own skills/memory/session_search, but Fabra remains the authority
for production tool execution and approvals. The final Hermes answer must be one
runtime action JSON object; Fabra validates and executes it.
"""
from __future__ import annotations
import json, os, shutil, subprocess, tempfile

def available():
    return bool(shutil.which(os.getenv('HERMES_BIN','hermes')))

def decide(prompt:str, model:str, session_id:str=''):
    exe=shutil.which(os.getenv('HERMES_BIN','hermes'))
    if not exe: raise RuntimeError('Hermes CLI is not installed or not in PATH')
    cmd=[exe,'chat','--oneshot','--query-file','-','--format','stream-json','--provider','openrouter','--model',model,
         '--toolsets',os.getenv('FABRA_HERMES_TOOLSETS','memory,session_search,skills'),'--max-turns',os.getenv('FABRA_HERMES_MAX_TURNS','12'),'--source','tool']
    if session_id: cmd += ['--resume',session_id]
    cp=subprocess.run(cmd,input=prompt,text=True,capture_output=True,timeout=int(os.getenv('FABRA_HERMES_TIMEOUT','240')))
    result_text=''; sid=session_id; events=[]
    for ln in (cp.stdout or '').splitlines():
        try:r=json.loads(ln)
        except Exception:continue
        typ=r.get('type')
        if typ in ('tool_use','tool_result'): events.append({k:r.get(k) for k in ('type','name','duration_ms','is_error')})
        if typ=='result':
            result_text=str(r.get('text') or ''); sid=str(r.get('session_id') or sid)
    if cp.returncode!=0 and not result_text:
        raise RuntimeError('Hermes failed: '+(cp.stderr or cp.stdout or '')[-1500:])
    if not result_text:
        raise RuntimeError('Hermes returned no result event')
    return {'text':result_text,'session_id':sid,'events':events}
