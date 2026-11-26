from __future__ import annotations
import os, json, uuid, base64, hmac, hashlib, urllib.request, urllib.error
from decimal import Decimal
from pathlib import Path
import pymysql
import config as C

DB=dict(C.DB,cursorclass=pymysql.cursors.DictCursor)

def db():
    c=pymysql.connect(**DB); c.autocommit(True); return c

def _j(x): return json.dumps(x,ensure_ascii=False)
def _d(x,default):
    try:return json.loads(x) if isinstance(x,str) and x else default
    except Exception:return default

def commerce(slug:str)->dict:
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT * FROM agent_commerce WHERE agent_slug=%s',(slug,)); r=cur.fetchone()
    finally:c.close()
    if not r:
        return {'agent_slug':slug,'launch_status':'testing','target_cac_rub':100,'max_cac_rub':150,'avg_price_rub':0,'refund_reserve_pct':5,'payment_fee_pct':3.5,'legal_ready':0,'payment_ready':0,'analytics_ready':1,'portfolio_ready':0,'landing_ready':0,'direct_ready':0}
    return {k:(float(v) if isinstance(v,Decimal) else v) for k,v in r.items()}

def save_commerce(slug:str,b:dict)->dict:
    old=commerce(slug)
    vals={**old,**{k:v for k,v in b.items() if k in old}}
    c=db()
    try:
      with c.cursor() as cur:
        cur.execute('''INSERT INTO agent_commerce(agent_slug,launch_status,target_cac_rub,max_cac_rub,avg_price_rub,refund_reserve_pct,payment_fee_pct,legal_ready,payment_ready,analytics_ready,portfolio_ready,landing_ready,direct_ready)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON DUPLICATE KEY UPDATE launch_status=VALUES(launch_status),target_cac_rub=VALUES(target_cac_rub),max_cac_rub=VALUES(max_cac_rub),avg_price_rub=VALUES(avg_price_rub),refund_reserve_pct=VALUES(refund_reserve_pct),payment_fee_pct=VALUES(payment_fee_pct),legal_ready=VALUES(legal_ready),payment_ready=VALUES(payment_ready),analytics_ready=VALUES(analytics_ready),portfolio_ready=VALUES(portfolio_ready),landing_ready=VALUES(landing_ready),direct_ready=VALUES(direct_ready)''',
        (slug,vals['launch_status'],vals['target_cac_rub'],vals['max_cac_rub'],vals['avg_price_rub'],vals['refund_reserve_pct'],vals['payment_fee_pct'],int(bool(vals['legal_ready'])),int(bool(vals['payment_ready'])),int(bool(vals['analytics_ready'])),int(bool(vals['portfolio_ready'])),int(bool(vals['landing_ready'])),int(bool(vals['direct_ready']))))
    finally:c.close()
    return commerce(slug)

def landings(slug:str)->list[dict]:
    c=db()
    try:
      with c.cursor() as cur:cur.execute('SELECT * FROM agent_landings WHERE agent_slug=%s ORDER BY id DESC',(slug,)); rows=cur.fetchall()
    finally:c.close()
    for r in rows:
      r['benefits']=_d(r.pop('benefits_json',None),[]); r['faq']=_d(r.pop('faq_json',None),[]); r['price_from_rub']=float(r['price_from_rub'])
    return rows

def save_landing(slug:str,b:dict)->dict:
    lid=str(b.get('landing_id') or ('LND-'+uuid.uuid4().hex[:12])); path=(str(b.get('slug') or slug).strip('/ ') or slug)[:96]
    c=db()
    try:
      with c.cursor() as cur:
        cur.execute('''INSERT INTO agent_landings(landing_id,agent_slug,slug,title,subtitle,benefits_json,faq_json,price_from_rub,cta,status) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON DUPLICATE KEY UPDATE title=VALUES(title),subtitle=VALUES(subtitle),benefits_json=VALUES(benefits_json),faq_json=VALUES(faq_json),price_from_rub=VALUES(price_from_rub),cta=VALUES(cta),status=VALUES(status)''',
        (lid,slug,path,str(b.get('title') or '')[:220],str(b.get('subtitle') or ''),_j(b.get('benefits') or []),_j(b.get('faq') or []),float(b.get('price_from_rub') or 0),str(b.get('cta') or 'Запустить агента')[:120],str(b.get('status') or 'draft')[:16]))
    finally:c.close()
    return {'ok':True,'landing_id':lid,'slug':path}

