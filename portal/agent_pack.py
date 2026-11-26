"""Fabra V1.8 portable Agent Packs.
Text-first packages that can be exported, imported as candidates, tested and published.
Production files live in data/agents/<slug>; candidates are isolated under data/agent-packs/candidates.
"""
from __future__ import annotations
import io, json, re, shutil, time, uuid, zipfile
from pathlib import Path
import yaml
import config as C
import agent_factory as AF

SLUG_RE = AF.SLUG_RE
PACK_ROOT = C.DATA_DIR / 'agent-packs'
CANDIDATES = PACK_ROOT / 'candidates'
ARCHIVES = PACK_ROOT / 'archives'
MAX_ZIP = 12 * 1024 * 1024
MAX_FILE = 2 * 1024 * 1024
MAX_FILES = 300
TOP_FILES = {
    'manifest.yaml','SYSTEM.md','TOOLS.yaml','ROUTES.yaml','SCENARIOS.yaml','UI.yaml','MEMORY.yaml','RAG.yaml',
    'agent.yaml','AGENT.md','pipeline.yaml','io.yaml','ui.yaml','tools.yaml'
}
DIRS = ('skills/','knowledge/','prompts/','tests/','examples/','custom_tools/')


def _safe_slug(slug:str)->str:
    s=str(slug or '').strip().lower()
    if not SLUG_RE.match(s): raise ValueError('bad agent slug')
    return s


def _safe_rel(name:str)->str:
    n=str(name or '').replace('\\','/').lstrip('/')
    if not n or '..' in Path(n).parts: raise ValueError('unsafe path')
    if n in TOP_FILES or any(n.startswith(x) for x in DIRS): return n
    raise ValueError('file is outside Agent Pack contract')


def _write(path:Path,text:str):
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(path.suffix+'.tmp'); tmp.write_text(text,encoding='utf-8'); tmp.replace(path)


def bootstrap(slug:str)->Path:
    """Ensure a production agent has the portable pack scaffold without changing its behavior."""
    slug=_safe_slug(slug); d=C.AGENTS_DIR/slug
    pkg=AF.load_package(slug)
    d.mkdir(parents=True,exist_ok=True)
    manifest={
        'pack_version':1,'slug':slug,'name':pkg.get('title') or slug,'version':str(pkg.get('version') or '1.0'),
        'runtime':pkg.get('runtime') or {'mode':'agentic','backend':'native-v2','max_turns':8},
        'model_profile':str((pkg.get('runtime') or {}).get('planner_class') or 'standard'),
        'entrypoint':'agent.yaml'
    }
    defaults={
      'manifest.yaml': yaml.safe_dump(manifest,allow_unicode=True,sort_keys=False),
      'SYSTEM.md': (pkg.get('brain') or ((d/'AGENT.md').read_text(encoding='utf-8') if (d/'AGENT.md').exists() else '')).rstrip()+'\n',
      'TOOLS.yaml': yaml.safe_dump(pkg.get('tools') or {'allow':[],'approvals':{}},allow_unicode=True,sort_keys=False),
      'ROUTES.yaml': yaml.safe_dump(pkg.get('routing') or {},allow_unicode=True,sort_keys=False),
      'SCENARIOS.yaml': yaml.safe_dump({'scenarios':[]},allow_unicode=True,sort_keys=False),
      'UI.yaml': yaml.safe_dump(pkg.get('ui') or {'template':'chat'},allow_unicode=True,sort_keys=False),
      'MEMORY.yaml': yaml.safe_dump({'enabled':bool((pkg.get('runtime') or {}).get('memory',True)),'scope':['chat','user','workspace']},allow_unicode=True,sort_keys=False),
      'RAG.yaml': yaml.safe_dump({'enabled':bool((pkg.get('runtime') or {}).get('rag',True)),'sources':['SYSTEM.md','skills/','knowledge/']},allow_unicode=True,sort_keys=False),
    }
    for name,text in defaults.items():
        if not (d/name).exists(): _write(d/name,text)
    for sub in ('skills','knowledge','prompts','tests','examples'): (d/sub).mkdir(exist_ok=True)
    smoke=d/'tests'/'smoke.yaml'
    if not smoke.exists():
        _write(smoke,yaml.safe_dump({'checks':['package_valid','tools_registered','scenario_valid'],'cases':[]},allow_unicode=True,sort_keys=False))
    return d


