"""Curated production and sandbox-only JobLock tool registries.

Production packages use only registered atomic adapters; production dispatch never
executes agent-authored code. Draft-only custom Python tools are available solely in
Hermes calibration through the OS-isolated sandbox runner. Provider-backed operations
remain separately registered and metered.
"""
from __future__ import annotations
import json, subprocess, shlex, shutil, base64, mimetypes, csv, re, zipfile
from pathlib import Path
from html.parser import HTMLParser
from urllib.parse import urljoin
import httpx
import config as C
import workspace_core as W

REGISTRY = {
    "files.list": {"risk":"low","group":"files","description":"Показываю файлы рабочей области","approval":"never"},
    "files.read": {"risk":"low","group":"files","description":"Читаю файл из рабочей области","approval":"never"},
    "shell.readonly": {"risk":"medium","group":"dev","description":"Выполняю безопасную диагностическую команду","approval":"never"},
    "ssh.inspect": {"risk":"medium","group":"remote","description":"Диагностирую подключённый сервер по SSH","approval":"never"},
    "ssh.exec_write": {"risk":"high","group":"remote","description":"Выполняю изменение на удалённом сервере","approval":"required"},
    "artifact.publish": {"risk":"low","group":"output","description":"Публикую готовый файл","approval":"never"},
    "pdf.inspect": {"risk":"low","group":"documents","description":"Проверяю PDF и число страниц","approval":"never"},
    "pdf.split": {"risk":"low","group":"documents","description":"Извлекаю диапазоны страниц PDF в отдельные файлы","approval":"never"},
    "document.latest": {"risk":"low","group":"documents","description":"Читаю последнюю версию документа для правок","approval":"never"},
    "document.template": {"risk":"low","group":"documents","description":"Открываю базовый шаблон договора этого агента","approval":"never"},
    "candidate.tool_create": {"risk":"low","group":"candidate","description":"Создаю версионированную спецификацию инструмента в sandbox candidate workspace","approval":"never"},
    "candidate.tool_update": {"risk":"low","group":"candidate","description":"Обновляю candidate-спецификацию инструмента после проверки дефекта","approval":"never"},
    "candidate.restart_request": {"risk":"medium","group":"candidate","description":"Готовлю запрос на перезапуск candidate runtime после правки","approval":"required"},
    "document.read_input": {"risk":"low","group":"documents","description":"Извлекаю текст из загруженного DOCX, PDF или TXT","approval":"never","args_hint":{"path":"uploads/source.docx"}},
    "document.create_docx": {"risk":"low","group":"documents","description":"Создаю новую версию редактируемого Word-документа","approval":"never","args_hint":{"title":"Название документа","content":"Полный документ в Markdown","filename":"document.docx"}},
    "media.probe": {"risk":"low","group":"video","description":"Проверяю параметры медиафайла","approval":"never"},
    "video.trim": {"risk":"low","group":"video","description":"Обрезаю видео до нужного фрагмента","approval":"never"},
    "video.resize": {"risk":"low","group":"video","description":"Привожу видео к нужному формату","approval":"never"},
    "video.concat": {"risk":"low","group":"video","description":"Склеиваю сцены в один ролик","approval":"never"},
    "video.overlay_text": {"risk":"low","group":"video","description":"Добавляю текст и подводки на видео","approval":"never"},
    "video.add_audio": {"risk":"low","group":"video","description":"Добавляю музыку или озвучку","approval":"never"},
    "video.image_to_clip": {"risk":"low","group":"video","description":"Создаю видеосцену из изображения","approval":"never"},
    "video.export": {"risk":"low","group":"output","description":"Экспортирую финальный MP4","approval":"never"},
    "video.generate": {"risk":"medium","group":"generation","description":"Генерирую новую видеосцену через подключённого провайдера","approval":"never","adapter":"video_generation"},
    "image.generate": {"risk":"medium","group":"generation","description":"Генерирую новое изображение через Grok Imagine","approval":"never","args_hint":{"prompt":"string","filename":"result.jpg","aspect_ratio":"optional"}},
    "music.generate": {"risk":"medium","group":"generation","description":"Генерирую песню с вокалом через MiniMax Music 2.6","approval":"never","args_hint":{"lyrics":"song lyrics or order description","prompt":"production prompt","duration":"seconds"}},
    "image.edit": {"risk":"medium","group":"generation","description":"Редактирую загруженное изображение через Grok Imagine","approval":"never","args_hint":{"input":"workspace path from context.primary_file","prompt":"precise edit instruction","filename":"result.jpg"}},
    "image.edit_batch": {"risk":"medium","group":"generation","description":"Пакетно обрабатываю изображения через Grok Imagine","approval":"never","args_hint":{"inputs":["workspace paths"],"prompt":"shared edit instruction","filename_prefix":"result"}},
    "image.merge_prompt": {"risk":"medium","group":"generation","description":"Объединяю два изображения по промту","approval":"never"},
    "audio.transcribe": {"risk":"medium","group":"generation","description":"Распознаю аудио в текст","approval":"never","adapter":"speech_to_text"},
    "audio.synthesize": {"risk":"medium","group":"generation","description":"Создаю дикторскую аудиодорожку","approval":"never","adapter":"text_to_speech"},
    "web.extract_text": {"risk":"low","group":"web","description":"Извлекаю видимый текст публичной веб-страницы","approval":"never","args_hint":{"url":"https://...","filename":"page.txt"}},
    "web.extract_links": {"risk":"low","group":"web","description":"Собираю ссылки публичной веб-страницы в CSV","approval":"never","args_hint":{"url":"https://...","filename":"links.csv"}},
    "site.write_html": {"risk":"low","group":"code","description":"Создаю готовый HTML-файл сайта в workspace","approval":"never","args_hint":{"path":"index.html","content":"complete self-contained HTML"}},
    "site.write_file": {"risk":"medium","group":"code","description":"Создаю или изменяю файл проекта в workspace","approval":"never","args_hint":{"path":"relative project path","content":"complete file content"}},
    "site.bundle_zip": {"risk":"low","group":"output","description":"Собираю файлы проекта в ZIP-артефакт","approval":"never"},
}