def portfolio(slug:str)->list[dict]:
    c=db()
    try:
      with c.cursor() as cur:cur.execute('SELECT * FROM portfolio_cases WHERE agent_slug=%s ORDER BY sort_order,id DESC',(slug,)); rows=cur.fetchall()
    finally:c.close()
    return rows

def save_portfolio(slug:str,b:dict)->dict:
    cid=str(b.get('case_id') or ('CASE-'+uuid.uuid4().hex[:12]))
    c=db()
    try:
      with c.cursor() as cur:
        cur.execute('''INSERT INTO portfolio_cases(case_id,agent_slug,title,description,before_url,after_url,artifact_url,case_type,active,sort_order) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON DUPLICATE KEY UPDATE title=VALUES(title),description=VALUES(description),before_url=VALUES(before_url),after_url=VALUES(after_url),artifact_url=VALUES(artifact_url),case_type=VALUES(case_type),active=VALUES(active),sort_order=VALUES(sort_order)''',
        (cid,slug,str(b.get('title') or '')[:220],str(b.get('description') or ''),str(b.get('before_url') or '')[:500],str(b.get('after_url') or '')[:500],str(b.get('artifact_url') or '')[:500],str(b.get('case_type') or 'synthetic')[:24],int(bool(b.get('active',True))),int(b.get('sort_order') or 100)))
    finally:c.close()
    return {'ok':True,'case_id':cid}

def keywords(slug:str)->list[dict]:
    c=db()
    try:
      with c.cursor() as cur:cur.execute('SELECT * FROM acquisition_keywords WHERE agent_slug=%s ORDER BY id DESC',(slug,)); rows=cur.fetchall()
    finally:c.close()
    for r in rows:r['max_cpc_rub']=float(r['max_cpc_rub'])
    return rows

def save_keyword(slug:str,b:dict)->dict:
    kid=str(b.get('keyword_id') or ('KW-'+uuid.uuid4().hex[:12]))
    c=db()
    try:
      with c.cursor() as cur:
        cur.execute('''INSERT INTO acquisition_keywords(keyword_id,agent_slug,landing_slug,campaign,phrase,negatives,ad_title,ad_text,max_cpc_rub,status) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON DUPLICATE KEY UPDATE landing_slug=VALUES(landing_slug),campaign=VALUES(campaign),phrase=VALUES(phrase),negatives=VALUES(negatives),ad_title=VALUES(ad_title),ad_text=VALUES(ad_text),max_cpc_rub=VALUES(max_cpc_rub),status=VALUES(status)''',
        (kid,slug,str(b.get('landing_slug') or '')[:96],str(b.get('campaign') or '')[:191],str(b.get('phrase') or '')[:255],str(b.get('negatives') or ''),str(b.get('ad_title') or '')[:255],str(b.get('ad_text') or '')[:500],float(b.get('max_cpc_rub') or 0),str(b.get('status') or 'draft')[:16]))
    finally:c.close()
    return {'ok':True,'keyword_id':kid}

def funnel(agent_slug='',limit=500)->dict:
    c=db()
    try:
      with c.cursor() as cur:
        if agent_slug:
          cur.execute('SELECT event_type,COUNT(*) n,SUM(value_rub) value FROM funnel_events WHERE agent_slug=%s GROUP BY event_type',(agent_slug,))
        else: cur.execute('SELECT event_type,COUNT(*) n,SUM(value_rub) value FROM funnel_events GROUP BY event_type')
        rows=cur.fetchall()
    finally:c.close()
    d={r['event_type']:{'count':int(r['n'] or 0),'value':float(r['value'] or 0)} for r in rows}
    return d

