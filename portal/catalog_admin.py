from __future__ import annotations
from decimal import Decimal
import pymysql
import config as C
DB=dict(C.DB,cursorclass=pymysql.cursors.DictCursor)
def db():
    c=pymysql.connect(**DB); c.autocommit(True); return c

def ensure_flow_column(c):
    with c.cursor() as cur:
        cur.execute("SELECT COUNT(*) n FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='agent_catalog_settings' AND column_name='flow_key'")
        if not int((cur.fetchone() or {}).get('n') or 0):
            cur.execute("ALTER TABLE agent_catalog_settings ADD COLUMN flow_key VARCHAR(64) NOT NULL DEFAULT 'native' AFTER card_size")

def all_settings():
    c=db()
    try:
        ensure_flow_column(c)
        with c.cursor() as cur:
            cur.execute('SELECT * FROM agent_catalog_settings ORDER BY sort_order,agent_slug'); rows=cur.fetchall()
    finally:c.close()
    for r in rows:
        if isinstance(r.get('price_rub'),Decimal): r['price_rub']=float(r['price_rub'])
    return rows
def get(slug):
    c=db()
    try:
        ensure_flow_column(c)
        with c.cursor() as cur:
            cur.execute('SELECT * FROM agent_catalog_settings WHERE agent_slug=%s',(slug,)); r=cur.fetchone()
    finally:c.close()
    if not r:return {'agent_slug':slug,'visible':1,'deleted':0,'sort_order':100,'card_title':'','card_subtitle':'','price_rub':0,'price_prefix':'от','badge':'','cover_fit':'cover','card_size':'normal','flow_key':'native'}
    if isinstance(r.get('price_rub'),Decimal):r['price_rub']=float(r['price_rub'])
    return r
def save(slug,b):
    old=get(slug); v={**old,**{k:b[k] for k in b if k in old}}
    c=db()
    try:
        ensure_flow_column(c)
        with c.cursor() as cur:
            cur.execute("""INSERT INTO agent_catalog_settings(agent_slug,visible,deleted,sort_order,card_title,card_subtitle,price_rub,price_prefix,badge,cover_fit,card_size,flow_key)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE visible=VALUES(visible),sort_order=VALUES(sort_order),card_title=VALUES(card_title),card_subtitle=VALUES(card_subtitle),price_rub=VALUES(price_rub),price_prefix=VALUES(price_prefix),badge=VALUES(badge),cover_fit=VALUES(cover_fit),card_size=VALUES(card_size),flow_key=VALUES(flow_key)""",
            (slug,int(bool(v['visible'])),int(bool(v.get('deleted',0))),int(v['sort_order']),str(v['card_title'])[:200],str(v['card_subtitle'])[:500],float(v['price_rub'] or 0),str(v['price_prefix'])[:24],str(v['badge'])[:40],str(v['cover_fit'])[:16],str(v['card_size'])[:16],str(v.get('flow_key') or 'native')[:64]))
    finally:c.close()
    return get(slug)