# Candidate-only tools are visible to the calibration sandbox validator but are
# intentionally absent from the production manifest and dispatch surface.
SANDBOX_ONLY_REGISTRY = {
    "sandbox.code.read": {"risk":"low","group":"sandbox-lab","description":"Читаю исходный код собственного candidate-инструмента","approval":"never","sandbox_only":True},
    "sandbox.code.write": {"risk":"medium","group":"sandbox-lab","description":"Создаю кандидатный Python-инструмент в изолированном Agent Pack","approval":"never","sandbox_only":True},
    "sandbox.code.test": {"risk":"medium","group":"sandbox-lab","description":"Запускаю кандидатный Python-инструмент в OS-изолированной песочнице","approval":"never","sandbox_only":True},
    "sandbox.scenario.write": {"risk":"low","group":"sandbox-lab","description":"Создаю проверяемые JSON-сценарии кандидатного инструмента","approval":"never","sandbox_only":True},
    "sandbox.scenario.run": {"risk":"medium","group":"sandbox-lab","description":"Проверяю инструмент на открытых и закрытых сценариях","approval":"never","sandbox_only":True},
    "sandbox.candidate.commit": {"risk":"medium","group":"sandbox-lab","description":"Сохраняю в candidate только инструмент, прошедший сценарии и smoke-проверку","approval":"never","sandbox_only":True},
    "sandbox.custom.invoke": {"risk":"medium","group":"sandbox-lab","description":"Вызываю собственный Python-инструмент кандидата в OS-изолированной песочнице","approval":"never","sandbox_only":True},
    "logo.svg.generate": {"risk":"low","group":"sandbox-media","description":"Создаю три безопасных редактируемых SVG-концепта логотипа","approval":"never","sandbox_only":True,"args_hint":{"brand_name":"Fabra Test Logo"}},
    "logo.png.render": {"risk":"low","group":"sandbox-media","description":"Рендерю PNG-превью из контролируемой SVG-геометрии локально","approval":"never","sandbox_only":True},
    "logo.bundle.validate": {"risk":"low","group":"sandbox-media","description":"Проверяю варианты, компоновки, SVG, PNG, контраст и отсутствие активного содержимого","approval":"never","sandbox_only":True},
    "logo.bundle.zip": {"risk":"low","group":"sandbox-media","description":"Собираю проверенные SVG и PNG логотипа в ZIP","approval":"never","sandbox_only":True},
}

