"""Stateful presentation workflow and native PPTX export for presentation-maker."""
from __future__ import annotations
import json, re
from pathlib import Path
import config as C
import engine as E
import workspace_core as W

THEMES = {
    "minimal": {"name":"Чистый минимализм","bg":"F7F6F2","text":"18202B","accent":"2D6CDF"},
    "dark": {"name":"Dark premium","bg":"0B0E11","text":"F6F7F9","accent":"31D09B"},
    "corporate": {"name":"Корпоративный","bg":"071E4A","text":"FFFFFF","accent":"28B7FF"},
    "editorial": {"name":"Редакционный","bg":"F4EFE6","text":"171411","accent":"B96545"},
    "gradient": {"name":"Startup gradient","bg":"2B145F","text":"FFFFFF","accent":"FF7A59"},
    "data": {"name":"Data driven","bg":"F5F7FA","text":"142033","accent":"1769FF"},
    "warm": {"name":"Тёплый креатив","bg":"FCE9D8","text":"38221B","accent":"F28D52"},
    "bold": {"name":"Сильный контраст","bg":"0D0D0E","text":"FFFFFF","accent":"FF2B2B"},
}
LAYOUTS = {"title", "content", "split", "quote", "data", "final"}

def _text(v, n): return str(v or "").strip()[:n]
def _count(v):
    try: return max(3, min(20, int(v)))
    except Exception: return 8

def default_state():
    return {"version":2,"step":"style","theme":"minimal","brief":{"topic":"","purpose":"Продать идею","audience":"","slide_count":8,"key_points":"","source_text":""},"materials":[],"outline":[],"slides":[],"chat":[],"active_slide":0,"ready":False}

def normalize(data):
    data = data if isinstance(data, dict) else {}
    out = default_state(); out["materials"] = [m for m in (data.get("materials") or [])[:40] if isinstance(m, dict)]; out["theme"] = data.get("theme") if data.get("theme") in THEMES else "minimal"
    b = data.get("brief") if isinstance(data.get("brief"), dict) else {}
    out["brief"] = {"topic":_text(b.get("topic"),4000),"purpose":_text(b.get("purpose"),200),"audience":_text(b.get("audience"),500),"slide_count":_count(b.get("slide_count",8)),"key_points":_text(b.get("key_points"),4000),"source_text":_text(b.get("source_text"),24000)}
    outline=[]
    for row in (data.get("outline") or [])[:20]:
        if isinstance(row, dict): outline.append({"title":_text(row.get("title"),180),"goal":_text(row.get("goal"),500),"layout":row.get("layout") if row.get("layout") in LAYOUTS else "content"})
    slides=[]
    for row in (data.get("slides") or [])[:20]:
        if not isinstance(row, dict): continue
        bullets=row.get("bullets") if isinstance(row.get("bullets"),list) else str(row.get("bullets") or "").splitlines()
        ch=row.get("chart") if isinstance(row.get("chart"),dict) else {}
        labels=[_text(x,80) for x in (ch.get("labels") or [])[:8] if _text(x,80)]
        vals=[]
        for x in (ch.get("values") or [])[:8]:
            try: vals.append(float(x))
            except Exception: vals.append(0.0)
        chart={"type":ch.get("type") if ch.get("type") in {"bar","column","line"} else "bar","title":_text(ch.get("title"),180),"labels":labels,"values":vals} if labels and vals else None
        slides.append({"title":_text(row.get("title"),180),"subtitle":_text(row.get("subtitle"),350),"bullets":[_text(x,350) for x in bullets[:6] if _text(x,350)],"notes":_text(row.get("notes"),2000),"table":({"title":_text((row.get("table") or {}).get("title"),180),"rows":[[_text(c,180) for c in r[:6]] for r in ((row.get("table") or {}).get("rows") or [])[:8] if isinstance(r,list) and r]} if isinstance(row.get("table"),dict) and (row.get("table") or {}).get("rows") else None),"layout":row.get("layout") if row.get("layout") in LAYOUTS else "content","chart":chart,"image":_text(row.get("image"),300)})
    out["chat"]=[m for m in (data.get("chat") or [])[-80:] if isinstance(m,dict) and m.get("role") in {"user","assistant"}]
    out.update({"outline":outline,"slides":slides,"step":data.get("step") if data.get("step") in {"style","brief","outline","slides"} else "style","active_slide":max(0,min(len(slides)-1,int(data.get("active_slide") or 0))) if slides else 0,"ready":bool(data.get("ready"))})
    return out

def _paths(number):
    ws = W.get_workspace(number) or W.ensure_workspace(number,"presentation-maker","presentation",True)
    root = W.workspace_dir(ws["workspace_id"]); return root, root / "state" / "presentation.json"

def get_state(number):
    _, p = _paths(number)
    try: return normalize(json.loads(p.read_text(encoding="utf-8")))
    except Exception: return default_state()