def files(slug:str, root:Path|None=None)->list[dict]:
    d=root or bootstrap(slug); out=[]
    for f in sorted(d.rglob('*')):
        if not f.is_file(): continue
        rel=f.relative_to(d).as_posix()
        try:_safe_rel(rel)
        except ValueError:continue
        out.append({'path':rel,'size':f.stat().st_size})
    return out


def read_file(slug:str, rel:str, root:Path|None=None)->str:
    d=root or bootstrap(slug); rel=_safe_rel(rel); p=d/rel
    if not p.exists() or not p.is_file(): raise FileNotFoundError(rel)
    if p.stat().st_size>MAX_FILE: raise ValueError('file too large')
    return p.read_text(encoding='utf-8',errors='replace')


def _sync_core(d:Path):
    """Portable files are authoritative for the corresponding agent.yaml fields."""
    ap=d/'agent.yaml'
    if not ap.exists(): raise ValueError('agent.yaml required')
    pkg=yaml.safe_load(ap.read_text(encoding='utf-8')) or {}
    if (d/'SYSTEM.md').exists(): pkg['brain']=(d/'SYSTEM.md').read_text(encoding='utf-8').strip()
    if (d/'TOOLS.yaml').exists(): pkg['tools']=yaml.safe_load((d/'TOOLS.yaml').read_text(encoding='utf-8')) or {}
    if (d/'ROUTES.yaml').exists(): pkg['routing']=yaml.safe_load((d/'ROUTES.yaml').read_text(encoding='utf-8')) or {}
    if (d/'UI.yaml').exists(): pkg['ui']=yaml.safe_load((d/'UI.yaml').read_text(encoding='utf-8')) or {}
    pkg=AF.validate_package(pkg)
    _write(ap,yaml.safe_dump(pkg,allow_unicode=True,sort_keys=False))
    _write(d/'AGENT.md',pkg['brain'].rstrip()+'\n')
    _write(d/'tools.yaml',yaml.safe_dump(pkg.get('tools') or {},allow_unicode=True,sort_keys=False))
    _write(d/'ui.yaml',yaml.safe_dump(pkg.get('ui') or {},allow_unicode=True,sort_keys=False))
    return pkg


def write_file(slug:str, rel:str, text:str, root:Path|None=None)->dict:
    d=root or bootstrap(slug); rel=_safe_rel(rel); raw=str(text or '')
    if len(raw.encode('utf-8'))>MAX_FILE: raise ValueError('file too large')
    if rel.lower().endswith(('.yaml','.yml')):
        try: yaml.safe_load(raw)
        except Exception as ex: raise ValueError(f'YAML: {ex}')
    _write(d/rel,raw)
    if rel in ('SYSTEM.md','TOOLS.yaml','ROUTES.yaml','UI.yaml','agent.yaml'): _sync_core(d)
    return {'path':rel,'size':len(raw.encode('utf-8'))}


def zip_bytes(slug:str, root:Path|None=None)->bytes:
    slug=_safe_slug(slug); d=root or bootstrap(slug); buf=io.BytesIO()
    with zipfile.ZipFile(buf,'w',zipfile.ZIP_DEFLATED) as z:
        for row in files(slug,d): z.write(d/row['path'],f'{slug}/{row["path"]}')
    return buf.getvalue()