def event(event_type:str,b:dict)->dict:
    eid='FE-'+uuid.uuid4().hex[:12]
    c=db()
    try:
      with c.cursor() as cur:cur.execute('INSERT INTO funnel_events(event_id,event_type,agent_slug,landing_slug,order_number,visitor_id,value_rub,data_json) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',(eid,event_type[:40],str(b.get('agent_slug') or '')[:64],str(b.get('landing_slug') or '')[:96],str(b.get('order_number') or '')[:40],str(b.get('visitor_id') or '')[:96],float(b.get('value_rub') or 0),_j(b.get('data') or {})))
    finally:c.close()
    return {'ok':True,'event_id':eid}

def economics(slug:str)->dict:
    cfg=commerce(slug); f=funnel(slug)
    c=db()
    try:
      with c.cursor() as cur:
        cur.execute("SELECT COUNT(*) jobs,SUM(status='done') completed,SUM(amount) revenue FROM orders WHERE job=%s",(slug,)); o=cur.fetchone() or {}
        cur.execute("SELECT COALESCE(-SUM(l.amount_rub),0) cogs FROM financial_ledger l JOIN orders o ON o.number=l.order_number WHERE o.job=%s AND l.kind='provider_cost'",(slug,)); x=cur.fetchone() or {}
    finally:c.close()
    revenue=float(o.get('revenue') or 0); cogs=float(x.get('cogs') or 0)
    paid=f.get('payment_success',{}).get('count',0); clicks=f.get('ad_click',{}).get('count',0); spend=f.get('ad_spend',{}).get('value',0)
    cac=round(spend/paid,2) if paid else 0
    contribution=round(revenue-cogs-spend,2)
    return {'jobs':int(o.get('jobs') or 0),'completed':int(o.get('completed') or 0),'revenue_rub':round(revenue,2),'cogs_rub':round(cogs,2),'ad_spend_rub':round(spend,2),'paid':paid,'clicks':clicks,'cac_rub':cac,'contribution_rub':contribution,'funnel':f,'commerce':cfg}

def readiness(slug:str)->dict:
    cfg=commerce(slug)
    c=db()
    try:
      with c.cursor() as cur:
        cur.execute("SELECT COUNT(*) n FROM agent_eval_runs WHERE agent_slug=%s AND kind='smoke' AND passed=1",(slug,)); smoke=int((cur.fetchone() or {}).get('n') or 0)>0
        cur.execute('SELECT COUNT(*) n FROM portfolio_cases WHERE agent_slug=%s AND active=1',(slug,)); pf=int((cur.fetchone() or {}).get('n') or 0)
        cur.execute("SELECT COUNT(*) n FROM agent_landings WHERE agent_slug=%s AND status='live'",(slug,)); ld=int((cur.fetchone() or {}).get('n') or 0)
        cur.execute("SELECT COUNT(*) n FROM acquisition_keywords WHERE agent_slug=%s AND status IN ('active','ready')",(slug,)); kw=int((cur.fetchone() or {}).get('n') or 0)
    finally:c.close()
    checks=[('agent',True),('smoke',smoke),('portfolio',pf>=3 or bool(cfg['portfolio_ready'])),('landing',ld>0 or bool(cfg['landing_ready'])),('pricing',True),('payments',bool(cfg['payment_ready'])),('analytics',bool(cfg['analytics_ready'])),('direct',kw>=10 or bool(cfg['direct_ready'])),('legal',bool(cfg['legal_ready']))]
    score=round(100*sum(1 for _,ok in checks if ok)/len(checks))
    return {'score':score,'checks':[{'id':k,'ok':ok} for k,ok in checks],'blockers':[k for k,ok in checks if not ok]}

