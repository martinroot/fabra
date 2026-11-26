"""Small, verifiable task contracts derived from marketplace wording.

These checks deliberately cover narrow cases. Other orders still need human QA.
"""
from __future__ import annotations
import re
import zipfile
from pathlib import Path


def required_question(project:dict,materials:list[dict],slug:str='')->str:
    raw_text=' '.join(str(project.get(k) or '') for k in ('title','description','scope'))
    text=raw_text.lower()
    kinds=[str(x.get('kind') or '').lower() for x in materials]
    if ('pdf' in text or 'пдф' in text) and any(x in text for x in ('страниц','вырезать','разделить','заменить текст')):
        if not any(x=='application/pdf' for x in kinds):return 'Пришлите исходный PDF. Без него нельзя проверить страницы и подготовить результат.'
    if slug in ('neuro-photo','photo-restore','prompt-photo-edit') and not any(x.startswith('image/') for x in kinds):
        return 'Пришлите исходное фото. Без него нельзя сохранить внешность или выполнить обработку.'
    if slug=='logo-creator':
        title_norm=' '.join(re.findall(r'[a-zа-яё0-9]+',str(project.get('title') or '').lower()))
        description_norm=' '.join(re.findall(r'[a-zа-яё0-9]+',str(project.get('description') or '').lower()))
        generic_titles={'logo','logos','logo creator','logo design','create logo','new logo','логотип','логотипа','логотип creator',
            'создать логотип','создание логотипа','новый логотип','дизайн логотипа','company logo','business logo','бренд','brand'}
        has_named_logo=bool(re.search(r'(?:логотип|logo)\s+(?:для\s+)?[A-ZА-ЯЁ][A-Za-zА-ЯЁа-яё0-9&.-]+(?:\s+[A-ZА-ЯЁ][A-Za-zА-ЯЁа-яё0-9&.-]+){1,3}',raw_text))
        generic_prefixes=('нужно создать логотип','создать логотип','нужен логотип','create a logo','create logo','logo design')
        has_title_name=bool(title_norm and title_norm not in generic_titles and not title_norm.startswith(generic_prefixes) and title_norm in description_norm)
        has_name=bool(re.search(r'(?:название(?: бренда)?|бренд|компан(?:ия|ии)|name)\s*[:—-]\s*[\wа-яё]|\bбренд(?:а)?\s+называется\s+[\wа-яё]',text)) or has_title_name or has_named_logo
        has_domain=bool(re.search(r'(?:сфера|ниша|деятельность)\s*[:—-]\s*[\wа-яё]|занимается\s+(?:автоматизацией|разработкой|продажей|оказанием|созданием|обработкой|обучением|консалтингом)\b|\b(?:b2b|b2c)[-‐‑–— ]?(?:сервис|платформ|компан)[a-zа-яё]*\b|\b(?:сервис|платформ|компан|агентств|приложен|сайт)[a-zа-яё]*\b.{0,90}\bдля\b',text))
        if not (has_name and has_domain):return 'Как называется бренд и чем он занимается?'
    if 'титульник' in text and not re.search(r'(?:тема|название работы)\s*[:—-]\s*[\wа-яё]',text,re.I):
        return 'Пришлите тему работы и данные для титульного листа: автор, организация и требования к оформлению.'
    if ('кп' in text or 'коммерческ' in text) and any(x in text for x in ('заменить','правк')):
        if not any(x in kinds for x in ('application/pdf','application/vnd.openxmlformats-officedocument.wordprocessingml.document')):
            return 'Пришлите исходные файлы КП; нужно проверить формат и возможность сохранить вёрстку.'
    return ''


def _pdf_ranges(text:str):
    return [(int(a),int(b)) for a,b in re.findall(r'(?:страниц[ыа]?\s*)?(\d{1,3})\s*[-–—]\s*(\d{1,3})',text.lower()) if int(a)>0 and int(a)<=int(b)][:5]


def capability_gap(project:dict,allowed:set[str])->str:
    text=' '.join(str(project.get(k) or '') for k in ('title','description','scope')).lower()
    if re.search(r'векторн(?:ом|ый|ые|ых)|\bsvg\b|\beps\b',text) and not ({'site.write_file','vector.create','logo.svg.generate'} & allowed):
        return 'Нужен редактируемый вектор. Этот агент умеет лишь растровую генерацию; инструмент SVG не подключён.'
    if re.search(r'\bpng\b|превью|предпросмотр|preview',text) and not ({'logo.png.render','image.generate'} & allowed):
        return 'Нужен PNG-preview. В пакете нет безопасного инструмента растрового предпросмотра.'
    if re.search(r'логотип|\blogo\b',text) and re.search(r'\bsvg\b|\bpng\b|превью|preview',text) and 'artifact.publish' not in allowed:
        return 'Нужен зарегистрированный sandbox artifact.publish для выдачи проверенных logo-файлов.'
    if len(_pdf_ranges(text))>=2 and ('вырезать' in text or 'разделить' in text) and 'pdf.split' not in allowed:
        return 'В пакете нет pdf.split для извлечения страниц.'
    return ''