def _extract_candidate(blob:bytes)->tuple[str,str,Path]:
    if len(blob)>MAX_ZIP: raise ValueError('Agent Pack ZIP too large')
    cid='PACK-'+uuid.uuid4().hex[:12]; temp=CANDIDATES/('_tmp_'+cid); temp.mkdir(parents=True,exist_ok=False)
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            infos=[i for i in z.infolist() if not i.is_dir()]
            if len(infos)>MAX_FILES: raise ValueError('too many files')
            roots=set()
            for info in infos:
                n=info.filename.replace('\\','/').lstrip('/')
                if '..' in Path(n).parts: raise ValueError('unsafe ZIP path')
                parts=Path(n).parts
                if len(parts)<2: raise ValueError('ZIP must have one slug root folder')
                roots.add(parts[0]); rel=Path(*parts[1:]).as_posix(); _safe_rel(rel)
                if info.file_size>MAX_FILE: raise ValueError(f'file too large: {rel}')
            if len(roots)!=1: raise ValueError('ZIP must contain exactly one agent root')
            slug=_safe_slug(next(iter(roots))); d=temp/slug; d.mkdir(parents=True)
            for info in infos:
                rel=Path(*Path(info.filename.replace('\\','/')).parts[1:]).as_posix(); out=d/rel; out.parent.mkdir(parents=True,exist_ok=True); out.write_bytes(z.read(info))
        if not (d/'manifest.yaml').exists(): raise ValueError('manifest.yaml required')
        manifest=yaml.safe_load((d/'manifest.yaml').read_text(encoding='utf-8')) or {}
        if _safe_slug(manifest.get('slug'))!=slug: raise ValueError('manifest slug mismatch')
        pkg=_sync_core(d)
        final=CANDIDATES/slug/cid; final.parent.mkdir(parents=True,exist_ok=True); d.replace(final); shutil.rmtree(temp,ignore_errors=True)
        return slug,cid,final
    except Exception:
        shutil.rmtree(temp,ignore_errors=True); raise


def import_candidate(blob:bytes,note='imported ZIP')->dict:
    slug,cid,path=_extract_candidate(blob)
    import engine as E
    c=E.db()
    try:
        with c.cursor() as cur:
            cur.execute("INSERT INTO agent_pack_versions(pack_id,agent_slug,channel,path,note) VALUES(%s,%s,'candidate',%s,%s)",(cid,slug,str(path),str(note)[:500]))
    finally:c.close()
    return {'pack_id':cid,'slug':slug,'channel':'candidate','files':files(slug,path)}


def create_candidate(slug:str,note='candidate from production')->dict:
    slug=_safe_slug(slug); src=bootstrap(slug); cid='PACK-'+uuid.uuid4().hex[:12]; dst=CANDIDATES/slug/cid
    shutil.copytree(src,dst,ignore=shutil.ignore_patterns('versions','.DS_Store','__pycache__'))
    import engine as E
    c=E.db()
    try:
        with c.cursor() as cur: cur.execute("INSERT INTO agent_pack_versions(pack_id,agent_slug,channel,path,note) VALUES(%s,%s,'candidate',%s,%s)",(cid,slug,str(dst),str(note)[:500]))
    finally:c.close()
    return {'pack_id':cid,'slug':slug,'channel':'candidate','path':str(dst)}


def create_draft_candidate(pkg:dict,note='draft candidate')->dict:
    slug=_safe_slug((pkg or {}).get('slug')); cid='PACK-'+uuid.uuid4().hex[:12]; dst=CANDIDATES/slug/cid
    dst.mkdir(parents=True,exist_ok=False)
    for name,text in AF.package_files(pkg).items(): _write(dst/name,text)
    _write(dst/'manifest.yaml',yaml.safe_dump({'pack_version':1,'slug':slug,'name':pkg.get('title') or slug,'version':str(pkg.get('version') or '1.0'),'runtime':pkg.get('runtime') or {'mode':'agentic','backend':'native-v2','max_turns':8},'entrypoint':'agent.yaml'},allow_unicode=True,sort_keys=False))
    import engine as E
    c=E.db()
    try:
        with c.cursor() as cur: cur.execute("INSERT INTO agent_pack_versions(pack_id,agent_slug,channel,path,note) VALUES(%s,%s,'candidate',%s,%s)",(cid,slug,str(dst),str(note)[:500]))
        c.commit()
    finally:c.close()
    return {'pack_id':cid,'slug':slug,'channel':'candidate','path':str(dst)}