def launch_board()->list[dict]:
    c=db()
    try:
      with c.cursor() as cur:cur.execute("SELECT slug,title,status FROM agents WHERE status IN ('live','preview') ORDER BY orders_ok DESC,id"); rows=cur.fetchall()
    finally:c.close()
    out=[]
    for r in rows:
      rr=readiness(r['slug']); out.append({**r,**rr,'launch_status':commerce(r['slug'])['launch_status']})
    return out

def create_payment(order_number:str,amount_rub:float,return_url:str,metadata:dict|None=None,description:str='')->dict:
    if os.getenv('JOBLOCK_PAYMENT_PROVIDER','').strip().lower() in ('openpay','dv'):
        return create_openpay_payment(order_number,amount_rub,return_url,metadata,description)
    shop=os.getenv('YOOKASSA_SHOP_ID','').strip(); key=os.getenv('YOOKASSA_SECRET_KEY','').strip()
    if not shop or not key: raise RuntimeError('YOOKASSA_SHOP_ID / YOOKASSA_SECRET_KEY not configured')
    amount_rub=round(float(amount_rub),2)
    if amount_rub<=0 or amount_rub>100000: raise ValueError('invalid payment amount')
    public=os.getenv('JOBLOCK_PUBLIC_URL','https://fabra.live').rstrip('/')
    if not str(return_url).startswith(public+'/'): raise ValueError('invalid payment return URL')
    body={'amount':{'value':f'{amount_rub:.2f}','currency':'RUB'},'capture':True,'confirmation':{'type':'redirect','return_url':return_url},'description':(description or f'Цифровая услуга Fabra, заказ {order_number}')[:128],'metadata':{'order_number':order_number,**(metadata or {})}}
    req=urllib.request.Request('https://api.yookassa.ru/v3/payments',data=_j(body).encode(),headers={'Content-Type':'application/json','Idempotence-Key':uuid.uuid4().hex,'Authorization':'Basic '+base64.b64encode(f'{shop}:{key}'.encode()).decode()},method='POST')
    try:
      with urllib.request.urlopen(req,timeout=30) as resp:r=json.loads(resp.read())
    except urllib.error.HTTPError as e: raise RuntimeError(e.read().decode(errors='replace')[:1000])
    pid=str(r.get('id') or ''); url=((r.get('confirmation') or {}).get('confirmation_url') or '')
    c=db()
    try:
      with c.cursor() as cur:cur.execute('INSERT INTO payments(payment_id,order_number,provider,amount_rub,status,confirmation_url,provider_json) VALUES(%s,%s,%s,%s,%s,%s,%s)',(pid,order_number,'yookassa',float(amount_rub),str(r.get('status') or 'pending'),url,_j(r)))
    finally:c.close()
    return {'ok':True,'payment_id':pid,'status':r.get('status'),'confirmation_url':url}

def _fetch_payment(payment_id:str)->dict:
    shop=os.getenv('YOOKASSA_SHOP_ID','').strip(); key=os.getenv('YOOKASSA_SECRET_KEY','').strip()
    if not shop or not key: raise RuntimeError('YooKassa credentials are not configured')
    req=urllib.request.Request('https://api.yookassa.ru/v3/payments/'+payment_id,headers={'Authorization':'Basic '+base64.b64encode(f'{shop}:{key}'.encode()).decode()},method='GET')
    with urllib.request.urlopen(req,timeout=20) as resp:return json.loads(resp.read())

