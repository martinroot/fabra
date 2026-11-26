"""Project and Hermes calibration sandbox adapters.

Candidate-authored Python is routed through sandbox_code_runner (user/mount/network
namespaces, chroot, seccomp, resource limits); it sees only the iteration code, a
read-only runtime, and read-only trusted packages. It never receives host env/secrets
or production mounts. Curated provider adapters remain separately metered and scoped.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import mimetypes
import os
import re
import shutil
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, FileResponse

import config as C
import engine as E
import agent_factory as AF
import project_mvp as P
import sandbox_logo_tools as LOGO_TOOLS

router = APIRouter(prefix='/api/admin/market-projects')
_db = _guard = None
import sandbox_lab as LAB

SAFE_TOOLS = {'files.read', 'files.list', 'site.write_html', 'site.write_file',
              'site.bundle_zip', 'image.generate', 'image.edit',
              'document.read_input', 'document.create_docx', 'audio.transcribe', 'candidate.tool_create', 'candidate.tool_update', 'candidate.restart_request',
               'pdf.inspect', 'pdf.split', 'artifact.publish',
               'logo.svg.generate', 'logo.png.render', 'logo.bundle.validate', 'logo.bundle.zip',
               *LAB.META_TOOLS, 'sandbox.custom.invoke'}
CALIBRATION_META_TOOLS = set(LAB.META_TOOLS)
IMAGE_MIME = {'image/png', 'image/jpeg', 'image/webp'}
INPUT_MIME = IMAGE_MIME | {'text/plain', 'text/csv', 'application/pdf',
                           'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                           'audio/mpeg'}
MAX_FILE = 12 * 1024 * 1024
MAX_PROJECT_BYTES = 50 * 1024 * 1024
MAX_IMAGE_CALLS = 2


def install(app, db, admin_guard):
    global _db, _guard
    _db, _guard = db, admin_guard
    app.include_router(router)


def db():
    return _db() if _db else E.db()


def _root(project_id: int, run_id: str = '') -> Path:
    root = C.DATA_DIR / 'project_sandbox' / str(int(project_id))
    if run_id:
        root = root / 'runs' / run_id
    root.mkdir(parents=True, exist_ok=True)
    return root


def _under(root: Path, rel: str) -> Path:
    rel = str(rel or '').replace('\\', '/')
    if not rel or rel.startswith('/') or '..' in Path(rel).parts:
        raise ValueError('invalid sandbox path')
    p = (root / rel).resolve()
    if root.resolve() not in p.parents:
        raise ValueError('path outside sandbox')
    return p


def _j(raw, default):
    return P._loads(raw, default)


def _json_response(row):
    out = dict(row)
    for key in ('file_ids', 'settings', 'result'):
        out[key] = _j(out.pop(key + '_json', None), [] if key == 'file_ids' else {})
    out.pop('package_json', None)
    out.pop('input_text', None)
    for k, v in out.items():
        if hasattr(v, 'isoformat'): out[k] = v.isoformat(timespec='seconds')
    return out


@router.post('/{project_id}/sandbox/files')
async def upload(project_id: int, req: Request):
    if not _guard(req): return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    if int(req.headers.get('content-length') or 0) > MAX_FILE + 100_000:
        return JSONResponse({'ok': False, 'error': 'file too large'}, 413)
    c = db()
    try:
        with c.cursor() as cur:
            p, o = P._get(cur, project_id)
            if not p or not o or o['stage'] not in ('clarification', 'ready', 'prototype'):
                return JSONResponse({'ok': False, 'error': 'clarify and create opportunity first'}, 409)
            cur.execute('SELECT COALESCE(SUM(size_bytes),0) total FROM market_sandbox_files WHERE project_id=%s', (project_id,))
            used = int(cur.fetchone()['total'])
    finally: c.close()
    form = await req.form()
    f = form.get('file')
    if not f or not getattr(f, 'filename', ''):
        return JSONResponse({'ok': False, 'error': 'multipart field "file" required'}, 400)
    name = Path(f.filename.replace('\\', '/')).name[:180]
    mime = str(f.content_type or mimetypes.guess_type(name)[0] or '')
    if mime not in INPUT_MIME:
        return JSONResponse({'ok': False, 'error': 'unsupported input format'}, 415)
    fid = str(uuid.uuid4())
    root = _root(project_id) / 'inputs'
    root.mkdir(parents=True, exist_ok=True)
    dest = root / fid
    digest = hashlib.sha256(); size = 0
    try:
        with dest.open('xb') as out:
            while chunk := await f.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_FILE or used + size > MAX_PROJECT_BYTES:
                    raise ValueError('sandbox file quota exceeded')
                digest.update(chunk); out.write(chunk)
        if size == 0: raise ValueError('empty input file')
        c = db()
        try:
            with c.cursor() as cur:
                cur.execute('INSERT INTO market_sandbox_files(file_id,project_id,original_name,mime,sha256,size_bytes,path) VALUES(%s,%s,%s,%s,%s,%s,%s)',
                            (fid, project_id, name, mime, digest.hexdigest(), size, str(dest)))
        finally: c.close()
    except Exception as ex:
        dest.unlink(missing_ok=True)
        return JSONResponse({'ok': False, 'error': str(ex)[:300]}, 400)
    return {'ok': True, 'file_id': fid, 'name': name, 'mime': mime, 'size_bytes': size,
            'sha256': digest.hexdigest()}


@router.post('/{project_id}/sandbox/start')
async def start(project_id: int, req: Request):
    if not _guard(req): return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    b = await req.json()
    text = str(b.get('input_text') or '')[:16000]
    file_ids = b.get('file_ids') or []
    if not isinstance(file_ids, list) or len(file_ids) > 8 or any(not isinstance(x, str) for x in file_ids):
        return JSONResponse({'ok': False, 'error': 'file_ids must be up to eight uploaded IDs'}, 400)
    if not text.strip() and not file_ids:
        return JSONResponse({'ok': False, 'error': 'task text or uploaded file required'}, 400)
    try:
        attempts = int(b.get('max_attempts') or 3)
        budget = float(b.get('budget_usd') or 1.0)
    except (TypeError,ValueError):
        return JSONResponse({'ok': False, 'error': 'invalid attempt count or budget'}, 400)
    if not 1 <= attempts <= 3: return JSONResponse({'ok': False, 'error': 'max_attempts must be 1..3'}, 400)
    if not 0.01 <= budget <= 5.0: return JSONResponse({'ok': False, 'error': 'budget_usd must be 0.01..5'}, 400)
    run_id = str(uuid.uuid4())
    c = db()
    try:
        with c.cursor() as cur:
            p, o = P._get(cur, project_id)
            if not p or not o or o['stage'] != 'prototype':
                return JSONResponse({'ok': False, 'error': 'prototype required'}, 409)
            if not P._policy_ok(P._analysis(p)):
                return JSONResponse({'ok': False, 'error': 'policy must be explicitly allowed'}, 409)
            plan = _j(o.get('proposal_json'), {})
            if o.get('route') != 'manual':
                if not plan.get('simulation_run_id') or not plan.get('candidate_pack_id'):
                    return JSONResponse({'ok':False,'error':'adopt a passed Agent Pack simulation first'},409)
                import agent_pack as AP
                try:
                    packed=AP.candidate_root(o['agent_slug'],plan['candidate_pack_id'])
                    current_hash=hashlib.sha256(AP.zip_bytes(o['agent_slug'],packed)).hexdigest()
                    if current_hash!=plan.get('candidate_pack_sha256'):
                        return JSONResponse({'ok':False,'error':'candidate pack changed after simulation'},409)
                except Exception as ex:
                    return JSONResponse({'ok':False,'error':str(ex)[:300]},409)
            pkg = plan.get('candidate_package')
            if not isinstance(pkg, dict):
                return JSONResponse({'ok': False, 'error': 'save draft candidate first'}, 409)
            try: pkg = AF.validate_package(pkg)
            except Exception as ex: return JSONResponse({'ok': False, 'error': str(ex)[:500]}, 400)
            if pkg['status'] != 'draft' or pkg['slug'] != o['agent_slug']:
                return JSONResponse({'ok': False, 'error': 'matching draft required'}, 409)
            blocked = set((pkg.get('tools') or {}).get('allow') or []) - SAFE_TOOLS
            if blocked: return JSONResponse({'ok': False, 'error': 'unsupported sandbox tools: ' + ', '.join(sorted(blocked))}, 409)
            cur.execute("SELECT COUNT(*) n FROM market_sandbox_jobs WHERE project_id=%s AND status IN ('queued','running')", (project_id,))
            if cur.fetchone()['n']: return JSONResponse({'ok': False, 'error': 'sandbox job already in progress'}, 409)
            cur.execute('SELECT COUNT(*) n FROM market_project_trials WHERE project_id=%s', (project_id,))
            n = int(cur.fetchone()['n'])
            cur.execute('SELECT status FROM market_project_trials WHERE project_id=%s ORDER BY id DESC LIMIT 1', (project_id,))
            last = cur.fetchone()
            if last and last['status'] != 'failed':
                return JSONResponse({'ok': False, 'error': 'finish QA of the previous trial first'}, 409)
            if n >= 7 or n + attempts > 7:
                return JSONResponse({'ok': False, 'error': 'seven total trials per project is the beta limit'}, 409)
            if file_ids:
                cur.execute('SELECT file_id FROM market_sandbox_files WHERE project_id=%s AND file_id IN (' + ','.join(['%s'] * len(file_ids)) + ')', [project_id, *file_ids])
                if len(cur.fetchall()) != len(set(file_ids)) or len(set(file_ids)) != len(file_ids):
                    return JSONResponse({'ok': False, 'error': 'unknown or duplicate input file ID'}, 400)
            settings = {'max_attempts': attempts, 'max_model_calls': 14, 'max_image_calls': MAX_IMAGE_CALLS,
                        'max_wall_seconds': 300, 'budget_usd': budget,
                        'pack_id':plan.get('candidate_pack_id') or ''}
            cur.execute('INSERT INTO market_sandbox_jobs(run_id,project_id,status,input_text,file_ids_json,package_json,settings_json) VALUES(%s,%s,%s,%s,%s,%s,%s)',
                        (run_id,project_id,'queued',text,json.dumps(file_ids),json.dumps(pkg,ensure_ascii=False),json.dumps(settings)))
    finally: c.close()
    return {'ok': True, 'run_id': run_id, 'status': 'queued', 'settings': settings}


@router.get('/{project_id}/sandbox')
def latest(project_id: int, req: Request):
    if not _guard(req): return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT * FROM market_sandbox_jobs WHERE project_id=%s ORDER BY created_at DESC LIMIT 8', (project_id,))
            rows = cur.fetchall()
            cur.execute('SELECT file_id,original_name,mime,size_bytes,sha256,created_at FROM market_sandbox_files WHERE project_id=%s ORDER BY created_at DESC LIMIT 30',(project_id,))
            files = cur.fetchall()
    finally: c.close()
    for f in files:
        if hasattr(f['created_at'],'isoformat'): f['created_at']=f['created_at'].isoformat(timespec='seconds')
    return {'ok': True, 'jobs': [_json_response(row) for row in rows], 'files': files}


@router.get('/{project_id}/sandbox/{run_id}')
def status(project_id: int, run_id: str, req: Request):
    if not _guard(req): return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT * FROM market_sandbox_jobs WHERE project_id=%s AND run_id=%s', (project_id,run_id))
            row = cur.fetchone()
    finally: c.close()
    if not row: return JSONResponse({'ok': False, 'error': 'run not found'}, 404)
    return {'ok': True, 'job': _json_response(row)}


@router.get('/{project_id}/sandbox/{run_id}/artifact/{trial_id}')
def artifact(project_id: int, run_id: str, trial_id: int, req: Request):
    if not _guard(req): return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT id FROM market_sandbox_jobs WHERE project_id=%s AND run_id=%s',(project_id,run_id))
            if not cur.fetchone(): return JSONResponse({'ok': False, 'error': 'run not found'}, 404)
            cur.execute('SELECT result_reference FROM market_project_trials WHERE project_id=%s AND id=%s',(project_id,trial_id))
            row = cur.fetchone()
    finally: c.close()
    prefix = 'sandbox-run:'+run_id+':'
    if not row or not str(row['result_reference']).startswith(prefix):
        return JSONResponse({'ok': False, 'error': 'artifact not found'}, 404)
    relative = row['result_reference'][len(prefix):]
    if not re.fullmatch(r'attempt-[1-3]/(?:artifacts|repo)/[A-Za-z0-9_./ -]+',relative):
        return JSONResponse({'ok': False, 'error': 'invalid artifact path'}, 404)
    path = _under(_root(project_id,run_id),relative)
    if not path.is_file() or path.is_symlink(): return JSONResponse({'ok': False, 'error': 'file missing'}, 404)
    return FileResponse(path,filename=path.name)


def _claim():
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("UPDATE market_sandbox_jobs SET status='failed',error_text='worker stopped or exceeded timeout; manual restart required',finished_at=NOW() WHERE status='running' AND started_at < NOW()-INTERVAL 15 MINUTE")
            cur.execute("SELECT run_id FROM market_sandbox_jobs WHERE status='queued' ORDER BY created_at LIMIT 5")
            for row in cur.fetchall():
                cur.execute("UPDATE market_sandbox_jobs SET status='running',started_at=NOW() WHERE run_id=%s AND status='queued'", (row['run_id'],))
                if cur.rowcount:
                    cur.execute('SELECT * FROM market_sandbox_jobs WHERE run_id=%s', (row['run_id'],))
                    return cur.fetchone()
    finally: c.close()
    return None


def _materials(project_id, file_ids, root):
    manifest = []
    if not file_ids: return manifest
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT * FROM market_sandbox_files WHERE project_id=%s AND file_id IN (' + ','.join(['%s']*len(file_ids)) + ')', [project_id,*file_ids])
            rows = cur.fetchall()
    finally: c.close()
    if len(rows) != len(file_ids): raise RuntimeError('an input file disappeared')
    for row in rows:
        src = Path(row['path'])
        if not src.is_file() or src.is_symlink() or src.stat().st_size != row['size_bytes'] or hashlib.sha256(src.read_bytes()).hexdigest() != row['sha256']:
            raise RuntimeError('input integrity check failed: ' + row['file_id'])
        filename = re.sub(r'[^\w. -]', '_', row['original_name'])[:120]
        dest = _under(root, 'uploads/' + row['file_id'][:8] + '-' + filename)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        manifest.append({'path': str(dest.relative_to(root)), 'mime': row['mime'], 'size': row['size_bytes']})
    return manifest


def _parse_model(raw):
    s = str(raw or '').strip()
    if s.startswith('```'): s = re.sub(r'^```(?:json)?\s*|\s*```$', '', s, flags=re.S)
    try: return json.loads(s)
    except Exception:
        start, end = s.find('{'), s.rfind('}')
        if start < 0 or end < start: raise ValueError('planner did not return JSON')
        fragment=s[start:end+1]
        try: return json.loads(fragment)
        except json.JSONDecodeError:
            # Providers may concatenate a second JSON object; keep the first complete action.
            value,_=json.JSONDecoder().raw_decode(s[start:])
            return value


def _bounded_path(root, rel, output=False):
    if str(rel or '').startswith('synthetic://pdf'):
        rel='uploads/synthetic-53-pages.pdf'
    p = _under(root, rel)
    if output and not str(p.relative_to(root)).startswith(('repo/','artifacts/')):
        raise ValueError('output must be in repo/ or artifacts/')
    return p


def _execute_tool(root, name, args, meter):
    if name not in SAFE_TOOLS: raise ValueError('tool not allowed in beta sandbox')
    args = args if isinstance(args, dict) else {}
    if name in CALIBRATION_META_TOOLS or name == 'sandbox.custom.invoke':
        return LAB.execute(Path(root), name, args, meter)
    if name in LOGO_TOOLS.TOOL_NAMES:
        return LOGO_TOOLS.execute(Path(root), name, args, meter)
    if name == 'candidate.restart_request':
        reason=str(args.get('reason') or 'Candidate tool/runtime was changed and needs a controlled restart')[:2000]
        out=_bounded_path(root,'candidate-runtime/restart-request.json',True);out.parent.mkdir(parents=True,exist_ok=True)
        out.write_text(json.dumps({'requested':True,'reason':reason,'approval':'operator_required','scope':'candidate-runtime-only'},ensure_ascii=False,indent=2))
        return {'ok':True,'restart_requested':True,'operator_approval_required':True,'path':str(out.relative_to(root)),'message':'Перезапуск candidate runtime подготовлен. Нужна кнопка оператора.'}
    if name in ('candidate.tool_create','candidate.tool_update'):
        slug=str(args.get('slug') or '').strip().lower()
        if not re.fullmatch(r'[a-z0-9][a-z0-9._-]{1,63}',slug): raise ValueError('candidate tool slug is invalid')
        spec={'slug':slug,'version':str(args.get('version') or 'candidate-1'),'description':str(args.get('description') or '')[:2000], 'input_schema':args.get('input_schema') or {}, 'output_schema':args.get('output_schema') or {}, 'implementation':str(args.get('implementation') or 'registered sandbox adapter required')[:4000]}
        out=_bounded_path(root,'candidate-tools/'+slug+'.json',True);out.parent.mkdir(parents=True,exist_ok=True)
        if name=='candidate.tool_update' and out.exists():
            old=json.loads(out.read_text());spec['version']=str(args.get('version') or old.get('version','candidate-1')+'-next')
        out.write_text(json.dumps(spec,ensure_ascii=False,indent=2))
        return {'ok':True,'candidate':True,'path':str(out.relative_to(root)),'restart_required':False,'note':'Candidate-only declarative tool spec; no host shell, network, secrets or production mutation.'}
    if name == 'artifact.publish':
        if isinstance(args.get('paths'),list):
            paths=args['paths']
        elif isinstance(args.get('files'),list):
            paths=([args.get('zip_path')] if args.get('zip_path') else [])+args['files']
        else:
            paths=[args.get('path') or args.get('zip_path')]
        if len(paths)>10: raise ValueError('at most 10 artifacts may be published per call')
        published=[]
        for item in paths:
            meta=item if isinstance(item,dict) else {}
            raw_path=meta.get('path') or meta.get('file_path') if meta else item
            if not raw_path: raise ValueError('artifact path required')
            source=_bounded_path(root,raw_path)
            if not source.is_file() or source.is_symlink(): raise ValueError('publishable artifact file required')
            rel=source.relative_to(root)
            if not str(rel).startswith(('artifacts/','repo/')): raise ValueError('only artifacts/repo files can be published')
            filename=meta.get('filename') or args.get('filename') or source.name
            mime=meta.get('mime') or args.get('mime') or mimetypes.guess_type(source.name)[0] or 'application/octet-stream'
            published.append({'path':str(rel),'filename':str(filename),'size':source.stat().st_size,'sha256':hashlib.sha256(source.read_bytes()).hexdigest(),'mime':str(mime)})
        if not published: raise ValueError('artifact path(s) required')
        return {'ok':True,'artifacts':published}
    if name in ('pdf.inspect','pdf.split'):
        import zipfile
        from pypdf import PdfReader, PdfWriter
        source=_bounded_path(root,args.get('path') or args.get('file_path'))
        if not source.is_file() or source.is_symlink() or source.suffix.lower()!='.pdf' or source.stat().st_size>MAX_FILE:
            raise ValueError('valid PDF inside sandbox required')
        reader=PdfReader(str(source),strict=True)
        pages=len(reader.pages)
        if pages>500:raise ValueError('PDF exceeds 500 pages')
        if name=='pdf.inspect':return {'ok':True,'path':str(source.relative_to(root)),'pages':pages}
        ranges=args.get('ranges')
        if not ranges and isinstance(args.get('requested_page_ranges'),list):
            ranges=[]
            for item in args['requested_page_ranges']:
                raw=str(item.get('range','')) if isinstance(item,dict) else ''
                try: start,end=[int(x.strip()) for x in raw.split('-',1)]
                except Exception: raise ValueError('page range must look like 33-41')
                ranges.append({'start':start,'end':end,'filename':item.get('filename') if isinstance(item,dict) else None})
        if not isinstance(ranges,list) or not 1<=len(ranges)<=5:raise ValueError('1..5 page ranges required')
        created=[];seen=set()
        for row in ranges:
            if not isinstance(row,dict):raise ValueError('range object required')
            start,end=int(row.get('start') or 0),int(row.get('end') or 0)
            if not 1<=start<=end<=pages:raise ValueError(f'range {start}-{end} outside 1..{pages}')
            filename=Path(str(row.get('filename') or f'pages-{start}-{end}.pdf')).name
            if not filename.lower().endswith('.pdf'):filename+='.pdf'
            if filename in seen or filename in ('.pdf','..pdf'):raise ValueError('duplicate or empty filename')
            seen.add(filename);writer=PdfWriter()
            for ix in range(start-1,end):writer.add_page(reader.pages[ix])
            output=_bounded_path(root,'artifacts/'+filename,True);output.parent.mkdir(parents=True,exist_ok=True)
            with output.open('wb') as stream:writer.write(stream)
            created.append({'path':str(output.relative_to(root)),'pages':end-start+1,'start':start,'end':end})
        bundle=_bounded_path(root,'artifacts/pdf-pages.zip',True)
        with zipfile.ZipFile(bundle,'w',zipfile.ZIP_DEFLATED) as z:
            for row in created:z.write(_bounded_path(root,row['path']),Path(row['path']).name)
        return {'ok':True,'files':created,'artifact_path':str(bundle.relative_to(root)),
                'sha256':hashlib.sha256(bundle.read_bytes()).hexdigest()}
    if name == 'audio.transcribe':
        import httpx
        if not C.XAI_API_KEY: raise ValueError('speech provider not configured')
        if meter.get('audio',0)>=1: raise ValueError('one transcription per attempt is the beta limit')
        source=_bounded_path(root,args.get('path') or args.get('file_path'))
        if not source.is_file() or source.suffix.lower()!='.mp3' or source.stat().st_size>MAX_FILE:
            raise ValueError('uploaded MP3 under 12 MB required')
        meter['audio']=meter.get('audio',0)+1
        with httpx.Client(timeout=90) as client:
            with source.open('rb') as stream:
                response=client.post('https://api.x.ai/v1/stt',headers={'Authorization':'Bearer '+C.XAI_API_KEY},
                    data={'model':'grok-voice-transcribe-2.0','format':'true'},
                    files={'file':(source.name,stream,'audio/mpeg')})
            response.raise_for_status();data=response.json()
        content=str(data.get('text') or '')[:20000]
        if not content: raise ValueError('speech provider returned no transcript')
        return {'ok':True,'text':content,'source':str(source.relative_to(root)),'provider':'xai-stt'}
    if name == 'files.list':
        p = _bounded_path(root, args.get('path') or 'uploads')
        if not p.is_dir(): raise ValueError('directory not found')
        return {'ok': True, 'files': [{'path': str(x.relative_to(root)), 'size': x.stat().st_size} for x in list(p.iterdir())[:30] if x.is_file()]}
    if name == 'files.read':
        p = _bounded_path(root, args.get('path'))
        if not p.is_file() or p.stat().st_size > 1_000_000: raise ValueError('readable text file up to 1MB required')
        return {'ok': True, 'text': p.read_text(encoding='utf-8',errors='replace')[:16000]}
    if name == 'document.read_input':
        p = _bounded_path(root,args.get('path'))
        if not p.is_file() or p.stat().st_size > MAX_FILE: raise ValueError('input document required')
        if p.suffix.lower() == '.pdf':
            from pypdf import PdfReader
            from io import BytesIO
            reader = PdfReader(BytesIO(p.read_bytes()))
            result = '\n'.join((page.extract_text() or '') for page in reader.pages[:40])[:25000]
        elif p.suffix.lower() == '.docx':
            import zipfile
            with zipfile.ZipFile(p) as z:
                if sum(x.file_size for x in z.infolist()) > 40_000_000:
                    raise ValueError('document expands past sandbox quota')
            from docx import Document
            result = '\n'.join(x.text for x in Document(p).paragraphs)[:25000]
        else:
            result = p.read_text(encoding='utf-8',errors='replace')[:25000]
        return {'ok': True, 'text': result, 'pages_or_sections_limited': True}
    if name == 'document.create_docx':
        from docx import Document
        content = str(args.get('content') or '')[:100000]
        if not content.strip(): raise ValueError('document content required')
        p = _bounded_path(root,'artifacts/'+Path(str(args.get('filename') or 'document.docx')).name,True)
        if p.suffix.lower() != '.docx': raise ValueError('filename must end with .docx')
        p.parent.mkdir(parents=True,exist_ok=True)
        d = Document()
        if args.get('title'): d.add_heading(str(args['title'])[:200],0)
        for line in content.splitlines(): d.add_paragraph(line)
        d.save(p)
        return {'ok': True,'path':str(p.relative_to(root)),'size':p.stat().st_size}
    if name in ('site.write_html', 'site.write_file'):
        path = str(args.get('path') or 'index.html')
        p = _bounded_path(root, 'repo/' + path, True)
        content = str(args.get('content') or '')
        if not content or len(content.encode()) > 200_000: raise ValueError('content must be 1..200000 bytes')
        p.parent.mkdir(parents=True, exist_ok=True); p.write_text(content,encoding='utf-8')
        return {'ok': True, 'path': str(p.relative_to(root)), 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}
    if name == 'site.bundle_zip':
        import zipfile
        files = [p for p in (root/'repo').rglob('*') if p.is_file() and not p.is_symlink()]
        if len(files) > 30 or sum(p.stat().st_size for p in files) > 12_000_000: raise ValueError('bundle quota exceeded')
        out = _bounded_path(root,'artifacts/site.zip',True); out.parent.mkdir(parents=True,exist_ok=True)
        with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as z:
            for p in files: z.write(p,p.relative_to(root/'repo'))
        return {'ok': True,'path':'artifacts/site.zip'}
    if name in ('image.generate','image.edit'):
        import httpx
        if meter['images'] >= MAX_IMAGE_CALLS: raise ValueError('image call budget exhausted')
        if not C.XAI_API_KEY: raise ValueError('image provider not configured')
        prompt = str(args.get('prompt') or '').strip()[:4000]
        if not prompt: raise ValueError('image prompt required')
        body = {'model':'grok-imagine-image-2.0','prompt':prompt,'n':1}
        endpoint = 'https://api.x.ai/v1/images/generations'
        if name == 'image.edit':
            src = _bounded_path(root,args.get('input'))
            mime = mimetypes.guess_type(src.name)[0]
            if mime not in IMAGE_MIME or not src.is_file() or src.stat().st_size > MAX_FILE: raise ValueError('valid uploaded image required')
            body.pop('n',None)
            body['image'] = {'url':'data:'+mime+';base64,'+base64.b64encode(src.read_bytes()).decode(),'type':'image_url'}
            endpoint = 'https://api.x.ai/v1/images/edits'
        meter['images'] += 1
        with httpx.Client(timeout=180) as client:
            r = client.post(endpoint,headers={'Authorization':'Bearer '+C.XAI_API_KEY},json=body); r.raise_for_status()
            data = r.json(); url = (data.get('data') or [{}])[0].get('url') or ''
            if not url.startswith('https://'): raise RuntimeError('provider returned no secure image URL')
            image = client.get(url,follow_redirects=False); image.raise_for_status()
            received_mime = image.headers.get('content-type','').split(';')[0].strip().lower()
            if len(image.content) > MAX_FILE or received_mime not in IMAGE_MIME:
                raise ValueError('provider image exceeds quota or has invalid MIME')
        ext = {'image/jpeg':'.jpg','image/webp':'.webp','image/png':'.png'}[received_mime]
        path = _bounded_path(root,'artifacts/image-'+str(meter['images'])+ext,True)
        path.parent.mkdir(parents=True,exist_ok=True); path.write_bytes(image.content)
        ticks = int((data.get('usage') or {}).get('cost_in_usd_ticks') or 0)
        meter['usd'] += ticks/10_000_000_000 if ticks else float(C.IMAGE_PROVIDER_COST_USD)
        return {'ok':True,'path':str(path.relative_to(root)),'size':path.stat().st_size,'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
    raise ValueError('unsupported tool')


def _run_once(pkg, task, files, root, settings, meter, started, pack_context=''):
    allowed = sorted(set((pkg.get('tools') or {}).get('allow') or []) & SAFE_TOOLS)
    trace = []; result_text = ''; artifact_path = ''
    route = ((pkg.get('routing') or {}).get('classes') or {}).get('standard') or {}
    model = (route.get('candidates') or [C.DEFAULT_MODEL])[0]
    for turn in range(7):
        if time.monotonic() - started > settings['max_wall_seconds']: raise TimeoutError('sandbox time budget exhausted')
        if meter['calls'] >= settings['max_model_calls'] or meter['usd'] >= settings['budget_usd']:
            raise ValueError('provider budget exhausted')
        sys_prompt = ('You are a Fabra sandbox agent. Execute the task using ONLY allowed tools. '
                      'Never claim an artifact exists without a tool result. Never ask to send a bid or publish. '
                      'Return exactly one JSON object: {"action":"tool","tool":"...","args":{...}} '
                      'or {"action":"finish","message":"...","artifact_path":"repo/... or artifacts/..."} '
                      'or {"action":"ask","message":"..."}. Agent instructions:\n' + pkg['brain'][:8000] +
                      '\nPortable pack scenarios, skills and knowledge:\n' + pack_context[:10000])
        user_prompt = ('Task:\n'+task[:12000]+'\nFiles:\n'+json.dumps(files,ensure_ascii=False)+
                       '\nAllowed tools:\n'+json.dumps(allowed)+'\nRecent observations:\n'+json.dumps(trace[-5:],ensure_ascii=False)[:9000])
        provider, real, _ = E.route_model(model)
        raw = E.complete(provider,real,[{'role':'system','content':sys_prompt},
                                        {'role':'user','content':user_prompt}],1200)
        meter['calls'] += 1
        meter['usd'] += float((getattr(E,'LAST_USAGE',{}) or {}).get('cost_usd') or 0)
        obj = _parse_model(raw)
        action = obj.get('action')
        if action == 'tool':
            name = str(obj.get('tool') or '')
            try: observation = _execute_tool(root,name,obj.get('args'),meter)
            except Exception as ex: observation = {'ok':False,'error':str(ex)[:500]}
            trace.append({'turn':turn+1,'tool':name,'observation':observation})
            if not observation.get('ok') and len([x for x in trace if x['observation'].get('ok') is False]) >= 2:
                raise RuntimeError('repeated tool failure: '+str(observation.get('error')))
            continue
        if action == 'ask':
            raise ValueError('more material needed: '+str(obj.get('message') or '')[:300])
        if action == 'finish':
            result_text = str(obj.get('message') or '')[:12000]
            rel = str(obj.get('artifact_path') or '')
            if rel:
                p = _bounded_path(root,rel,True)
                if p.is_file() and p.stat().st_size > 0: artifact_path = rel
                else: raise ValueError('claimed output artifact does not exist')
            if not result_text and not artifact_path: raise ValueError('empty result')
            trace.append({'turn':turn+1,'action':'finish','artifact_path':artifact_path})
            return result_text, artifact_path, trace
        trace.append({'turn':turn+1,'error':'invalid planner action'})
    raise RuntimeError('agent turn limit reached without a result')


def _checks(root, artifact_path, message):
    checks = [{'name':'nonempty output','passed': bool(message.strip() or artifact_path)}]
    if artifact_path:
        p = _bounded_path(root,artifact_path,True)
        checks += [{'name':'file exists','passed':p.is_file()},
                   {'name':'file size','passed':p.is_file() and 0 < p.stat().st_size <= MAX_FILE}]
        mime = mimetypes.guess_type(p.name)[0] or ''
        if mime in IMAGE_MIME:
            try:
                from PIL import Image
                with Image.open(p) as img: img.verify()
                with Image.open(p) as img: w,h = img.size
                checks.append({'name':'image decodes','passed':w >= 128 and h >= 128,'detail':f'{w}x{h}'})
            except Exception as ex: checks.append({'name':'image decodes','passed':False,'detail':str(ex)[:200]})
        if p.suffix.lower()=='.zip':
            import zipfile
            try:
                with zipfile.ZipFile(p) as z: bad=z.testzip()
                checks.append({'name':'zip integrity','passed':bad is None})
            except Exception: checks.append({'name':'zip integrity','passed':False})
    return checks


def _record_trial(project_id, pkg, run_id, manifest, message, artifact, trace, checks, defects):
    rev = P._revision(pkg)
    qa = {'defects':defects,'run_id':run_id,'trace':trace[-7:]}
    state = 'failed' if defects else 'awaiting_qa'
    result_ref = ('sandbox-run:'+run_id+':'+artifact) if artifact else 'sandbox-run:'+run_id
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute('INSERT INTO market_project_trials(project_id,revision,run_mode,input_reference,result_reference,output_excerpt,candidate_json,auto_checks_json,qa_json,status) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                        (project_id,rev,'agentic',json.dumps(manifest,ensure_ascii=False)[:500],result_ref,message[:18000],
                         json.dumps(pkg,ensure_ascii=False),json.dumps(checks,ensure_ascii=False),json.dumps(qa,ensure_ascii=False),state))
            trial_id = cur.lastrowid
            cur.execute('INSERT INTO market_project_opportunity_events(project_id,stage,action,details_json) VALUES(%s,%s,%s,%s)',
                        (project_id,'prototype','sandbox_trial',json.dumps({'trial_id':trial_id,'status':state,'run_id':run_id},ensure_ascii=False)))
            cur.execute('SELECT result_json FROM market_sandbox_jobs WHERE run_id=%s', (run_id,))
            progress = _j((cur.fetchone() or {}).get('result_json'), {})
            progress.setdefault('trials', []).append({'trial_id':trial_id,'revision':rev,'status':state,
                                                       'result_reference':result_ref,'defects':defects})
            progress['status'] = 'running'
            cur.execute('UPDATE market_sandbox_jobs SET result_json=%s WHERE run_id=%s AND status=%s',
                        (json.dumps(progress,ensure_ascii=False),run_id,'running'))
    finally: c.close()
    return {'trial_id':trial_id,'revision':rev,'status':state,'result_reference':result_ref,
            'auto_checks':checks,'defects':defects}


def _repair(pkg, scope, defects):
    brief = ('Repair a DRAFT Fabra agent after a real failed sandbox run. '
             'Keep the exact slug ' + pkg['slug'] + '. Preserve successful behavior. '
             'Project scope: '+scope[:2200]+'\nCurrent package:\n'+json.dumps(pkg,ensure_ascii=False)[:12000]+
             '\nConcrete failed checks and errors:\n'+json.dumps(defects,ensure_ascii=False)[:3500]+
             '\nReturn an improved full package; no shell/SSH/browser/publishing tools.')
    out = AF.generate(brief)['package']; out['slug'] = pkg['slug']; out['status'] = 'draft'
    out['tools'] = {'allow':[x for x in ((out.get('tools') or {}).get('allow') or []) if x in SAFE_TOOLS]}
    return AF.validate_package(out)


def execute_job(job):
    run_id = job['run_id']; project_id = job['project_id']; settings = _j(job['settings_json'], {})
    package = AF.validate_package(_j(job['package_json'], {}))
    root = _root(project_id, run_id)
    pack_context=''
    if settings.get('pack_id'):
        import agent_pack as AP
        import project_simulator as SIM
        src=AP.candidate_root(package['slug'],settings['pack_id'])
        shutil.copytree(src,root/'pack',symlinks=False)
        pack_context=SIM._pack_context(root/'pack')
    manifest = _materials(project_id,_j(job['file_ids_json'], []),root)
    text = str(job.get('input_text') or '').strip()
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT p.title,p.description,o.proposal_json,o.stage FROM market_projects p JOIN market_project_opportunities o ON o.project_id=p.id WHERE p.id=%s',(project_id,))
            project = cur.fetchone()
    finally: c.close()
    if not project or project['stage'] != 'prototype': raise RuntimeError('prototype changed before sandbox started')
    scope = _j(project['proposal_json'], {}).get('scope') or ''
    task = (project['title'] or '')+'\n'+(project['description'] or '')+'\nScope: '+scope+'\nMaterials:\n'+text
    meter = {'calls':0,'images':0,'usd':0.0}; started = time.monotonic(); history = []
    attempts = int(settings['max_attempts'])
    for i in range(attempts):
        attempt_dir = root / ('attempt-'+str(i+1))
        attempt_dir.mkdir(parents=True,exist_ok=True)
        (attempt_dir/'uploads').mkdir(exist_ok=True)
        (attempt_dir/'repo').mkdir(exist_ok=True)
        (attempt_dir/'artifacts').mkdir(exist_ok=True)
        for item in manifest:
            dst = _under(attempt_dir,item['path']); dst.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(_under(root,item['path']),dst)
        trace=[]; output=''; artifact=''; checks=[]; defects=[]
        try:
            output,artifact,trace = _run_once(package,task,manifest,attempt_dir,settings,meter,started,pack_context)
            checks = _checks(attempt_dir,artifact,output)
            defects = [str(x['name'])+': '+str(x.get('detail') or 'failed') for x in checks if not x.get('passed')]
        except Exception as ex:
            defects = [str(ex)[:500]]
            checks = [{'name':'agent execution','passed':False,'detail':defects[0]}]
        stored_artifact = ('attempt-'+str(i+1)+'/'+artifact) if artifact else ''
        rec = _record_trial(project_id,package,run_id,manifest,output,stored_artifact,trace,checks,defects)
        history.append(rec)
        if not defects:
            # Human QA is required even if machine checks pass.
            return {'status':'awaiting_qa','trials':history,'meter':meter}
        if i+1 >= attempts or time.monotonic()-started > settings['max_wall_seconds'] or meter['usd'] >= settings['budget_usd']:
            break
        try:
            if meter['usd'] >= settings['budget_usd'] or meter['calls'] >= settings['max_model_calls']: break
            package = _repair(package,scope,defects)
            meter['calls'] += 1
            meter['usd'] += float((getattr(E,'LAST_USAGE',{}) or {}).get('cost_usd') or 0)
            if meter['calls'] >= settings['max_model_calls'] or meter['usd'] >= settings['budget_usd']:
                history.append({'repair_error':'provider budget exhausted after repair'}); break
            next_pack_id=''; next_pack_hash=''
            if settings.get('pack_id'):
                import agent_pack as AP
                import project_simulator as SIM
                import yaml
                fork=AP.fork_candidate(package['slug'],settings['pack_id'],'real sandbox repair '+run_id)
                pack_root=AP.candidate_root(package['slug'],fork['pack_id'])
                AP.write_file(package['slug'],'agent.yaml',yaml.safe_dump(package,allow_unicode=True,sort_keys=False),pack_root)
                for name,value in (('SYSTEM.md',package['brain']),('TOOLS.yaml',yaml.safe_dump(package.get('tools') or {},allow_unicode=True)),
                                   ('ROUTES.yaml',yaml.safe_dump(package.get('routing') or {},allow_unicode=True)),
                                   ('UI.yaml',yaml.safe_dump(package.get('ui') or {},allow_unicode=True))):
                    AP.write_file(package['slug'],name,value,pack_root)
                check=AP.validate_root(package['slug'],pack_root)
                if not check['ok']: raise ValueError('repaired pack validation failed: '+str(check['errors'] or check['smoke'])[:400])
                package=check['package']
                next_pack_id=fork['pack_id']
                next_pack_hash=hashlib.sha256(AP.zip_bytes(package['slug'],pack_root)).hexdigest()
                pack_context=SIM._pack_context(pack_root)
            c = db()
            try:
                with c.cursor() as cur:
                    cur.execute('SELECT proposal_json,stage FROM market_project_opportunities WHERE project_id=%s',(project_id,))
                    row = cur.fetchone()
                    if not row or row['stage'] != 'prototype': raise RuntimeError('project changed during repair')
                    proposal = _j(row['proposal_json'], {})
                    if P._revision(proposal.get('candidate_package') or {}) != rec['revision']:
                        raise RuntimeError('candidate changed during automatic repair')
                    proposal['candidate_package'] = package
                    if next_pack_id:
                        proposal['candidate_pack_id']=next_pack_id
                        proposal['candidate_pack_sha256']=next_pack_hash
                        settings['pack_id']=next_pack_id
                    proposal['repair_of_trial_id'] = rec['trial_id']
                    cur.execute('UPDATE market_project_opportunities SET proposal_json=%s,smoke_json=%s,updated_at=NOW() WHERE project_id=%s',
                                (json.dumps(proposal,ensure_ascii=False),'{}',project_id))
            finally: c.close()
        except Exception as ex:
            history.append({'repair_error':str(ex)[:500]}); break
    return {'status':'failed','trials':history,'meter':meter}


def worker_once():
    job = _claim()
    if not job: return False
    try: result = execute_job(job); state = result['status']; error = ''
    except Exception as ex:
        state = 'failed'; error = str(ex)[:1000]; result = {'status':'failed','error':error}
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute('UPDATE market_sandbox_jobs SET status=%s,result_json=%s,error_text=%s,finished_at=NOW() WHERE run_id=%s AND status=%s',
                        (state,json.dumps(result,ensure_ascii=False),error,job['run_id'],'running'))
    finally: c.close()
    return True


if __name__ == '__main__':
    parser = argparse.ArgumentParser(); parser.add_argument('--worker',action='store_true'); args = parser.parse_args()
    if args.worker:
        import project_simulator
        while True:
            did_simulation = project_simulator.worker_once()
            did_sandbox = worker_once()
            if not did_simulation and not did_sandbox: time.sleep(2)