def verify(project:dict,root:Path,artifact:str,observations:list[dict])->list[dict]:
    text=' '.join(str(project.get(k) or '') for k in ('title','description','scope')).lower()
    checks=[];ranges=_pdf_ranges(text)
    if ('pdf' in text or 'пдф' in text) and len(ranges)>=2 and ('вырезать' in text or 'разделить' in text):
        call=next((x for x in reversed(observations) if x.get('tool')=='pdf.split' and (x.get('result') or {}).get('ok')),None)
        outputs=(call or {}).get('result',{}).get('files') or []
        matches=all(any(int(o.get('start') or 0)==a and int(o.get('end') or 0)==b and
                int(o.get('pages') or 0)==b-a+1 for o in outputs) for a,b in ranges)
        checks.append({'name':'all requested PDF ranges produced','passed':matches,'detail':str(ranges)})
        quoted=re.findall(r'[«"]([^»"]{3,80})[»"]',text)
        for label in quoted[:len(ranges)]:
            checks.append({'name':'requested PDF name '+label,'passed':any(Path(str(o.get('path') or '')).stem.lower()==label.strip().lower() for o in outputs)})
    if re.search(r'векторн(?:ом|ый|ые|ых)|\bsvg\b|\beps\b',text):
        vector=bool(artifact and Path(str(artifact)).suffix.lower() in ('.svg','.eps','.ai') and
                    (root/artifact).is_file())
        if artifact and str(artifact).lower().endswith('.zip'):
            try:
                with zipfile.ZipFile(root/artifact) as z:
                    vector=vector or any(Path(n).suffix.lower() in ('.svg','.eps','.ai') for n in z.namelist())
            except Exception:pass
        checks.append({'name':'requested editable vector delivered','passed':vector})
    if 'логотип' in text and (re.search(r'\bsvg\b',text) or re.search(r'\bpng\b',text)):
        validated=next((o.get('result') or {} for o in reversed(observations)
                        if o.get('tool')=='logo.bundle.validate'),{})
        valid_bundle=bool(validated.get('ok') and int(validated.get('variant_count') or 0)>=3 and
                          int(validated.get('layout_count') or 0)>=3 and int(validated.get('svg_count') or 0)>=9 and
                          int(validated.get('png_count') or 0)>=9)
        published=[]
        for obs in observations:
            result=obs.get('result') or {}
            if obs.get('tool')=='artifact.publish' and result.get('ok'):
                published.extend(x for x in (result.get('artifacts') or []) if isinstance(x,dict) and x.get('path'))
        svg_lockups={str(x.get('path')) for x in published if str(x.get('path') or '').lower().endswith('.svg') and 'lockup' in Path(str(x.get('path'))).stem.lower()}
        png_lockups={str(x.get('path')) for x in published if str(x.get('path') or '').lower().endswith('.png') and 'lockup' in Path(str(x.get('path'))).stem.lower()}
        zip_paths=[str(x.get('path')) for x in published if str(x.get('path') or '').lower().endswith('.zip')]
        zip_svg=zip_png=0
        for rel in zip_paths:
            try:
                with zipfile.ZipFile(root/rel) as z:
                    names=[Path(n).name.lower() for n in z.namelist()]
                zip_svg=max(zip_svg,sum(n.endswith('.svg') for n in names))
                zip_png=max(zip_png,sum(n.endswith('.png') for n in names))
            except Exception:
                pass
        svg_delivered=len(svg_lockups)>=3 or zip_svg>=9
        png_delivered=len(png_lockups)>=3 or zip_png>=9
        checks.append({'name':'validated logo bundle with no forbidden content',
                       'passed':valid_bundle and bool(validated.get('forbidden_content_passed'))})
        checks.append({'name':'three editable SVG lockups published','passed':svg_delivered})
        checks.append({'name':'three PNG preview variants published','passed':png_delivered})
        checks.append({'name':'three concepts with symbol, wordmark and lockup layouts',
                       'passed':valid_bundle})
    if '3 варианта' in text and 'визитк' in text and 'брошюр' in text:
        outputs={str(f.get('path') or '') for o in observations for f in ((o.get('result') or {}).get('files') or [])
                 if isinstance(f,dict) and f.get('path') and (root/str(f['path'])).is_file()}
        checks.append({'name':'six distinct design deliverables','passed':len(outputs)>=6,'detail':str(len(outputs))})
        verified=any((o.get('result') or {}).get('print_ready_verified') and
                     (o.get('result') or {}).get('qr_verified') for o in observations)
        checks.append({'name':'print and QR verification','passed':bool(verified)})
    return checks