def save_state(number, data):
    state=normalize(data); _,p=_paths(number); tmp=p.with_suffix(".tmp"); tmp.write_text(json.dumps(state,ensure_ascii=False,indent=2),encoding="utf-8"); tmp.replace(p); return state

def _json(raw):
    txt=re.sub(r"^```(?:json)?\s*|\s*```$","",str(raw).strip(),flags=re.S)
    try:return json.loads(txt)
    except Exception:
        a=txt.find("{"); b=txt.rfind("}")
        if a>=0 and b>a:return json.loads(txt[a:b+1])
        raise

def _llm(number, system, prompt, max_tokens=3000):
    agent=E.find_agent("presentation-maker") or {}; pkg=agent.get("package") or {}
    try:
        import agent_factory as AF
        model=AF.choose_model(pkg,"standard")
    except Exception: model=C.DEFAULT_MODEL
    provider,real,_=E.route_model(model)
    raw=E.complete(provider,real,[{"role":"system","content":system},{"role":"user","content":prompt}],max_tokens=max_tokens)
    u=dict(E.LAST_USAGE); E.log_line(E.order_dir(number),type="presentation.llm",model=real,tok_in=int(u.get("tok_in") or 0),tok_out=int(u.get("tok_out") or 0),cost_usd=float(u.get("cost_usd") or 0))
    return raw

def _material_context(number, state):
    """Read only user-attached text sources; images remain referenced by filename."""
    root,_ = _paths(number); chunks=[]
    for item in state.get("materials",[])[:20]:
        rel=_text(item.get("path"),300); name=_text(item.get("name"),180)
        path=(root/rel).resolve()
        try:
            path.relative_to(root.resolve())
        except Exception:
            continue
        if path.is_file() and path.suffix.lower() in {".txt",".md",".csv"}:
            chunks.append(f"--- {name or path.name} ---\n"+path.read_text(encoding="utf-8",errors="replace")[:12000])
        elif name:
            chunks.append(f"[визуальный материал: {name}]")
    return "\n".join(chunks)[:30000]

def generate_outline(number, data):
    state=normalize(data); b=state["brief"]; n=b["slide_count"]
    system="Ты редактор деловых презентаций. Верни только JSON без markdown. Структура: {\"outline\":[{\"title\":\"\",\"goal\":\"\",\"layout\":\"title|content|split|quote|data|final\"}]}. Русский язык, конкретика, логичная драматургия, без выдуманных фактов."
    prompt=f"Тема: {b['topic']}\nЦель: {b['purpose']}\nАудитория: {b['audience']}\nКлючевые мысли: {b['key_points']}\nИсходный текст: {b['source_text']}\nМатериалы:\n{_material_context(number,state)}\nНужно ровно {n} слайдов. Первый — сильный титульный, последний — вывод/действие."
    try: rows=_json(_llm(number,system,prompt,3200)).get("outline") or []
    except Exception: rows=[]
    if not rows:
        names=["Главная идея","Контекст и задача","Почему сейчас","Ключевой инсайт","Предлагаемое решение","Как это работает","Эффект и метрики","Следующий шаг"]
        rows=[{"title":names[i] if i<len(names) else f"Раздел {i+1}","goal":"Раскрыть тему последовательно и убедительно","layout":"title" if i==0 else ("final" if i==n-1 else "content")} for i in range(n)]
    state["outline"]=normalize({"outline":rows})["outline"][:n]; state["step"]="outline"; state["slides"]=[]; state["ready"]=False
    W.emit(number,"presentation.outline","Структура презентации готова",{"slides":len(state["outline"])})
    return save_state(number,state)

def generate_slides(number, data):
    state=normalize(data); outline=state["outline"]
    if not outline: raise ValueError("Сначала создайте структуру")
    system="Ты создаёшь готовый текст бизнес-презентации. Верни только JSON: {\"slides\":[{\"title\":\"\",\"subtitle\":\"\",\"bullets\":[\"\"],\"notes\":\"\",\"layout\":\"title|content|split|quote|data|final\"}]}. На слайде максимум 5 коротких тезисов, никаких выдуманных чисел, заметки помогают выступающему."
    prompt="Бриф: "+json.dumps(state["brief"],ensure_ascii=False)+"\nМатериалы:\n"+_material_context(number,state)+"\nСтруктура (сохрани число и порядок): "+json.dumps(outline,ensure_ascii=False)
    try: rows=_json(_llm(number,system,prompt,6000)).get("slides") or []
    except Exception: rows=[]
    if len(rows)!=len(outline): rows=[{"title":x["title"],"subtitle":x["goal"],"bullets":[x["goal"]],"notes":"Раскройте тезис своими примерами.","layout":x["layout"],"table":None} for x in outline]
    state["slides"]=normalize({"slides":rows})["slides"][:len(outline)]; state["step"]="slides"; state["active_slide"]=0; state["ready"]=False
    W.emit(number,"presentation.slides","Слайды сгенерированы",{"slides":len(state["slides"])})
    return save_state(number,state)