def payment_webhook(payload:dict)->dict:
    obj=payload.get('object') or {}; pid=str(obj.get('id') or '')
    if not pid:return {'ok':False}
    try: verified=_fetch_payment(pid)
    except Exception as ex:return {'ok':False,'error':'verification failed: '+str(ex)[:180]}
    status=str(verified.get('status') or '')
    meta=verified.get('metadata') or {}
    c0=db()
    try:
      with c0.cursor() as cur:
        cur.execute('SELECT payment_id,order_number,amount_rub,status FROM payments WHERE payment_id=%s LIMIT 1',(pid,)); stored=cur.fetchone()
    finally:c0.close()
    verified_amount=round(float(((verified.get('amount') or {}).get('value') or 0)),2)
    verified_currency=str((verified.get('amount') or {}).get('currency') or '')
    if not stored:return {'ok':False,'error':'unknown payment'}
    if verified_currency!='RUB' or abs(float(stored.get('amount_rub') or 0)-verified_amount)>0.009:
      return {'ok':False,'error':'payment amount mismatch'}
    c1=db()
    try:
      with c1.cursor() as cur:cur.execute('UPDATE payments SET status=%s,provider_json=%s WHERE payment_id=%s',(status,_j(verified),pid))
    finally:c1.close()
    if status=='succeeded' and str(meta.get('kind') or '')=='wallet_topup':
      try:
        import wallet as W
        uid=str(meta.get('user_id') or ''); amount=verified_amount
        if uid and amount>0: W.adjust(uid,amount,'topup',f'{pid}:wallet_topup',payment_id=pid,note='Пополнение через ЮKassa')
        return {'ok':True,'status':status,'wallet_topup':True}
      except Exception as ex:return {'ok':False,'error':'wallet credit failed: '+str(ex)[:180]}
    c=db(); order_number=''; agent_slug=''
    try:
      with c.cursor() as cur:
        cur.execute('SELECT p.*,o.job agent_slug FROM payments p LEFT JOIN orders o ON o.number=p.order_number WHERE p.payment_id=%s',(pid,)); p=cur.fetchone()
        if p:
          order_number=p['order_number']; agent_slug=p.get('agent_slug') or ''
          cur.execute('UPDATE payments SET status=%s,provider_json=%s WHERE payment_id=%s',(status,_j(verified),pid))
          if status=='succeeded':
            cur.execute("INSERT IGNORE INTO financial_ledger(entry_key,order_number,kind,amount_rub,note) VALUES(%s,%s,'payment',%s,%s)",(f"{order_number}:payment",order_number,float(p['amount_rub']),_j({'payment_id':pid})))
            cur.execute("UPDATE orders SET status=CASE WHEN status='awaiting_payment' THEN 'paid' ELSE status END, paid_at=COALESCE(paid_at,NOW()) WHERE number=%s",(order_number,))
            event('payment_success',{'order_number':order_number,'agent_slug':agent_slug,'value_rub':float(p['amount_rub'])})
          elif status=='canceled':
            cur.execute("UPDATE orders SET status=CASE WHEN status='awaiting_payment' THEN 'payment_failed' ELSE status END WHERE number=%s",(order_number,))
    finally:c.close()
    if status=='succeeded' and order_number:
      try:
        import engine as E, runner as R, threading
        ag=E.find_agent(agent_slug)
        if ag:
          st=C.WORKS_DIR/order_number/'state.json'
          if not st.exists():
            cc=db()
            try:
              with cc.cursor() as cur:
                cur.execute('SELECT payload,amount FROM orders WHERE number=%s',(order_number,)); oo=cur.fetchone() or {}
            finally:cc.close()
            pp=_d(oo.get('payload'),{}); desc=str(pp.get('text') or '')
            E.init_order(order_number,'checkout',agent_slug,ag,{'client':'','external_id':order_number,'title':agent_slug,'description':desc,'price':float(oo.get('amount') or 0), 'staged_ids': pp.get('staged_ids') or [], 'master': pp.get('master') or {}})
          cc=db()
          try:
            with cc.cursor() as cur:cur.execute("UPDATE orders SET status='starting' WHERE number=%s",(order_number,))
          finally:cc.close()
          if agent_slug!='presentation-maker':
            threading.Thread(target=R.run_order,args=(order_number,),daemon=True).start()
      except Exception as ex: print('payment runner start failed:',ex,flush=True)
    return {'ok':True,'status':status}