SAFE_COMMANDS = {"pwd","ls","find","du","df","cat","head","tail","grep","git status","git diff","python --version","php -v","node --version","nginx -t"}

def manifest(include_sandbox=False):
    rows=dict(REGISTRY)
    if include_sandbox:
        rows.update(SANDBOX_ONLY_REGISTRY)
    return [{"id":k, **v} for k,v in rows.items()]

def validate_tool_ids(ids, allow_sandbox=False):
    known=set(REGISTRY)
    if allow_sandbox:
        known.update(SANDBOX_ONLY_REGISTRY)
    bad=[x for x in (ids or []) if x not in known]
    if bad: raise ValueError("unknown tools: "+", ".join(bad))
    return list(ids or [])

def _inside(root: Path, rel: str) -> Path:
    p=(root/rel).resolve()
    if root.resolve() not in p.parents and p != root.resolve():
        raise ValueError("path escapes workspace")
    return p

def _rel(root: Path, p: Path) -> str:
    return str(p.resolve().relative_to(root.resolve()))

def _ffmpeg():
    exe=shutil.which("ffmpeg")
    if not exe: raise RuntimeError("ffmpeg is not installed in this environment")
    return exe

def _ffprobe():
    exe=shutil.which("ffprobe")
    if not exe: raise RuntimeError("ffprobe is not installed in this environment")
    return exe

def _run(argv, cwd: Path, timeout=180):
    cp=subprocess.run(argv,cwd=cwd,text=True,capture_output=True,timeout=timeout)
    if cp.returncode != 0:
        raise RuntimeError((cp.stderr or cp.stdout or "command failed")[-4000:])
    return cp

def _out(root: Path, name: str) -> Path:
    d=root/"artifacts"/"generated"; d.mkdir(parents=True,exist_ok=True)
    return _inside(root, "artifacts/generated/"+Path(name).name)


class _PageParser(HTMLParser):
    def __init__(self, base_url=''):
        super().__init__(convert_charrefs=True); self.base=base_url; self.text=[]; self.links=[]; self._skip=0; self._href=None; self._alink=[]
    def handle_starttag(self, tag, attrs):
        if tag in ('script','style','noscript','svg'): self._skip += 1
        if tag=='a':
            self._href=dict(attrs).get('href'); self._alink=[]
    def handle_endtag(self, tag):
        if tag in ('script','style','noscript','svg') and self._skip: self._skip -= 1
        if tag=='a' and self._href:
            label=' '.join(' '.join(self._alink).split())
            self.links.append((urljoin(self.base,self._href),label)); self._href=None; self._alink=[]
    def handle_data(self, data):
        if self._skip:return
        t=' '.join(data.split())
        if not t:return
        self.text.append(t)
        if self._href is not None:self._alink.append(t)

def _download_image_result(root: Path, order_number: str, data: dict, filename: str):
    rows=data.get('data') or []
    if not rows or not rows[0].get('url'): raise RuntimeError('image provider returned no URL')
    url=rows[0]['url']; resp=httpx.get(url,timeout=120); resp.raise_for_status()
    mime=rows[0].get('mime_type') or resp.headers.get('content-type') or 'image/jpeg'
    ext=mimetypes.guess_extension(mime.split(';')[0]) or '.jpg'
    name=Path(filename or ('image-result'+ext)).stem + ext
    out=_out(root,name); out.write_bytes(resp.content)
    art=W.create_artifact(order_number,out,'image',name,mime)
    usage=data.get('usage') or {}; ticks=int(usage.get('cost_in_usd_ticks') or 0)
    provider_cost=ticks/10_000_000_000 if ticks else float(getattr(C,'IMAGE_PROVIDER_COST_USD',0.02))
    return {'ok':True,'path':_rel(root,out),'artifact':art,'provider_cost_usd':provider_cost}

def _xai_headers():
    if not getattr(C,'XAI_API_KEY',''): raise RuntimeError('XAI_API_KEY is not configured')
    return {'Authorization':'Bearer '+C.XAI_API_KEY,'Content-Type':'application/json'}