def refine_slide(number, index, instruction):
    state=get_state(number); index=int(index)
    if index<0 or index>=len(state["slides"]): raise ValueError("Слайд не найден")
    system="Ты точечно редактируешь один слайд. Верни только JSON-объект с полями title, subtitle, bullets, notes, layout и, если нужно, table или chart. Не меняй тему презентации и не выдумывай факты."
    prompt="Бриф: "+json.dumps(state["brief"],ensure_ascii=False)+"\nСлайд: "+json.dumps(state["slides"][index],ensure_ascii=False)+"\nПравка: "+_text(instruction,2000)
    row=_json(_llm(number,system,prompt,2200)); merged={**state["slides"][index],**row}; cleaned=normalize({"slides":[merged]})["slides"]
    if not cleaned: raise ValueError("Не удалось разобрать результат")
    state["slides"][index]=cleaned[0]; state["active_slide"]=index; state["ready"]=False
    W.emit(number,"presentation.slide.updated",f"Обновлён слайд {index+1}",{"index":index})
    return save_state(number,state)

def chat(number, instruction, active_slide=0):
    """Natural-language editor used by the presentation master's chat panel."""
    state=get_state(number); instruction=_text(instruction,2400)
    if not instruction: raise ValueError("Опишите правку")
    if not state["slides"]: raise ValueError("Сначала создайте слайды")
    index=max(0,min(len(state["slides"])-1,int(active_slide or 0)))
    state["chat"].append({"role":"user","text":instruction})
    lower=instruction.lower()
    if any(x in lower for x in ("добавь слайд","новый слайд","следующий слайд")) and len(state["slides"])<20:
        system="Создай один новый слайд к презентации. Верни только JSON с title, subtitle, bullets, notes, layout. Не выдумывай факты."
        prompt="Бриф: "+json.dumps(state["brief"],ensure_ascii=False)+"\nСоседний слайд: "+json.dumps(state["slides"][index],ensure_ascii=False)+"\nЗапрос: "+instruction
        row=_json(_llm(number,system,prompt,1800)); cleaned=normalize({"slides":[row]})["slides"]
        if not cleaned: raise ValueError("Не удалось создать слайд")
        state["slides"].insert(index+1,cleaned[0]); state["active_slide"]=index+1
        answer=f"Добавил слайд {index+2} и открыл его для редактирования."
    else:
        saved=save_state(number,state)
        state=refine_slide(number,index,instruction); state["chat"]=saved["chat"]
        answer=f"Применил правку к слайду {index+1}."
    state["chat"].append({"role":"assistant","text":answer}); state["ready"]=False
    W.emit(number,"presentation.chat",answer,{"index":state["active_slide"]})
    return save_state(number,state)

def _rgb(hexv):
    from pptx.dml.color import RGBColor
    return RGBColor.from_string(hexv)