# --- OpenPay (dv-merchant) billing -----------------------------------------
def _dv_conf() -> dict:
    vals = {}
    try:
        with open('/etc/fabra/dv.env', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line and '=' in line and not line.startswith('#'):
                    k, v = line.split('=', 1)
                    vals[k.strip()] = v.strip().strip('"\'')
    except FileNotFoundError:
        pass
    def get(k, default=''):
        return str(os.getenv(k) or vals.get(k) or default).strip()
    return {'api_key': get('DV_API_KEY'), 'client_key': get('DV_CLIENT_KEY'),
            'store_id': get('DV_STORE_ID'),
            'merchant': get('DV_MERCHANT_API', 'https://openpay.click/api/v1/external')}


def _ops_log(kind: str, order: str, status: str, amount: float, pay_url: str = '') -> None:
    try:
        body = {'project': 'fabra', 'kind': kind, 'order_id': order,
                'status': status, 'amount': float(amount), 'pay_url': pay_url}
        req = urllib.request.Request('https://openpay.click/ops/log/events',
                                     data=_j(body).encode(),
                                     headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(req, timeout=8):
            pass
    except Exception:
        pass  # ops log is observability only, never blocks a payment


def create_openpay_payment(order_number: str, amount_rub: float, return_url: str,
                           metadata: dict | None = None, description: str = '') -> dict:
    conf = _dv_conf()
    if not conf['api_key']:
        raise RuntimeError('DV_API_KEY not configured (/etc/fabra/dv.env)')
    amount_rub = round(float(amount_rub), 2)
    if amount_rub <= 0 or amount_rub > 100000:
        raise ValueError('invalid payment amount')
    public = os.getenv('JOBLOCK_PUBLIC_URL', 'https://fabra.live').rstrip('/')
    if not str(return_url).startswith(public + '/'):
        raise ValueError('invalid payment return URL')
    rate = float(os.getenv('JOBLOCK_PAYMENT_USD_RATE', '80') or 80)
    amount_usd = round(amount_rub / rate, 2)
    if amount_usd < 0.10:
        raise ValueError('payment amount is below the 0.10 USD minimum')
    body = {'amount': amount_usd, 'currency_code': 'USD',
            'store_external_id': str(order_number)[:96]}
    req = urllib.request.Request(conf['merchant'].rstrip('/') + '/wallet',
                                 data=json.dumps(body).encode(),
                                 headers={'X-Api-Key': conf['api_key'],
                                          'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(e.read().decode(errors='replace')[:1000])
    data = result.get('data') or {}
    wallet_id = str(data.get('id') or '')
    pay_url = str(data.get('pay_url') or '')
    if not wallet_id or not pay_url:
        raise RuntimeError('OpenPay response has no wallet id / pay_url')
    stored = {'metadata': metadata or {}, 'description': description,
              'amount_usd': amount_usd, 'usd_rate': rate, 'store_external_id': body['store_external_id']}
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute('INSERT INTO payments(payment_id,order_number,provider,amount_rub,status,confirmation_url,provider_json) VALUES(%s,%s,%s,%s,%s,%s,%s)',
                        (wallet_id, order_number, 'openpay', amount_rub, 'pending', pay_url, _j(stored)))
    finally:
        c.close()
    _ops_log('checkout', order_number, 'pending', amount_usd, pay_url)
    return {'ok': True, 'provider': 'openpay', 'payment_id': wallet_id,
            'status': 'pending', 'confirmation_url': pay_url, 'amount_usd': amount_usd}


def openpay_webhook(raw: bytes, signature: str) -> dict:
    conf = _dv_conf()
    if not conf['client_key'] or not signature:
        return {'ok': False, 'error': 'signature verification failed'}
    if not hmac.compare_digest(str(signature).strip(), hmac.new(conf['client_key'].encode(), raw, hashlib.sha256).hexdigest()):
        return {'ok': False, 'error': 'signature verification failed'}
    try:
        payload = json.loads(raw.decode('utf-8'))
    except Exception:
        return {'ok': False, 'error': 'invalid webhook payload'}
    external = str(payload.get('store_external_id') or '')
    amount_usd = float(payload.get('amount') or 0)
    if payload.get('sandbox') or external.startswith('sandbox-'):
        _ops_log('sandbox', external, 'sandbox', amount_usd)
        return {'ok': True, 'status': 'sandbox', 'response': 'OK'}
    if str(payload.get('type') or '') != 'PaymentReceived' or str(payload.get('status') or '') != 'paid':
        return {'ok': True, 'status': 'ignored', 'response': 'OK'}
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM payments WHERE order_number=%s AND provider='openpay' ORDER BY id DESC LIMIT 1", (external,))
            row = cur.fetchone()
    finally:
        c.close()
    if not row:
        return {'ok': False, 'error': 'unknown payment'}
    if str(row.get('status') or '') == 'succeeded':
        return {'ok': True, 'status': 'succeeded', 'response': 'OK'}  # idempotent
    stored = _d(row.get('provider_json'), {})
    expected = round(float(row.get('amount_rub') or 0) / float(stored.get('usd_rate') or 80), 2)
    if abs(amount_usd - expected) > 0.02:
        return {'ok': False, 'error': 'payment amount mismatch'}
    pid = str(row.get('payment_id') or '')
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute('UPDATE payments SET status=%s,provider_json=%s WHERE payment_id=%s',
                        ('succeeded', _j({**stored, 'webhook': payload}), pid))
    finally:
        c.close()
    meta = stored.get('metadata') or {}
    if str(meta.get('kind') or '') == 'wallet_topup':
        import wallet as W
        uid = str(meta.get('user_id') or '')
        if uid:
            W.adjust(uid, float(row.get('amount_rub') or 0), 'topup',
                     f'{pid}:wallet_topup', payment_id=pid, note='Top-up via OpenPay')
    else:
        order_number = str(row.get('order_number') or '')
        c = db()
        try:
            with c.cursor() as cur:
                cur.execute("INSERT IGNORE INTO financial_ledger(entry_key,order_number,kind,amount_rub,note) VALUES(%s,%s,'payment',%s,%s)",
                            (f'{order_number}:payment', order_number, float(row.get('amount_rub') or 0), _j({'payment_id': pid})))
                cur.execute("UPDATE orders SET status=CASE WHEN status='awaiting_payment' THEN 'paid' ELSE status END, paid_at=COALESCE(paid_at,NOW()) WHERE number=%s", (order_number,))
                cur.execute('SELECT job FROM orders WHERE number=%s', (order_number,))
                o = cur.fetchone() or {}
            event('payment_success', {'order_number': order_number,
                                      'agent_slug': o.get('job') or '', 'value_rub': float(row.get('amount_rub') or 0)})
        finally:
            c.close()
        try:
            import engine as E, runner as R, threading
            ag = E.find_agent(o.get('job') or '')
            if ag:
                c = db()
                try:
                    with c.cursor() as cur:
                        cur.execute('UPDATE orders SET status=%s WHERE number=%s', ('starting', order_number))
                finally:
                    c.close()
                if o.get('job') != 'presentation-maker':
                    threading.Thread(target=R.run_order, args=(order_number,), daemon=True).start()
        except Exception as ex:
            print('openpay runner start failed:', ex, flush=True)
    _ops_log('paid', external, 'paid', amount_usd)
    return {'ok': True, 'status': 'succeeded', 'response': 'OK'}


def export_direct_xlsx(slug:str,path:str)->str:
    from openpyxl import Workbook
    rows=keywords(slug)
    wb=Workbook(); ws=wb.active; ws.title='Yandex Direct'
    ws.append(['Campaign','Keyword','Negative keywords','Ad title','Ad text','Landing','Max CPC RUB','Status'])
    for r in rows:
      ws.append([r.get('campaign',''),r.get('phrase',''),r.get('negatives',''),r.get('ad_title',''),r.get('ad_text',''),r.get('landing_slug',''),r.get('max_cpc_rub',0),r.get('status','')])
    ws.freeze_panes='A2'; ws.auto_filter.ref=ws.dimensions
    for col,w in {'A':24,'B':40,'C':30,'D':42,'E':64,'F':28,'G':16,'H':14}.items(): ws.column_dimensions[col].width=w
    wb.save(path); return path