def execute(order_number: str, tool_id: str, args: dict) -> dict:
    if tool_id in SANDBOX_ONLY_REGISTRY:
        raise PermissionError("tool is sandbox-only; use the beta calibration gateway")
    if tool_id not in REGISTRY: raise ValueError("tool not registered")
    ws=W.get_workspace(order_number)
    if not ws: raise ValueError("workspace missing")
    root=W.workspace_dir(ws["workspace_id"])
    spec=REGISTRY[tool_id]
    W.emit(order_number,"tool.started",spec["description"],{"tool":tool_id,"args":{k:v for k,v in (args or {}).items() if k not in ('secret','password','token')}})
    if spec.get("approval")=="required":
        return {"ok":False,"approval":W.request_approval(order_number,tool_id,args.get("reason") or f"Разрешить {tool_id}",spec["risk"],args)}

    if tool_id=="files.list":
        p=_inside(root,str(args.get("path") or ".")); rows=[]
        for x in sorted(p.iterdir())[:500]: rows.append({"name":x.name,"type":"dir" if x.is_dir() else "file","size":x.stat().st_size if x.is_file() else None})
        result={"ok":True,"items":rows}
    elif tool_id=="files.read":
        p=_inside(root,str(args.get("path") or "")); result={"ok":True,"text":p.read_text(encoding="utf-8",errors="replace")[:200000]}
    elif tool_id=="shell.readonly":
        command=str(args.get("command") or "").strip(); allowed=any(command==s or command.startswith(s+" ") for s in SAFE_COMMANDS)
        if not allowed: raise PermissionError("command is not in readonly allowlist")
        cp=subprocess.run(command,cwd=root,shell=True,text=True,capture_output=True,timeout=30)
        result={"ok":cp.returncode==0,"code":cp.returncode,"stdout":cp.stdout[-20000:],"stderr":cp.stderr[-10000:]}
    elif tool_id=="ssh.inspect":
        result={"ok":False,"adapter_required":True,"message":"Attach an SSH connection adapter to enable remote inspection."}
    elif tool_id=="artifact.publish":
        art=W.create_artifact(order_number,_inside(root,str(args.get("path") or "")),args.get("type") or "file",args.get("filename"),args.get("mime") or "application/octet-stream")
        result={"ok":True,"artifact":art}
    elif tool_id=="document.latest":
        import document_flow as DF
        result=DF.latest(order_number)
    elif tool_id=="document.template":
        import document_flow as DF
        result=DF.template(order_number)
    elif tool_id=="document.read_input":
        import document_flow as DF
        result=DF.read_input(order_number,args)
    elif tool_id=="document.create_docx":
        import document_flow as DF
        result=DF.create_docx(order_number,args)
    elif tool_id in ("audio.transcribe","audio.synthesize","image.merge_prompt"):
        result={"ok":False,"adapter_required":True,"adapter":spec.get("adapter") or "image_merge","message":"Provider adapter is not configured yet."}
    elif tool_id=="video.generate":
        result={"ok":False,"adapter_required":True,"adapter":spec.get("adapter"),"message":"Video generation provider adapter is not configured yet; local video editing remains available."}
    elif tool_id=="music.generate":
        import time as _time, urllib.request as _ur
        lyrics=str(args.get("lyrics") or "").strip()
        prompt=str(args.get("prompt") or "").strip()
        if not lyrics or not prompt: raise ValueError("music.generate requires separate lyrics and prompt")
        if lyrics==prompt or any(x in lyrics for x in ("Текст песни:","Музыкальный промпт:","Название:")):
            raise ValueError("Raw user message must not be passed as both prompt and lyrics")
        tags={"[verse]":"[Verse]","[pre-chorus]":"[Pre Chorus]","[pre chorus]":"[Pre Chorus]","[chorus]":"[Chorus]","[bridge]":"[Bridge]","[outro]":"[Outro]","[intro]":"[Intro]","[hook]":"[Hook]","[inst]":"[Inst]","[solo]":"[Solo]"}
        for old_tag,new_tag in tags.items(): lyrics=lyrics.replace(old_tag,new_tag).replace(old_tag.lower(),new_tag)
        prompt=re.sub(r'\binstrumental\b','vocal',prompt,flags=re.I)[:2000]
        lyrics=lyrics[:3500]
        key=getattr(C,'FAL_KEY','') or __import__('os').getenv('FAL_KEY','')
        if not key: raise RuntimeError('FAL_KEY is not configured')
        payload={"prompt":prompt,"lyrics":lyrics}
        headers={'Authorization':'Key '+key,'Content-Type':'application/json','Accept':'application/json'}
        def _call(url,method='GET',data=None):
            rq=_ur.Request(url,headers=headers,method=method,data=(json.dumps(data).encode() if data is not None else None))
            with _ur.urlopen(rq,timeout=45) as rr:return json.loads(rr.read())
        endpoint='fal-ai/minimax-music/v2.6'; base='https://queue.fal.run/'+endpoint
        first=_call(base,'POST',payload); rid=first.get('request_id')
        if not rid: raise RuntimeError('music provider did not return request_id')
        status_url=first.get('status_url') or base+'/requests/'+rid+'/status'; response_url=first.get('response_url') or base+'/requests/'+rid
        deadline=_time.time()+300; audio_url=''
        while _time.time()<deadline:
            state=_call(status_url).get('status')
            if state=='COMPLETED':
                data=_call(response_url); audio=data.get('audio') or data.get('audio_file'); audio_url=audio.get('url') if isinstance(audio,dict) else audio; break
            if state in ('FAILED','CANCELLED'): raise RuntimeError('music provider '+str(state).lower())
            _time.sleep(2)
        if not audio_url: raise RuntimeError('music provider timeout or empty audio')
        out=_out(root,str(args.get('filename') or 'music-vocal.mp3'))
        with _ur.urlopen(audio_url,timeout=60) as rr: out.write_bytes(rr.read())
        actual_duration=None
        try:
            probe=_run([_ffprobe(),'-v','error','-show_entries','format=duration','-of','default=noprint_wrappers=1:nokey=1',str(out)],root,30)
            actual_duration=round(float(probe.stdout.strip()),2)
        except Exception: pass
        art=W.create_artifact(order_number,out,'audio',out.name,'audio/mpeg')
        result={"ok":True,"audio_url":audio_url,"duration":actual_duration,"requested_duration":args.get('duration'),"model":"minimax","artifact":art}
    elif tool_id=="image.generate":
        prompt=str(args.get("prompt") or "").strip()
        if not prompt: raise ValueError("image.generate requires prompt")
        body={"model":"grok-imagine-image-2.0","prompt":prompt,"n":1}
        if args.get("aspect_ratio"): body["aspect_ratio"]=str(args.get("aspect_ratio"))
        rr=httpx.post('https://api.x.ai/v1/images/generations',headers=_xai_headers(),json=body,timeout=180); rr.raise_for_status()
        result=_download_image_result(root,order_number,rr.json(),str(args.get("filename") or "generated.jpg"))
    elif tool_id=="image.edit":
        src=_inside(root,str(args.get("input") or "")); prompt=str(args.get("prompt") or "").strip()
        if not src.is_file(): raise ValueError("image.edit requires existing input file")
        if not prompt: raise ValueError("image.edit requires prompt")
        mime=mimetypes.guess_type(src.name)[0] or 'image/jpeg'; data_uri='data:'+mime+';base64,'+base64.b64encode(src.read_bytes()).decode('ascii')
        body={"model":"grok-imagine-image-2.0","prompt":prompt,"image":{"url":data_uri,"type":"image_url"}}
        if args.get("aspect_ratio"): body["aspect_ratio"]=str(args.get("aspect_ratio"))
        rr=httpx.post('https://api.x.ai/v1/images/edits',headers=_xai_headers(),json=body,timeout=180); rr.raise_for_status()
        result=_download_image_result(root,order_number,rr.json(),str(args.get("filename") or "edited.jpg"))
    elif tool_id=="image.edit_batch":
        inputs=[str(x) for x in (args.get("inputs") or [])][:20]; prompt=str(args.get("prompt") or "").strip()
        if not inputs: raise ValueError("image.edit_batch requires inputs")
        if not prompt: raise ValueError("image.edit_batch requires prompt")
        prefix=re.sub(r'[^a-zA-Z0-9_-]+','-',str(args.get("filename_prefix") or "marketplace")).strip('-') or 'marketplace'
        items=[]; total_cost=0.0
        for index,rel in enumerate(inputs,1):
            src=_inside(root,rel)
            if not src.is_file(): continue
            mime=mimetypes.guess_type(src.name)[0] or 'image/jpeg'
            if not mime.startswith('image/'): continue
            data_uri='data:'+mime+';base64,'+base64.b64encode(src.read_bytes()).decode('ascii')
            body={"model":"grok-imagine-image-2.0","prompt":prompt,"image":{"url":data_uri,"type":"image_url"}}
            rr=httpx.post('https://api.x.ai/v1/images/edits',headers=_xai_headers(),json=body,timeout=180); rr.raise_for_status()
            item=_download_image_result(root,order_number,rr.json(),f"{prefix}-{index:02d}.jpg")
            items.append(item); total_cost+=float(item.get('provider_cost_usd') or 0)
        if not items: raise RuntimeError('batch produced no images')
        bundle=_out(root,str(args.get('zip_filename') or 'marketplace-results.zip'))
        with zipfile.ZipFile(bundle,'w',zipfile.ZIP_DEFLATED) as z:
            for item in items:
                p=_inside(root,item['path']); z.write(p,p.name)
        art=W.create_artifact(order_number,bundle,'archive',bundle.name,'application/zip')
        result={"ok":True,"count":len(items),"items":items,"path":_rel(root,bundle),"artifact":art,"provider_cost_usd":round(total_cost,6)}
    elif tool_id in ("web.extract_text","web.extract_links"):
        url=str(args.get("url") or "").strip()
        if not re.match(r'^https?://',url,re.I): raise ValueError("public http(s) URL required")
        rr=httpx.get(url,headers={'User-Agent':'JobLock/1.0'},follow_redirects=True,timeout=30); rr.raise_for_status()
        parser=_PageParser(str(rr.url)); parser.feed(rr.text[:5_000_000])
        if tool_id=="web.extract_text":
            text='\n'.join(parser.text); out=_out(root,str(args.get("filename") or "page.txt")); out.write_text(text[:1_000_000],encoding='utf-8')
            art=W.create_artifact(order_number,out,'text',out.name,'text/plain'); result={"ok":True,"path":_rel(root,out),"chars":len(text),"artifact":art}
        else:
            out=_out(root,str(args.get("filename") or "links.csv"))
            with out.open('w',newline='',encoding='utf-8-sig') as fh:
                w=csv.writer(fh); w.writerow(['url','text']);
                for href,label in parser.links[:10000]: w.writerow([href,label])
            art=W.create_artifact(order_number,out,'table',out.name,'text/csv'); result={"ok":True,"path":_rel(root,out),"links":len(parser.links),"artifact":art}
    elif tool_id in ("site.write_html","site.write_file"):
        rel=str(args.get("path") or ('index.html' if tool_id=='site.write_html' else 'generated.txt'))
        content=str(args.get("content") or '')
        if not content: raise ValueError(tool_id+" requires content")
        p=_inside(root,'repo/'+rel.lstrip('/')); p.parent.mkdir(parents=True,exist_ok=True); p.write_text(content,encoding='utf-8')
        mime=mimetypes.guess_type(p.name)[0] or 'text/plain'; art=W.create_artifact(order_number,p,'code',p.name,mime)
        result={"ok":True,"path":_rel(root,p),"artifact":art}
    elif tool_id=="site.bundle_zip":
        repo=root/'repo'; repo.mkdir(parents=True,exist_ok=True); out=_out(root,str(args.get("filename") or 'site.zip'))
        with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as z:
            for f in repo.rglob('*'):
                if f.is_file(): z.write(f,f.relative_to(repo))
        art=W.create_artifact(order_number,out,'archive',out.name,'application/zip'); result={"ok":True,"path":_rel(root,out),"artifact":art}
    elif tool_id=="media.probe":
        p=_inside(root,str(args.get("path") or "")); cp=_run([_ffprobe(),"-v","quiet","-print_format","json","-show_format","-show_streams",str(p)],root,30)
        result={"ok":True,"probe":json.loads(cp.stdout or "{}")}
    elif tool_id=="video.trim":
        src=_inside(root,str(args.get("input") or "")); out=_out(root,str(args.get("output") or "trim.mp4")); start=str(args.get("start") or 0); duration=str(args.get("duration") or 10)
        _run([_ffmpeg(),"-y","-ss",start,"-i",str(src),"-t",duration,"-c:v","libx264","-c:a","aac","-movflags","+faststart",str(out)],root)
        result={"ok":True,"path":_rel(root,out)}
    elif tool_id=="video.resize":
        src=_inside(root,str(args.get("input") or "")); out=_out(root,str(args.get("output") or "resize.mp4")); w=int(args.get("width") or 1080); h=int(args.get("height") or 1920)
        vf=f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
        _run([_ffmpeg(),"-y","-i",str(src),"-vf",vf,"-c:v","libx264","-c:a","aac","-movflags","+faststart",str(out)],root)
        result={"ok":True,"path":_rel(root,out)}
    elif tool_id=="video.concat":
        inputs=[_inside(root,str(x)) for x in (args.get("inputs") or [])]
        if len(inputs)<2: raise ValueError("video.concat requires at least 2 inputs")
        lst=_out(root,"concat-list.txt"); lst.write_text("\n".join("file '"+str(p).replace("'","'\\''")+"'" for p in inputs),encoding="utf-8")
        out=_out(root,str(args.get("output") or "joined.mp4"))
        _run([_ffmpeg(),"-y","-f","concat","-safe","0","-i",str(lst),"-c:v","libx264","-c:a","aac","-movflags","+faststart",str(out)],root)
        result={"ok":True,"path":_rel(root,out)}
    elif tool_id=="video.overlay_text":
        src=_inside(root,str(args.get("input") or "")); out=_out(root,str(args.get("output") or "text.mp4")); text=str(args.get("text") or "").replace("'","\\'").replace(":","\\:")[:400]
        size=int(args.get("font_size") or 52); y=str(args.get("y") or "h*0.78")
        vf=f"drawtext=text='{text}':fontcolor=white:fontsize={size}:box=1:boxcolor=black@0.50:boxborderw=18:x=(w-text_w)/2:y={y}"
        _run([_ffmpeg(),"-y","-i",str(src),"-vf",vf,"-c:v","libx264","-c:a","copy","-movflags","+faststart",str(out)],root)
        result={"ok":True,"path":_rel(root,out)}
    elif tool_id=="video.add_audio":
        src=_inside(root,str(args.get("input") or "")); audio=_inside(root,str(args.get("audio") or "")); out=_out(root,str(args.get("output") or "audio.mp4"))
        _run([_ffmpeg(),"-y","-i",str(src),"-i",str(audio),"-map","0:v:0","-map","1:a:0","-c:v","copy","-c:a","aac","-shortest","-movflags","+faststart",str(out)],root)
        result={"ok":True,"path":_rel(root,out)}
    elif tool_id=="video.image_to_clip":
        src=_inside(root,str(args.get("input") or "")); out=_out(root,str(args.get("output") or "scene.mp4")); duration=float(args.get("duration") or 3); w=int(args.get("width") or 1080); h=int(args.get("height") or 1920)
        vf=f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
        _run([_ffmpeg(),"-y","-loop","1","-i",str(src),"-t",str(duration),"-vf",vf,"-r","30","-c:v","libx264","-pix_fmt","yuv420p","-movflags","+faststart",str(out)],root)
        result={"ok":True,"path":_rel(root,out)}
    elif tool_id=="video.export":
        src=_inside(root,str(args.get("input") or "")); filename=str(args.get("filename") or "result.mp4"); out=_out(root,filename)
        if src.resolve()!=out.resolve(): shutil.copy2(src,out)
        art=W.create_artifact(order_number,out,"video",filename,"video/mp4")
        result={"ok":True,"path":_rel(root,out),"artifact":art}
    else:
        raise NotImplementedError(tool_id)
    W.emit(order_number,"tool.completed",f"{tool_id} завершён",{"tool":tool_id,"ok":bool(result.get("ok")),"result":{k:v for k,v in result.items() if k not in ('probe',)}})
    return result
