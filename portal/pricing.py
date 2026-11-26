"""Retail pricing on top of provider COGS.
Model markup is centrally managed; agent markup/min/max is a second layer.
"""
from __future__ import annotations
import pymysql
import config as C
import engine as E

DB = dict(C.DB, cursorclass=pymysql.cursors.DictCursor, autocommit=True)
DEFAULT_MARKUP = float(__import__('os').getenv('JOBLOCK_DEFAULT_MODEL_MARKUP','3.0'))
DEFAULT_TOOL_MARKUP = float(__import__('os').getenv('JOBLOCK_DEFAULT_TOOL_MARKUP','3.0'))

def db(): return pymysql.connect(**DB)

def normalize_model(model: str) -> str:
    m=(model or '').strip()
    if m.startswith('openrouter/'): m=m[len('openrouter/'):]
    return m

def model_rule(model: str) -> dict:
    m=normalize_model(model)
    try:
        c=db()
        with c.cursor() as cur:
            cur.execute('SELECT * FROM model_pricing WHERE model_slug=%s',(m,)); r=cur.fetchone()
        c.close()
        if r: return dict(r)
    except Exception: pass
    return {'model_slug':m,'input_markup':DEFAULT_MARKUP,'output_markup':DEFAULT_MARKUP,'fixed_markup_rub':0.0,'min_charge_rub':0.0,'enabled':1}

def agent_rule(slug: str) -> dict:
    try:
        c=db()
        with c.cursor() as cur:
            cur.execute('SELECT * FROM agent_pricing WHERE agent_slug=%s',(slug,)); r=cur.fetchone()
        c.close()
        if r: return dict(r)
    except Exception: pass
    return {'agent_slug':slug,'pricing_mode':'metered','agent_markup':1.0,'min_charge_rub':0.0,'max_charge_rub':0.0}

def usage_retail_rub(model: str, tok_in: int, tok_out: int) -> dict:
    m=normalize_model(model)
    prompt_m, completion_m = E.cached_rates(m)
    mr=model_rule(m)
    provider_usd=(max(0,int(tok_in))*prompt_m + max(0,int(tok_out))*completion_m)/1_000_000
    retail_usd=(max(0,int(tok_in))*prompt_m*float(mr['input_markup']) + max(0,int(tok_out))*completion_m*float(mr['output_markup']))/1_000_000
    provider_rub=provider_usd*C.RUB_PER_USD
    retail_rub=retail_usd*C.RUB_PER_USD + float(mr.get('fixed_markup_rub') or 0)
    retail_rub=max(retail_rub,float(mr.get('min_charge_rub') or 0))
    return {'model':m,'provider_rub':provider_rub,'retail_rub':retail_rub,'provider_usd':provider_usd}

def order_totals(slug: str, usage_rows: list[dict], live: dict|None=None, tool_provider_usd: float=0.0) -> dict:
    provider=retail=0.0
    for e in usage_rows:
        ti=int(e.get('tok_in') or 0); to=int(e.get('tok_out') or 0)
        if not (ti or to): continue
        x=usage_retail_rub(e.get('model') or '',ti,to); provider+=x['provider_rub']; retail+=x['retail_rub']
    if live and (live.get('tok_in') or live.get('tok_out')):
        x=usage_retail_rub(live.get('model') or '',int(live.get('tok_in') or 0),int(live.get('tok_out') or 0)); provider+=x['provider_rub']; retail+=x['retail_rub']
    tool_provider_rub=max(0.0,float(tool_provider_usd or 0))*C.RUB_PER_USD
    provider+=tool_provider_rub
    retail+=tool_provider_rub*DEFAULT_TOOL_MARKUP
    ar=agent_rule(slug)
    retail*=float(ar.get('agent_markup') or 1)
    if provider > 0 or retail > 0:
        retail=max(retail,float(ar.get('min_charge_rub') or 0))
    mx=float(ar.get('max_charge_rub') or 0)
    if mx>0: retail=min(retail,mx)
    return {'provider_rub':round(provider,4),'retail_rub':round(retail,2),'margin_rub':round(retail-provider,2),'tool_provider_usd':round(float(tool_provider_usd or 0),6),'pricing_mode':ar.get('pricing_mode','metered')}