def fork_candidate(slug:str, pack_id:str, note='forked candidate')->dict:
    slug=_safe_slug(slug); src=candidate_root(slug,pack_id); cid='PACK-'+uuid.uuid4().hex[:12]; dst=CANDIDATES/slug/cid
    shutil.copytree(src,dst,ignore=shutil.ignore_patterns('versions','.DS_Store','__pycache__'))
    import engine as E
    c=E.db()
    try:
        with c.cursor() as cur: cur.execute("INSERT INTO agent_pack_versions(pack_id,agent_slug,channel,path,note) VALUES(%s,%s,'candidate',%s,%s)",(cid,slug,str(dst),str(note)[:500]))
    finally:c.close()
    return {'pack_id':cid,'slug':slug,'channel':'candidate','path':str(dst)}


def version(slug:str, pack_id:str)->dict:
    import engine as E
    c=E.db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT * FROM agent_pack_versions WHERE agent_slug=%s AND pack_id=%s',(slug,pack_id)); r=cur.fetchone()
    finally:c.close()
    if not r: raise ValueError('pack version not found')
    return r


def versions(slug:str)->list[dict]:
    slug=_safe_slug(slug); import engine as E
    c=E.db()
    try:
        with c.cursor() as cur: cur.execute('SELECT pack_id,agent_slug,channel,note,created,published_at FROM agent_pack_versions WHERE agent_slug=%s ORDER BY id DESC LIMIT 50',(slug,)); rows=cur.fetchall() or []
    finally:c.close()
    for r in rows:
        for k in ('created','published_at'):
            if hasattr(r.get(k),'isoformat'): r[k]=r[k].isoformat(timespec='seconds')
    return rows


def candidate_root(slug:str,pack_id:str)->Path:
    r=version(_safe_slug(slug),pack_id); p=Path(r['path']).resolve()
    root=CANDIDATES.resolve()
    if root not in p.parents: raise ValueError('invalid candidate path')
    return p


def validate_root(slug:str,root:Path)->dict:
    pkg=_sync_core(root)
    manifest=yaml.safe_load((root/'manifest.yaml').read_text(encoding='utf-8')) or {}
    errors=[]
    if manifest.get('slug')!=slug: errors.append('manifest.slug mismatch')
    # scenario syntax is intentionally simple and portable
    try:
        sc=yaml.safe_load((root/'SCENARIOS.yaml').read_text(encoding='utf-8')) if (root/'SCENARIOS.yaml').exists() else {'scenarios':[]}
        if sc is not None and not isinstance(sc,dict): errors.append('SCENARIOS.yaml must be object')
    except Exception as ex: errors.append('SCENARIOS.yaml: '+str(ex))
    try:
        import production_lab as L; smoke=L.run_smoke(slug,pkg)
    except Exception as ex: smoke={'passed':False,'score':0,'checks':[{'name':'runtime','ok':False,'detail':str(ex)}]}
    return {'ok':not errors and bool(smoke.get('passed')),'errors':errors,'smoke':smoke,'package':pkg}