def export_pptx(number, data):
    from pptx import Presentation
    from pptx.util import Inches, Pt
    from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
    from pptx.enum.shapes import MSO_SHAPE
    state=save_state(number,data); slides=state["slides"]
    if not slides: raise ValueError("Нет слайдов для экспорта")
    root,_=_paths(number)
    th=THEMES[state["theme"]]; prs=Presentation(); prs.slide_width=Inches(13.333); prs.slide_height=Inches(7.5)
    for i,row in enumerate(slides):
        slide=prs.slides.add_slide(prs.slide_layouts[6]); bg=slide.background.fill; bg.solid(); bg.fore_color.rgb=_rgb(th["bg"])
        bar=slide.shapes.add_shape(MSO_SHAPE.RECTANGLE,Inches(.55),Inches(.52),Inches(.12),Inches(1.05)); bar.fill.solid(); bar.fill.fore_color.rgb=_rgb(th["accent"]); bar.line.fill.background()
        tb=slide.shapes.add_textbox(Inches(.9),Inches(.55),Inches(11.5),Inches(1.35)); tf=tb.text_frame; tf.clear(); tf.word_wrap=True; p=tf.paragraphs[0]; p.text=row["title"] or f"Слайд {i+1}"; p.font.name="Arial"; p.font.size=Pt(30 if row["layout"]!="title" else 38); p.font.bold=True; p.font.color.rgb=_rgb(th["text"])
        if row["subtitle"]:
            sb=slide.shapes.add_textbox(Inches(.92),Inches(1.75),Inches(11.2),Inches(.62)); sp=sb.text_frame.paragraphs[0]; sp.text=row["subtitle"]; sp.font.name="Arial"; sp.font.size=Pt(16); sp.font.color.rgb=_rgb(th["accent"])
        # Optional user image, stored inside the order workspace.
        image_rel=row.get("image") or ""
        if image_rel:
            image_path=root/image_rel
            if image_path.is_file() and image_path.suffix.lower() in {".png",".jpg",".jpeg",".webp"}:
                try: slide.shapes.add_picture(str(image_path), Inches(8.55), Inches(2.25), width=Inches(4.1), height=Inches(3.75))
                except Exception: pass
        table=row.get("table") or {}
        if table.get("rows"):
            rows=table.get("rows",[])[:8]
            left, top, width, height = Inches(7.0), Inches(2.25), Inches(5.5), Inches(3.55)
            shape=slide.shapes.add_table(len(rows), max(len(r) for r in rows), left, top, width, height)
            for ri,r in enumerate(rows):
                for ci,val in enumerate(r):
                    cell=shape.table.cell(ri,ci); cell.text=str(val)[:180]
                    for para in cell.text_frame.paragraphs:
                        para.font.size=Pt(10); para.font.color.rgb=_rgb(th["text"])
            if table.get("title"):
                ct=slide.shapes.add_textbox(left,Inches(2.0),width,Inches(.3)); ct.text_frame.paragraphs[0].text=table["title"]; ct.text_frame.paragraphs[0].font.size=Pt(12); ct.text_frame.paragraphs[0].font.bold=True; ct.text_frame.paragraphs[0].font.color.rgb=_rgb(th["text"])
        chart=row.get("chart") or {}
        if chart.get("labels") and chart.get("values"):
            vals=[float(v or 0) for v in chart["values"][:8]]; labels=chart["labels"][:len(vals)]; vmax=max(abs(v) for v in vals) or 1
            left, top, width, height = Inches(7.0), Inches(2.35), Inches(5.5), Inches(3.35)
            for k,(lab,val) in enumerate(zip(labels,vals)):
                bh=Inches(max(.08, min(2.65, abs(val)/vmax*2.65))); x=left+Inches(k*min(.65,5.0/max(1,len(labels))))
                sh=slide.shapes.add_shape(MSO_SHAPE.RECTANGLE,x,top+Inches(2.65)-bh,Inches(.42),bh); sh.fill.solid(); sh.fill.fore_color.rgb=_rgb(th["accent"]); sh.line.fill.background()
                lt=slide.shapes.add_textbox(x,top+Inches(2.72),Inches(.55),Inches(.35)); lt.text_frame.paragraphs[0].text=str(lab)[:10]; lt.text_frame.paragraphs[0].font.size=Pt(8); lt.text_frame.paragraphs[0].font.color.rgb=_rgb(th["text"])
            if chart.get("title"):
                ct=slide.shapes.add_textbox(left,Inches(2.05),width,Inches(.3)); ct.text_frame.paragraphs[0].text=chart["title"]; ct.text_frame.paragraphs[0].font.size=Pt(12); ct.text_frame.paragraphs[0].font.bold=True; ct.text_frame.paragraphs[0].font.color.rgb=_rgb(th["text"])
        box=slide.shapes.add_textbox(Inches(.92),Inches(2.48),Inches(5.7 if (chart.get("labels") or image_rel) else 10.9),Inches(3.8)); frame=box.text_frame; frame.clear(); frame.word_wrap=True; frame.vertical_anchor=MSO_ANCHOR.TOP
        bullets=row["bullets"] or ([row["subtitle"]] if row["subtitle"] else [])
        for j,item in enumerate(bullets):
            p=frame.paragraphs[0] if j==0 else frame.add_paragraph(); p.text=item; p.font.name="Arial"; p.font.size=Pt(23 if row["layout"] in {"quote","title"} else 19); p.font.color.rgb=_rgb(th["text"]); p.space_after=Pt(13); p.level=0
        num=slide.shapes.add_textbox(Inches(11.95),Inches(6.85),Inches(.65),Inches(.3)); np=num.text_frame.paragraphs[0]; np.text=f"{i+1:02d}"; np.alignment=PP_ALIGN.RIGHT; np.font.name="Arial"; np.font.size=Pt(10); np.font.bold=True; np.font.color.rgb=_rgb(th["accent"])
        if row.get("notes"):
            try: slide.notes_slide.notes_text_frame.text=row["notes"]
            except Exception: pass
    safe=re.sub(r"[^0-9A-Za-zА-Яа-яЁё_-]+","-",state["brief"]["topic"]).strip("-")[:50] or "presentation"
    (root/"downloads").mkdir(parents=True,exist_ok=True); out=root/"downloads"/(safe+".pptx"); prs.save(str(out))
    art=W.create_artifact(number,out,"presentation",out.name,"application/vnd.openxmlformats-officedocument.presentationml.presentation",{"theme":state["theme"],"slides":len(slides)})
    state["ready"]=True; save_state(number,state); return art