def publish(slug:str,pack_id:str)->dict:
    slug=_safe_slug(slug); src=candidate_root(slug,pack_id); vr=validate_root(slug,src)
    if not vr['ok']: raise ValueError('candidate failed validation/smoke')
    import tool_registry as TR
    sandbox_only=set((vr['package'].get('tools') or {}).get('allow') or []) & set(TR.SANDBOX_ONLY_REGISTRY)
    if (src/'custom_tools').exists() or sandbox_only:
        raise ValueError('sandbox-only tools/custom Python require a separately reviewed production adapter before publish')
    prod=C.AGENTS_DIR/slug; stamp=time.strftime('%Y%m%d-%H%M%S'); arc=ARCHIVES/slug/(stamp+'-'+uuid.uuid4().hex[:6]); arc.parent.mkdir(parents=True,exist_ok=True)
    had_prod=(prod/'agent.yaml').exists()
    if had_prod:
        bootstrap(slug)
        shutil.copytree(prod,arc,ignore=shutil.ignore_patterns('versions','.DS_Store','__pycache__'))
        # Replace only portable contract files/dirs, not arbitrary runtime files.
        for row in files(slug,prod):
            p=prod/row['path']
            if p.is_file(): p.unlink()
        for sub in ('skills','knowledge','prompts','tests','examples'):
            shutil.rmtree(prod/sub,ignore_errors=True)
    else:
        prod.mkdir(parents=True,exist_ok=True)
    for row in files(slug,src):
        dest=prod/row['path']; dest.parent.mkdir(parents=True,exist_ok=True); shutil.copy2(src/row['path'],dest)
    pkg=_sync_core(prod)
    AF.publish(pkg,overwrite=True)
    import engine as E
    c=E.db()
    try:
        with c.cursor() as cur:
            aid='PACK-'+uuid.uuid4().hex[:12]
            cur.execute("UPDATE agent_pack_versions SET channel='archived' WHERE agent_slug=%s AND channel='production'",(slug,))
            if had_prod: cur.execute("INSERT INTO agent_pack_versions(pack_id,agent_slug,channel,path,note,published_at) VALUES(%s,%s,'archived',%s,%s,NOW())",(aid,slug,str(arc),'automatic pre-publish archive'))
            cur.execute("UPDATE agent_pack_versions SET channel='production',published_at=NOW() WHERE pack_id=%s",(pack_id,))
    finally:c.close()
    return {'ok':True,'slug':slug,'pack_id':pack_id,'archive':str(arc),'smoke':vr['smoke']}


def clone_agent(source_slug:str,new_slug:str,new_title:str='')->dict:
    source_slug=_safe_slug(source_slug); new_slug=_safe_slug(new_slug)
    if (C.AGENTS_DIR/new_slug).exists(): raise ValueError('target slug already exists')
    src=bootstrap(source_slug); dst=C.AGENTS_DIR/new_slug
    shutil.copytree(src,dst,ignore=shutil.ignore_patterns('versions','.DS_Store','__pycache__'))
    ap=dst/'agent.yaml'; pkg=yaml.safe_load(ap.read_text(encoding='utf-8')) or {}; pkg['slug']=new_slug
    if new_title: pkg['title']=str(new_title)[:190]
    pkg['status']='draft'; _write(ap,yaml.safe_dump(pkg,allow_unicode=True,sort_keys=False))
    m=yaml.safe_load((dst/'manifest.yaml').read_text(encoding='utf-8')) or {}; m['slug']=new_slug; m['name']=pkg.get('title') or new_slug; m['version']='0.1'; _write(dst/'manifest.yaml',yaml.safe_dump(m,allow_unicode=True,sort_keys=False))
    _sync_core(dst); AF.publish(AF.load_package(new_slug),overwrite=True)
    return {'ok':True,'slug':new_slug,'source':source_slug}

def rollback(slug:str, archived_pack_id:str)->dict:
    """Restore an archived production pack through the same candidate + smoke + publish path."""
    slug=_safe_slug(slug); r=version(slug,archived_pack_id)
    if str(r.get('channel'))!='archived': raise ValueError('rollback requires archived pack')
    src=Path(r['path']).resolve()
    if ARCHIVES.resolve() not in src.parents or not src.exists(): raise ValueError('archive path unavailable')
    cid='PACK-'+uuid.uuid4().hex[:12]; dst=CANDIDATES/slug/cid; dst.parent.mkdir(parents=True,exist_ok=True)
    shutil.copytree(src,dst)
    import engine as E
    c=E.db()
    try:
        with c.cursor() as cur: cur.execute("INSERT INTO agent_pack_versions(pack_id,agent_slug,channel,path,note) VALUES(%s,%s,'candidate',%s,%s)",(cid,slug,str(dst),'rollback from '+archived_pack_id))
    finally:c.close()
    return publish(slug,cid)
