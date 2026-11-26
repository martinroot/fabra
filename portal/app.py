"""
JobLock Portal — туду-дашборд и точка входа агентского слоя (Python).
Работает поверх php-портала (nginx :8080 проксирует /portal/ сюда).

Фаза 1: канбан-дашборд задач с прогресс-барами. Далее сюда же встанет
раннер агентов и шлюз бирж. JSON API под /api/tasks.
Привязка 127.0.0.1 — только локально, наружу не смотрим.
"""
from __future__ import annotations
import os, json, datetime
from pathlib import Path
import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect, UploadFile, File, Form
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, Response
import pymysql
import config as C

C.ensure_dirs()
DB = dict(C.DB, cursorclass=pymysql.cursors.DictCursor)
PORT = C.PORT

app = FastAPI(title="JobLock Portal", docs_url=None, redoc_url=None)


def db():
    c = pymysql.connect(**DB)
    c.autocommit(True)
    return c


def _order_access(req, number: str) -> bool:
    """Protect account orders; legacy anonymous orders remain accessible by their random id."""
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT user_id FROM orders WHERE number=%s LIMIT 1',(number,)); row=cur.fetchone()
    finally:c.close()
    if not row:return False
    owner=str(row.get('user_id') or '')
    if not owner:return True
    try:
        import auth as A
        u=A.current_user_from_sid(req.cookies.get(A.SESSION_COOKIE,''))
        return bool(u and str(u.get('user_id') or '')==owner)
    except Exception:return False


def _access_error():
    return JSONResponse({'ok':False,'error':'order access denied'},403)


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')

import asyncio as _a
from pathlib import Path as _P


def _order_state(number: str) -> dict:
    """Снимок заказа: статус + сообщения + результат."""
    import re as _re
    works = C.WORKS_DIR
    safe = _re.sub(r"[^0-9A-Za-z\-_.]", "", number)
    status = ""
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT status FROM orders WHERE number=%s", (number,))
            row = cur.fetchone()
            if row:
                status = row["status"]
    finally:
        c.close()
    msgs, result, progress = [], "", 0
    d = works / safe
    if d.exists():
        cp = d / "conversation.jsonl"
        if cp.exists():
            for ln in cp.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                try:
                    msgs.append(json.loads(ln))
                except Exception:
                    pass
        out = d / "out"
        if out.exists():
            fs = sorted(out.glob("step-*.txt"))
            if fs:
                try:
                    result = fs[-1].read_text(encoding="utf-8", errors="replace")
                except Exception:
                    result = ""
        sp = d / "state.json"
        if sp.exists():
            try:
                sd = json.loads(sp.read_text(encoding="utf-8"))
                progress = sd.get("progress", 0)
            except Exception:
                pass
    return {"number": number, "status": status, "progress": progress,
            "messages": msgs, "result": result}


@app.websocket("/ws/dc/{job}")
async def ws_dc(ws: WebSocket, job: str):
    """Native chat websocket with resumable order sessions.

    - If query contains ?order=DC-..., websocket attaches to the existing order.
    - Otherwise the first meaningful user message creates a new order.
    - Conversation history is restored through HTTP, websocket only streams new updates.
    """
    import asyncio as _a
    from pathlib import Path as _P
    import re as _re
    await ws.accept()
    num = None
    known_count = 0
    last_status = None
    pushed_result = False
    pumping = True
    free_consult_count = 0
    free_consult_history = []

    def conv_path(n):
        return C.WORKS_DIR / _re.sub(r"[^0-9A-Za-z\-_.]", "", n) / "conversation.jsonl"

    def stat_of(n):
        st = ""
        c = db()
        try:
            with c.cursor() as cur:
                cur.execute("SELECT status FROM orders WHERE number=%s", (n,))
                row = cur.fetchone()
                if row:
                    st = row["status"]
        finally:
            c.close()
        return st

    def order_exists(n):
        if not n:
            return False
        c = db()
        try:
            with c.cursor() as cur:
                cur.execute("SELECT number,user_id FROM orders WHERE number=%s LIMIT 1", (n,))
                row=cur.fetchone()
                if not row:return False
                if not row.get('user_id'):return True
                try:
                    import auth as _Auth
                    u=_Auth.current_user_from_sid(ws.cookies.get(_Auth.SESSION_COOKIE,''))
                    return bool(u and str(u.get('user_id') or '')==str(row['user_id']))
                except Exception:return False
        finally:
            c.close()

    def result_of(n):
        import re as _re2
        d = C.WORKS_DIR / _re2.sub(r"[^0-9A-Za-z\-_.]", "", n)
        out = d / "out"
        if out.exists():
            fs = list(out.glob("step-*.txt")) + list(out.glob("followup-*.txt"))
            fs = sorted(fs, key=lambda p: p.stat().st_mtime)
            if fs:
                try:
                    return fs[-1].read_text(encoding="utf-8", errors="replace")
                except Exception:
                    return ""
        return ""

    STATUS_READABLE = {
        "needinfo": "❓ Additional information needed",
        "blocked": "⛔ Data or a user decision is required",
        "failed": "⚠️ Could not complete the job",
    }

    # Optional resume: the UI restores history via HTTP, and the websocket only
    # continues streaming fresh agent output and status changes.
    try:
        _resume = str(ws.query_params.get('order') or '').strip()
    except Exception:
        _resume = ''
    if _resume and _re.fullmatch(r'[A-Za-z0-9_.\-]{4,64}', _resume) and order_exists(_resume):
        num = _resume
        cp = conv_path(num)
        if cp.exists():
            try:
                known_count = len(cp.read_text(encoding='utf-8').splitlines())
            except Exception:
                known_count = 0
        last_status = stat_of(num)
        pushed_result = last_status == 'done' and bool(result_of(num))

    async def pump_loop():
        nonlocal last_status, pushed_result, num, known_count
        while pumping:
            try:
                await _a.sleep(0.5)
                if not num:
                    continue
                st = stat_of(num)
                cp = conv_path(num)
                if cp.exists():
                    lines = cp.read_text(encoding="utf-8").splitlines()
                    fresh = lines[known_count:]
                    known_count = len(lines)
                    for ln in fresh:
                        if not ln.strip():
                            continue
                        try:
                            m = json.loads(ln)
                        except Exception:
                            continue
                        if m.get("sender") == "agent":
                            await ws.send_json({"text": m.get("text", "")})
                if st != last_status:
                    last_status = st
                    _status_text = STATUS_READABLE.get(st)
                    if _status_text:
                        await ws.send_json({"text": _status_text})
                if st == "done" and not pushed_result:
                    r = result_of(num)
                    if r:
                        pushed_result = True
                        await ws.send_json({"text": "✅ Done. Article for order #"+num+"." + chr(10) + chr(10) + r[:12000]})
            except Exception:
                return

    pump_task = _a.create_task(pump_loop())

    try:
        while True:
            raw = await ws.receive_text()
            try:
                body = json.loads(raw)
            except Exception:
                body = {}
            msg = ""
            staged_ids = body.get("staged_ids") if isinstance(body, dict) else []
            master = body.get("master") if isinstance(body, dict) and isinstance(body.get("master"), dict) else {}
            ms = body.get("messages") if isinstance(body, dict) else None
            if isinstance(ms, list) and ms:
                last = ms[-1] if isinstance(ms[-1], dict) else {}
                msg = last.get("text") or ""
            if not msg and isinstance(body, dict):
                msg = body.get("text") or ""

            if not num:
                auto_wallet=False; wallet_user=None; wallet_amount=0.0
                media_action = isinstance(staged_ids, list) and bool(staged_ids) and job in {'photo-restore','neuro-photo','hair-style','interior-design','landscape-design','marketplace-photo','wb-model'}
                if os.getenv('JOBLOCK_REQUIRE_PAYMENT','1') == '1':
                    try:
                        import auth as _Auth, wallet as _Wallet, catalog_admin as _Catalog
                        wallet_user=_Auth.current_user_from_sid(ws.cookies.get(_Auth.SESSION_COOKIE,''))
                        _ag0=__import__('engine').find_agent(job); _card0=_Catalog.get(job)
                        wallet_amount=float(_card0.get('price_rub') or (_ag0 or {}).get('price') or 0)
                        auto_wallet=bool(wallet_user and wallet_amount>0 and _Wallet.balance(wallet_user['user_id'])+1e-9>=wallet_amount)
                    except Exception: auto_wallet=False
                if os.getenv('JOBLOCK_REQUIRE_PAYMENT','1') == '1' and not auto_wallet:
                    msg = msg.strip()
                    if not msg:
                        await ws.send_json({'text':'Describe your task in one sentence — I will clarify the details and explain how I will approach it.'})
                        continue
                    # Media action stays in chat: check wallet/auth without free-consult LLM.
                    if media_action:
                        if wallet_user:
                            try: current_balance = _Wallet.balance(wallet_user['user_id'])
                            except Exception: current_balance = 0.0
                            await ws.send_json({'text':f'To start, {wallet_amount:.0f} ₽ is required. Current balance: {current_balance:.2f} ₽. Please top up your balance and try again.', 'custom':{'balance_required':True,'required_rub':wallet_amount,'balance_rub':current_balance}})
                        else:
                            await ws.send_json({'text':'Sign in to check your balance and start processing right here in this chat.', 'custom':{'auth_required':True}})
                        continue
                    free_consult_count += 1
                    checkout = '/checkout.html?agent='+job
                    try:
                        import engine as _E
                        ag = _E.find_agent(job)
                        if not ag or ag.get('status') != 'live':
                            await ws.send_json({'text':'The agent is currently unavailable.'})
                            continue
                        br = _E.agent_brains(job)
                        role = str(br.get('role') or ag.get('role') or '')[:12000]
                        model = str(br.get('model') or ag.get('model') or C.DEFAULT_MODEL)
                        provider, real_model, _ = _E.route_model(model)
                        sys = (
                            'Ты живой специализированный ИИ-агент Fabra. Сейчас бесплатный этап знакомства с задачей до оплаты. '
                            'Пойми запрос и кратко скажи план. Не задавай уточняющих вопросов, если услуга понятна и материал уже приложен. '
                            'Не утверждай, что уже выполнил работу, не вызывай инструменты и не обещай несуществующие возможности. '
                            'Если для запуска действительно отсутствует обязательный материал, попроси только этот материал, без вопросов о второстепенных деталях. '
                            'Write in English, concisely and professionally. Внутренняя специализация:\n' + role
                        )
                        if job == 'photo-restore':
                            sys += ('\nДля реставрации фото используй разумные настройки по умолчанию: натуральный стиль, '
                                    'средняя интенсивность и сохранение оригинальных цветов. Не спрашивай, какие повреждения важнее. '
                                    'Если фото приложено — подтверждай готовность начать реставрацию; если фото не приложено — попроси загрузить фото.')
                        if isinstance(staged_ids, list) and staged_ids:
                            sys += '\nВ сообщении уже есть прикреплённое изображение (staged upload). Не говори, что фото отсутствует; сообщи, что оно получено и для запуска нужен только заказ/оплата.'
                        free_consult_history.append({'role':'user','content':msg})
                        hist = free_consult_history[-6:]
                        answer = await _a.to_thread(_E.complete, provider, real_model, [{'role':'system','content':sys}]+hist, 350)
                        free_consult_history.append({'role':'assistant','content':answer})
                        suffix = ''
                        if free_consult_count >= 3:
                            suffix = '\n\nTask understood. To start the tools and execution, please place an order.'
                        await ws.send_json({'text':answer+suffix,'custom':{'checkout':checkout,'consultation':True,'consult_count':free_consult_count,'actions':[{'label':'Place order and start','url':checkout},{'label':'Top up balance','url':'/account.html'}],'debug':{'provider':provider,'model':real_model,'request':{'messages':[{'role':'system','content':sys},{'role':'user','content':msg}],'max_tokens':350},'response':answer}}})
                    except Exception:
                        await ws.send_json({'text':'Task understood. To start the tools and execution, please place an order.','custom':{'checkout':checkout,'consultation':True,'consult_count':free_consult_count}})
                    continue
                import hashlib as _hl, time as _tm
                msg = msg.strip()
                if not msg:
                    await ws.send_json({"error": "Please describe your task in at least one sentence."})
                    continue
                payload = json.dumps({"text": msg, "files": [], "staged_ids": [str(x) for x in (staged_ids or [])][:10], "master": master}, ensure_ascii=False)
                n = "DC" + "-" + _hl.sha1(("%s%s" % (msg, _tm.time())).encode()).hexdigest()[:8]
                c = db()
                try:
                    with c.cursor() as cur:
                        cur.execute("SELECT code,status,price FROM agents WHERE slug=%s LIMIT 1", (job,))
                        ag = cur.fetchone()
                        if not ag or ag.get("status") != "live":
                            await ws.send_json({"error": "The agent is unavailable."})
                            continue
                        if auto_wallet:
                            cur.execute("INSERT INTO orders (number,source,job,agent_code,client,user_id,payload,amount,tokens,status,paid_at) VALUES (%s,'wallet',%s,%s,%s,%s,%s,%s,0,'paid',NOW())", (n,job,ag["code"],wallet_user.get('email') or '',wallet_user['user_id'],payload,wallet_amount))
                        else:
                            cur.execute("INSERT INTO orders (number,source,job,agent_code,client,payload,amount,tokens,status) VALUES (%s,'dc',%s,%s,'',%s,%s,0,'starting')", (n,job,ag["code"],payload,float(ag.get("price") or 0)))
                        c.commit()
                        num = n
                        try:
                            qp = ws.query_params
                            cur.execute("INSERT INTO order_attribution (order_number,landing_slug,utm_source,utm_medium,utm_campaign,utm_content,utm_term,yclid,referrer) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE utm_source=VALUES(utm_source),utm_campaign=VALUES(utm_campaign),utm_term=VALUES(utm_term),yclid=VALUES(yclid)",
                                (n, str(qp.get('landing') or job)[:96], str(qp.get('utm_source') or '')[:96], str(qp.get('utm_medium') or '')[:96], str(qp.get('utm_campaign') or '')[:191], str(qp.get('utm_content') or '')[:191], str(qp.get('utm_term') or '')[:255], str(qp.get('yclid') or '')[:255], str(ws.headers.get('referer') or '')[:500]))
                        except Exception as _attr_ex:
                            print('attribution save failed:', _attr_ex, flush=True)
                finally:
                    c.close()
                if auto_wallet:
                    import wallet as _Wallet
                    _Wallet.spend(wallet_user['user_id'],wallet_amount,n)
                    _lc=db()
                    try:
                        with _lc.cursor() as _cur: _cur.execute("INSERT IGNORE INTO financial_ledger(entry_key,order_number,kind,amount_rub,note) VALUES(%s,%s,'payment',%s,%s)",(f'{n}:wallet_payment',n,wallet_amount,'Оплата с баланса Fabra'))
                    finally: _lc.close()
                try:
                    import engine as _E
                    import runner as _R
                    _agent = _E.find_agent(job)
                    if _agent:
                        _E.init_order(num, 'dc', job, _agent, {
                            'client': '', 'external_id': num, 'title': job,
                            'description': msg, 'price': float(ag.get('price') or 0),
                            'staged_ids': [str(x) for x in (staged_ids or [])][:10], 'master': master,
                        })
                        try:
                            import workspace_core as _W
                            _pkg = _agent.get('package') or {}
                            _wcfg = _pkg.get('workspace') or {}
                            _W.ensure_workspace(
                                num, job,
                                _wcfg.get('environment') or 'text-basic',
                                bool(_wcfg.get('persistent'))
                            )
                        except Exception as _ws_ex:
                            print('workspace precreate failed:', _ws_ex, flush=True)
                        _staged_files = _consume_staged_uploads(num, staged_ids)
                        if staged_ids and not _staged_files:
                            try:
                                _E.log_line(_E.order_dir(num), type='input.stage_failed', staged_ids=[str(x) for x in staged_ids])
                            except Exception: pass
                        if _staged_files:
                            try:
                                _cp = conv_path(num)
                                with open(str(_cp), 'a', encoding='utf-8') as _f:
                                    _f.write(json.dumps({'ts':now(),'sender':'client','text':'Прикреплены файлы: '+', '.join(x['name'] for x in _staged_files)},ensure_ascii=False)+chr(10))
                            except Exception: pass
                        _a.create_task(_a.to_thread(_R.run_order, num))
                except Exception as _boot_ex:
                    print('direct runner boot failed:', _boot_ex, flush=True)
                await ws.send_json({"text": "⚡ № "+num+" · the agent is enabled and already working.", "custom": {"joblock": {"number": num}}})
            else:
                # Existing paid orders can receive staged files after checkout.
                # Consume them into the persistent workspace before waking the runner.
                if isinstance(staged_ids, list) and staged_ids:
                    try:
                        _staged_files = _consume_staged_uploads(num, staged_ids)
                        if staged_ids and not _staged_files:
                            await ws.send_json({'text':'Could not retrieve the attached photo. Please attach it again.'})
                            continue
                    except Exception as _stage_ex:
                        print('existing order staged upload failed:', _stage_ex, flush=True)
                        await ws.send_json({'text':'Could not retrieve the attached photo. Please attach it again.'})
                        continue
                # run_followup/run_order append the client message exactly once;
                # do not write it here as well or chat shows duplicate messages.
                should_wake = False
                c = db()
                try:
                    with c.cursor() as cur:
                        cur.execute("SELECT status FROM orders WHERE number=%s", (num,))
                        _row = cur.fetchone() or {}
                        _old_status = _row.get('status') or ''
                        if _old_status in ('needinfo','blocked','failed','new','queued'):
                            should_wake = True
                            cur.execute("UPDATE orders SET status='starting' WHERE number=%s", (num,))
                        elif _old_status in ('done','paid'):
                            cur.execute("UPDATE orders SET status='starting' WHERE number=%s", (num,))
                            should_wake = True if isinstance(master,dict) and master else 'followup'
                finally:
                    c.close()
                try:
                    sp = conv_path(num).parent / "state.json"
                    if sp.exists() and should_wake is True:
                        sd = json.loads(sp.read_text(encoding="utf-8"))
                        sd["status"] = "new"
                        for _k in ('need_missing','clarify_question','clarify_style',
                                   'clarify_options','clarify_sent','clarify_sent_at','error'):
                            sd.pop(_k, None)
                        sp.write_text(json.dumps(sd, ensure_ascii=False, indent=2), encoding="utf-8")
                    if should_wake:
                        import runner as _R
                        if should_wake == 'followup':
                            pushed_result = True
                            _a.create_task(_a.to_thread(_R.run_followup, num, msg))
                        else:
                            _a.create_task(_a.to_thread(_R.run_order, num, False, msg))
                except Exception as _wake_ex:
                    print('direct runner wake failed:', _wake_ex, flush=True)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        pumping = False
        try:
            pump_task.cancel()
        except Exception:
            pass


@app.get('/')
def index():
    return HTMLResponse(DASH)


@app.get('/api/tasks')
def tasks(status: str = '', agent: str = ''):
    sql = "SELECT * FROM tasks WHERE 1=1"
    args = []
    if status:
        sql += " AND status=%s"; args.append(status)
    if agent:
        sql += " AND agent_code=%s"; args.append(agent)
    sql += " ORDER BY priority, id DESC"
    c = db()
    with c.cursor() as cur:
        cur.execute(sql, args)
        rows = cur.fetchall()
    c.close()
    return JSONResponse({'ok': True, 'count': len(rows), 'tasks': clean(rows)})


@app.post('/api/tasks')
async def create(req: Request):
    b = await req.json()
    title = (b.get('title') or '').strip()
    if not title:
        return JSONResponse({'ok': False, 'error': 'title is required'}, 400)
    c = db()
    with c.cursor() as cur:
        cur.execute(
            "INSERT INTO tasks (title,status,progress,cat,agent_code,agent_slug,order_number,priority,note) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (title, b.get('status','todo'), int(b.get('progress',0)),
             b.get('cat',''), b.get('agent_code',''), b.get('agent_slug',''),
             b.get('order_number',''), int(b.get('priority',3)), b.get('note','')))
        tid = cur.lastrowid
    c.close()
    return JSONResponse({'ok': True, 'id': tid})


@app.patch('/api/tasks/{tid}')
async def update(tid: int, req: Request):
    b = await req.json()
    allowed = {'status','progress','cat','agent_code','agent_slug','order_number','priority','note','title'}
    sets, args = [], []
    for k, v in b.items():
        if k not in allowed:
            continue
        sets.append(f"{k}=%s")
        args.append(int(v) if k in ('progress','priority') else v)
    if not sets:
        return JSONResponse({'ok': False, 'error': 'no fields provided'}, 400)
    args.append(tid)
    c = db()
    with c.cursor() as cur:
        cur.execute(f"UPDATE tasks SET {','.join(sets)} WHERE id=%s", args)
        n = cur.rowcount
    c.close()
    return JSONResponse({'ok': True, 'changed': n})


@app.delete('/api/tasks/{tid}')
def delete(tid: int):
    c = db()
    with c.cursor() as cur:
        cur.execute("DELETE FROM tasks WHERE id=%s", (tid,))
        n = cur.rowcount
    c.close()
    return JSONResponse({'ok': True, 'changed': n})


@app.post('/api/ingest')
async def ingest_card(req: Request):
    """Приём карточки с биржи: подбор агента + создание заказа."""
    import ingest as ING
    b = await req.json()
    card = {
        'source': b.get('source', 'manual'),
        'external_id': b.get('external_id') or b.get('id') or '',
        'title': b.get('title', ''),
        'description': b.get('description', ''),
        'price': b.get('price'),
        'client': b.get('client', ''),
        'slug': b.get('agent') or b.get('slug', ''),  # можно явно задать агента
    }
    r = ING.ingest(card)
    return JSONResponse(r)


@app.get('/api/stats')
def stats():
    c = db()
    with c.cursor() as cur:
        cur.execute("SELECT status, COUNT(*) n FROM tasks GROUP BY status")
        rows = {r['status']: r['n'] for r in cur.fetchall()}
    c.close()
    return JSONResponse({'ok': True, 'stats': rows})


@app.get("/api/meta")
def meta():
    return JSONResponse({
        "ok": True, "promo_tokens": C.PROMO_TOKENS,
        "promo_seconds": C.PROMO_SECONDS, "rub_per_usd": C.RUB_PER_USD,
    })


def _admin_session_sign(username: str, expires: int) -> str:
    import base64, hashlib, hmac
    payload = f"{username}|{expires}"
    sig = hmac.new(C.ADMIN_TOKEN.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}|{sig}".encode("utf-8")).decode("ascii").rstrip("=")

def _admin_session_valid(value: str) -> bool:
    import base64, hashlib, hmac, time
    if not value or not C.ADMIN_TOKEN:
        return False
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode("utf-8")
        username, exp_s, sig = raw.rsplit("|", 2)
        if username != C.ADMIN_USERNAME or int(exp_s) < int(time.time()):
            return False
        payload = f"{username}|{exp_s}"
        expected = hmac.new(C.ADMIN_TOKEN.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)
    except Exception:
        return False

def _admin_ok(req: Request) -> bool:
    import hmac
    token = req.headers.get("x-joblock-admin", "")
    if C.ADMIN_TOKEN and token and hmac.compare_digest(token, C.ADMIN_TOKEN):
        return True
    return _admin_session_valid(req.cookies.get("fabra_admin", ""))

_ADMIN_LOGIN_ATTEMPTS: dict[str, list[int]] = {}

@app.post("/api/admin/login")
async def admin_login(req: Request):
    import hmac, time
    body = await req.json()
    ip = req.client.host if req.client else "unknown"
    now_ts = int(time.time())
    attempts = [t for t in _ADMIN_LOGIN_ATTEMPTS.get(ip, []) if now_ts - t < 900]
    if len(attempts) >= 10:
        return JSONResponse({"ok": False, "error": "Too many attempts. Please try again later."}, 429)
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    if not C.ADMIN_PASSWORD:
        return JSONResponse({"ok": False, "error": "JOBLOCK_ADMIN_PASSWORD is not configured"}, 503)
    if not (hmac.compare_digest(username, C.ADMIN_USERNAME) and hmac.compare_digest(password, C.ADMIN_PASSWORD)):
        attempts.append(now_ts); _ADMIN_LOGIN_ATTEMPTS[ip] = attempts
        return JSONResponse({"ok": False, "error": "Invalid login or password"}, 401)
    _ADMIN_LOGIN_ATTEMPTS.pop(ip, None)
    expires = int(time.time()) + 12 * 3600
    resp = JSONResponse({"ok": True, "username": username})
    secure_cookie = os.getenv("JOBLOCK_PUBLIC_URL", "").lower().startswith("https://")
    resp.set_cookie("fabra_admin", _admin_session_sign(username, expires), max_age=12*3600, httponly=True, secure=secure_cookie, samesite="lax", path="/portal")
    return resp

@app.post("/api/admin/logout")
def admin_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("fabra_admin", path="/portal")
    return resp

@app.get("/api/admin/session")
def admin_session(req: Request):
    return JSONResponse({"ok": _admin_ok(req), "username": C.ADMIN_USERNAME if _admin_ok(req) else None})


# Fabra V1.5 — intentionally simple visual backlog.
# It is admin-only and stores a page URL, a short comment and an optional pasted screenshot.
BACKLOG_DIR = C.DATA_DIR / "backlog"
BACKLOG_DIR.mkdir(parents=True, exist_ok=True)
BACKLOG_MODEL_FILE = BACKLOG_DIR / "model.json"
BACKLOG_TRIGGER_FILE = BACKLOG_DIR / "trigger"

@app.post("/api/agent-feedback")
async def agent_feedback(req: Request):
    """Persist a user-reported agent bug into the admin backlog."""
    u=_user(req)
    if not u:return JSONResponse({"ok":False,"error":"auth required"},401)
    import uuid as _uuid
    b=await req.json(); slug=str(b.get('agent_slug') or '')[:96]; number=str(b.get('order_number') or '')[:64]
    comment=str(b.get('comment') or '').strip()
    raw=str(b.get('raw_log') or '')
    if not comment:return JSONResponse({"ok":False,"error":"Describe the issue"},400)
    if len(comment)>4000:comment=comment[:4000]
    if len(raw)>20000:raw=raw[-20000:]
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT user_id,job FROM orders WHERE number=%s LIMIT 1",(number,)); row=cur.fetchone()
            if not row or str(row.get('user_id') or '')!=str(u.get('user_id') or ''):return JSONResponse({"ok":False,"error":"order access denied"},403)
            item_id='BUG-'+_uuid.uuid4().hex[:12]
            full=(comment+'\n\n--- RAW LOG ---\n'+raw).strip()
            title=f"Баг агента {slug}"+(f" · {number}" if number else '')
            cur.execute("INSERT INTO admin_backlog(item_id,status,url,page_title,comment,screenshot_name,viewport,user_agent) VALUES(%s,'new',%s,%s,%s,'','',%s)",(item_id,str(b.get('page_url') or '')[:1000],title,full,str(req.headers.get('user-agent') or '')[:500]))
        c.commit()
    finally:c.close()
    try:BACKLOG_TRIGGER_FILE.touch()
    except Exception:pass
    return JSONResponse({"ok":True,"item_id":item_id,"status":"new"})

def _backlog_model_read():
    try:
        x = json.loads(BACKLOG_MODEL_FILE.read_text(encoding="utf-8"))
        m = str(x.get("model") or "").strip()
        if m:
            return m
    except Exception:
        pass
    return str(os.getenv("FABRA_MODEL") or C.DEFAULT_MODEL).strip()

@app.get("/api/admin/backlog/model")
def admin_backlog_model_get(req: Request):
    if not _admin_ok(req):
        return JSONResponse({"ok": False, "error": "admin auth required"}, 401)
    return JSONResponse({"ok": True, "model": _backlog_model_read(), "source": "file" if BACKLOG_MODEL_FILE.exists() else "env"})

@app.put("/api/admin/backlog/model")
async def admin_backlog_model_put(req: Request):
    if not _admin_ok(req):
        return JSONResponse({"ok": False, "error": "admin auth required"}, 401)
    body = await req.json()
    model = str(body.get("model") or "").strip()[:200]
    if not model or "/" not in model or ":batch" in model.lower() or any(c.isspace() for c in model):
        return JSONResponse({"ok": False, "error": "Provide a valid OpenRouter model ID"}, 400)
    BACKLOG_MODEL_FILE.write_text(json.dumps({"model": model}, ensure_ascii=False), encoding="utf-8")
    return JSONResponse({"ok": True, "model": model})


@app.post("/api/admin/backlog")
async def admin_backlog_create(req: Request, url: str = Form(""), comment: str = Form(""),
                               title: str = Form(""), viewport: str = Form(""),
                               screenshot: UploadFile | None = File(None)):
    if not _admin_ok(req):
        return JSONResponse({"ok": False, "error": "admin auth required"}, 401)
    import secrets, re
    url = str(url or "").strip()[:1500]
    comment = str(comment or "").strip()[:10000]
    if not comment:
        return JSONResponse({"ok": False, "error": "A comment is required"}, 400)
    item_id = "fix_" + secrets.token_hex(8)
    image_name = ""
    if screenshot and screenshot.filename:
        ext = Path(screenshot.filename).suffix.lower()
        if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
            ext = ".png"
        image_name = item_id + ext
        data = await screenshot.read()
        if len(data) > 12 * 1024 * 1024:
            return JSONResponse({"ok": False, "error": "Screenshot exceeds 12 MB"}, 413)
        (BACKLOG_DIR / image_name).write_bytes(data)
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("INSERT INTO admin_backlog(item_id,status,url,page_title,comment,screenshot_name,viewport,user_agent) VALUES(%s,'new',%s,%s,%s,%s,%s,%s)",
                        (item_id, url, str(title or '')[:500], comment, image_name, str(viewport or '')[:80], str(req.headers.get('user-agent') or '')[:500]))
    finally:
        c.close()
    try:
        BACKLOG_TRIGGER_FILE.touch()
    except Exception:
        pass
    return JSONResponse({"ok": True, "item_id": item_id})

@app.get("/api/admin/backlog")
def admin_backlog_list(req: Request, status: str = "", limit: int = 300):
    if not _admin_ok(req):
        return JSONResponse({"ok": False, "error": "admin auth required"}, 401)
    limit = max(1, min(int(limit or 300), 1000))
    c = db()
    try:
        with c.cursor() as cur:
            if status:
                cur.execute("SELECT * FROM admin_backlog WHERE status=%s ORDER BY id DESC LIMIT %s", (status, limit))
            else:
                cur.execute("SELECT * FROM admin_backlog ORDER BY id DESC LIMIT %s", (limit,))
            rows = cur.fetchall()
    finally:
        c.close()
    totals={'tok_in':0,'tok_out':0,'tok_cache_read':0,'tok_cache_write':0,'cost_usd':0.0,'cost_rub':0.0,'duration_sec':0,'call_count':0}
    import decimal
    for row in rows:
        row['screenshot_url'] = (f"/portal/api/admin/backlog/{row['item_id']}/image" if row.get('screenshot_name') else '')
        for _k in ('created','updated'):
            if hasattr(row.get(_k),'isoformat'):
                row[_k] = row[_k].isoformat(timespec='seconds')
        for _k in ('tok_in','tok_out','tok_cache_read','tok_cache_write'):
            row[_k]=int(row.get(_k) or 0); totals[_k]+=row[_k]
        for _k in ('cost_usd','cost_rub'):
            row[_k]=float(row.get(_k) or 0); totals[_k]+=row[_k]
        for _k in ('duration_sec','call_count'):
            row[_k]=int(row.get(_k) or 0); totals[_k]+=row[_k]
        if isinstance(row.get('cost_usd'),decimal.Decimal): row['cost_usd']=float(row['cost_usd'])
        if isinstance(row.get('cost_rub'),decimal.Decimal): row['cost_rub']=float(row['cost_rub'])
    return JSONResponse({"ok": True, "items": rows, "totals": totals})

@app.patch("/api/admin/backlog/{item_id}")
async def admin_backlog_update(item_id: str, req: Request):
    if not _admin_ok(req):
        return JSONResponse({"ok": False, "error": "admin auth required"}, 401)
    body = await req.json()
    status = str(body.get('status') or '').strip().lower()
    if status not in {'new', 'done'}:
        return JSONResponse({"ok": False, "error": "bad status"}, 400)
    vals=[status]
    sets=['status=%s']
    for k in ('model','tok_in','tok_out','tok_cache_read','tok_cache_write','cost_usd','cost_rub','duration_sec','call_count'):
        if k in body:
            sets.append(k+'=%s'); vals.append(body[k])
    vals.append(item_id)
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("UPDATE admin_backlog SET "+','.join(sets)+", updated=NOW() WHERE item_id=%s", tuple(vals))
    finally:
        c.close()
    return JSONResponse({"ok": True})

@app.post("/api/admin/backlog/{item_id}/usage")
async def admin_backlog_usage(item_id: str, req: Request):
    if not _admin_ok(req): return JSONResponse({"ok": False, "error": "admin auth required"}, 401)
    b=await req.json()
    model=str(b.get('model') or '').strip()[:128]
    tok_in=float(b.get('tok_in') or 0); tok_out=float(b.get('tok_out') or 0)
    cache_r=float(b.get('tok_cache_read') or 0); cache_w=float(b.get('tok_cache_write') or 0)
    cost_usd=float(b.get('cost_usd') or 0)
    if not cost_usd:
        try:
            import engine as _E
            pin,pout=_E.cached_rates(model or C.DEFAULT_MODEL)
            cost_usd=cache_w/1_000_000*pin + (tok_in+cache_r)/1_000_000*pin + tok_out/1_000_000*pout
        except Exception: cost_usd=0.0
    cost_rub=float(b.get('cost_rub') or cost_usd*C.RUB_PER_USD)
    duration_sec=int(b.get('duration_sec') or 0); call_count=int(b.get('call_count') or 0)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("UPDATE admin_backlog SET model=%s,tok_in=%s,tok_out=%s,tok_cache_read=%s,tok_cache_write=%s,cost_usd=%s,cost_rub=%s,duration_sec=%s,call_count=%s,updated=NOW() WHERE item_id=%s",(model,tok_in,tok_out,cache_r,cache_w,cost_usd,cost_rub,duration_sec,call_count,item_id))
    finally: c.close()
    return JSONResponse({"ok": True, "item_id": item_id, "model": model, "tok_in": tok_in, "tok_out": tok_out, "tok_cache_read": cache_r, "tok_cache_write": cache_w, "cost_usd": cost_usd, "cost_rub": cost_rub, "duration_sec": duration_sec, "call_count": call_count})

@app.get("/api/admin/backlog/{item_id}/image")
def admin_backlog_image(item_id: str, req: Request):
    if not _admin_ok(req):
        return JSONResponse({"ok": False, "error": "admin auth required"}, 401)
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT screenshot_name FROM admin_backlog WHERE item_id=%s", (item_id,))
            row = cur.fetchone()
    finally:
        c.close()
    if not row or not row.get('screenshot_name'):
        return JSONResponse({"ok": False, "error": "not found"}, 404)
    p = BACKLOG_DIR / Path(row['screenshot_name']).name
    if not p.exists():
        return JSONResponse({"ok": False, "error": "not found"}, 404)
    return FileResponse(str(p))


def _brain_dir(slug: str) -> Path:
    import re
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", slug)
    if not safe or safe != slug:
        raise ValueError("bad slug")
    return C.AGENTS_DIR / safe


@app.get("/api/admin/agent/{slug}/brains")
def admin_get_brains(slug: str, req: Request):
    if not _admin_ok(req):
        return JSONResponse({"ok": False, "error": "admin auth required"}, 401)
    try:
        d = _brain_dir(slug)
    except ValueError:
        return JSONResponse({"ok": False, "error": "bad slug"}, 400)
    return JSONResponse({
        "ok": True, "slug": slug,
        "agent_md": (d / "AGENT.md").read_text(encoding="utf-8") if (d / "AGENT.md").exists() else "",
        "pipeline_yaml": (d / "pipeline.yaml").read_text(encoding="utf-8") if (d / "pipeline.yaml").exists() else "",
        "io_yaml": (d / "io.yaml").read_text(encoding="utf-8") if (d / "io.yaml").exists() else "",
        "agent_yaml": (d / "agent.yaml").read_text(encoding="utf-8") if (d / "agent.yaml").exists() else "",
    })


@app.put("/api/admin/agent/{slug}/brains")
async def admin_put_brains(slug: str, req: Request):
    if not _admin_ok(req):
        return JSONResponse({"ok": False, "error": "admin auth required"}, 401)
    try:
        d = _brain_dir(slug)
    except ValueError:
        return JSONResponse({"ok": False, "error": "bad slug"}, 400)
    body = await req.json()
    agent_md = str(body.get("agent_md") or "").strip()
    pipeline_yaml = str(body.get("pipeline_yaml") or "").strip()
    io_yaml = str(body.get("io_yaml") or "").strip()
    if not agent_md or not pipeline_yaml or not io_yaml:
        return JSONResponse({"ok": False, "error": "all brain files are required"}, 400)
    try:
        import yaml
        pl = yaml.safe_load(pipeline_yaml)
        io = yaml.safe_load(io_yaml)
        if not isinstance(pl, dict) or not isinstance(pl.get("steps"), list) or not pl.get("steps"):
            raise ValueError("pipeline.yaml: steps must be a non-empty list")
        if not isinstance(io, dict) or not isinstance(io.get("inputs"), list):
            raise ValueError("io.yaml: inputs must be a list")
        # New packages use agent.yaml as source of truth. Keep it synchronized.
        ap = d / "agent.yaml"
        agent_yaml = str(body.get("agent_yaml") or "").strip()
        if ap.exists() or agent_yaml:
            import agent_factory as AF
            pkg = yaml.safe_load(agent_yaml) if agent_yaml else yaml.safe_load(ap.read_text(encoding="utf-8"))
            pkg["brain"] = agent_md
            pkg["io"] = io
            pkg["pipeline"] = pl.get("steps") or []
            pkg = AF.validate_package(pkg)
            agent_yaml = yaml.safe_dump(pkg, allow_unicode=True, sort_keys=False)
    except Exception as ex:
        return JSONResponse({"ok": False, "error": str(ex)}, 400)
    d.mkdir(parents=True, exist_ok=True)
    files = {"AGENT.md": agent_md + "\n", "pipeline.yaml": pipeline_yaml + "\n", "io.yaml": io_yaml + "\n"}
    if agent_yaml:
        files["agent.yaml"] = agent_yaml.rstrip() + "\n"
    for name, text in files.items():
        target = d / name; staging = d / (name + ".tmp")
        staging.write_text(text, encoding="utf-8"); staging.replace(target)
    return JSONResponse({"ok": True, "slug": slug, "saved": list(files)})


@app.get("/api/admin/agents")
def admin_agents(req: Request):
    if not _admin_ok(req):
        return JSONResponse({"ok": False, "error": "admin auth required"}, 401)
    import engine as E
    rows = []
    for a in E.list_agents():
        pkg = None
        try:
            import agent_factory as AF
            pkg = AF.load_package(a["slug"])
        except Exception:
            pass
        rows.append({"slug": a["slug"], "title": a.get("title"), "cat": a.get("cat"),
                     "status": a.get("status"), "price": float(a.get("price") or 0),
                     "unit": a.get("unit"), "dsl": bool(pkg),
                     "description": ((pkg or {}).get("product") or {}).get("description", "")})
    return JSONResponse({"ok": True, "agents": rows})


@app.get("/api/admin/agent/{slug}/package")
def admin_agent_package(slug: str, req: Request):
    if not _admin_ok(req):
        return JSONResponse({"ok": False, "error": "admin auth required"}, 401)
    try:
        import agent_factory as AF
        pkg = AF.load_package(slug)
        return JSONResponse({"ok": True, "package": pkg, "estimate": AF.estimate(pkg)})
    except FileNotFoundError:
        return JSONResponse({"ok": False, "error": "agent has no v1 DSL package"}, 404)
    except Exception as ex:
        return JSONResponse({"ok": False, "error": str(ex)}, 400)


@app.post("/api/admin/agent-factory/generate")
async def admin_factory_generate(req: Request):
    if not _admin_ok(req):
        return JSONResponse({"ok": False, "error": "admin auth required"}, 401)
    body = await req.json()
    try:
        import agent_factory as AF
        result = AF.generate(str(body.get("brief") or ""), body.get("model") or None)
        return JSONResponse({"ok": True, **result})
    except Exception as ex:
        return JSONResponse({"ok": False, "error": str(ex)}, 400)


@app.post("/api/admin/agent-factory/validate")
async def admin_factory_validate(req: Request):
    if not _admin_ok(req):
        return JSONResponse({"ok": False, "error": "admin auth required"}, 401)
    body = await req.json()
    try:
        import agent_factory as AF
        pkg = AF.validate_package(body.get("package") or {})
        return JSONResponse({"ok": True, "package": pkg, "estimate": AF.estimate(pkg)})
    except Exception as ex:
        return JSONResponse({"ok": False, "error": str(ex)}, 400)


@app.post("/api/admin/agent-factory/publish")
async def admin_factory_publish(req: Request):
    if not _admin_ok(req):
        return JSONResponse({"ok": False, "error": "admin auth required"}, 401)
    body = await req.json()
    try:
        import agent_factory as AF
        out = AF.publish(body.get("package") or {}, bool(body.get("overwrite")))
        return JSONResponse({"ok": True, **out})
    except FileExistsError as ex:
        return JSONResponse({"ok": False, "error": str(ex), "conflict": True}, 409)
    except Exception as ex:
        return JSONResponse({"ok": False, "error": str(ex)}, 400)


@app.get("/api/admin/models")
def admin_models(req: Request, refresh: int = 0):
    if not _admin_ok(req):
        return JSONResponse({"ok": False, "error": "admin auth required"}, 401)
    try:
        import agent_factory as AF
        models = AF.get_models(bool(refresh))
        models = sorted(models, key=lambda m: (m.get("prompt_per_m", 999999) + m.get("completion_per_m", 999999), m.get("id", "")))
        return JSONResponse({"ok": True, "models": models[:250]})
    except Exception as ex:
        return JSONResponse({"ok": False, "error": str(ex)}, 502)


@app.get("/api/agent-model/{slug}")
def agent_model(slug: str):
    """Реальная модель, которой будет писать агент (из его пайплайна/дефолта).
    Отдаём сразу при загрузке страницы — не ждём заказ."""
    import engine as E
    ag = E.find_agent(slug)
    if not ag:
        return JSONResponse({"ok": False, "error": "no agent"}, 404)
    m = None
    pl = ag.get('pipeline')
    if isinstance(pl, list) and pl:
        m = pl[0].get('model')
    if not m:
        m = ag.get('model') or 'deepseek/deepseek-v4-flash-0731'
    prov, real, intended = E.route_model(m)
    return JSONResponse({"ok": True, "slug": slug, "model": real,
                         "pretty": real.replace('openrouter/', '').replace('deepseek/deepseek-v4-flash', 'deepseek-v4-flash')})


@app.get("/api/agent/{slug}/public")
def agent_public(slug: str):
    import engine as E
    ag = E.find_agent(slug)
    if not ag or ag.get("status") != "live":
        return JSONResponse({"ok": False, "error": "agent unavailable"}, 404)
    pkg = ag.get("package") or {}
    product = pkg.get("product") or {}
    return JSONResponse({"ok": True, "slug": slug, "title": ag.get("title") or slug,
                         "category": ag.get("cat") or "", "description": product.get("description") or "",
                         "price_rub": float(product.get("price_rub") or ag.get("price") or 0),
                         "unit": product.get("unit") or ag.get("unit") or "job"})


@app.get('/api/agents')
def agents():
    """Агенты с уровнем стабильности — для панели прогресса."""
    import stability as S, decimal
    c = db()
    with c.cursor() as cur:
        cur.execute("""SELECT code,slug,cat,status,price,run_count,orders_ok,orders_fail,
                              orders_need,stability FROM agents ORDER BY cat,id""")
        rows = cur.fetchall()
    c.close()
    out = []
    for r in rows:
        d = dict(r)
        for k, v in list(d.items()):
            if isinstance(v, (datetime.datetime, datetime.date)):
                d[k] = v.isoformat(timespec='seconds')
            elif isinstance(v, decimal.Decimal):
                d[k] = float(v)
        d['level'] = S.level_from_stats(d)
        out.append(d)
    return JSONResponse({'ok': True, 'count': len(out), 'agents': out})


# ── Переписка клиент<->агент по заказу ─────────────────────────────────────
# Хранится в works/<number>/conversation.jsonl (append-only). Возобновление:
# клиент вернулся в order 321 -> читаем этот файл + state.json, агент получает
# полный контекст и продолжает с того же шага. Мозги агента не трогаем.

def _conv_path(number: str) -> Path:
    from engine import order_conv
    return order_conv(number)


def _load_conv(number: str):
    p = _conv_path(number)
    msgs = []
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                msgs.append(json.loads(line))
            except Exception:
                pass
    return msgs


@app.post("/api/order/{number}/wake")
async def order_wake(number: str, req: Request):
    """Wake a waiting order now; do not wait for worker polling."""
    if not _order_access(req,number):return _access_error()
    c = db()
    changed = 0
    try:
        with c.cursor() as cur:
            cur.execute("UPDATE orders SET status='starting' WHERE number=%s "
                        "AND status IN ('needinfo','blocked','failed','new','queued')", (number,))
            changed = cur.rowcount
    finally:
        c.close()
    if changed:
        try:
            from engine import order_dir
            d = order_dir(number)
            sp = d / 'state.json'
            if sp.exists():
                sd = json.loads(sp.read_text(encoding='utf-8'))
                sd['status'] = 'new'
                for _k in ('need_missing','clarify_question','clarify_style',
                           'clarify_options','clarify_sent','clarify_sent_at','error'):
                    sd.pop(_k, None)
                sp.write_text(json.dumps(sd, ensure_ascii=False, indent=2), encoding='utf-8')
            import runner as _R
            _a.create_task(_a.to_thread(_R.run_order, number))
        except Exception as ex:
            print('order wake failed:', ex, flush=True)
    return JSONResponse({"ok": True, "number": number, "woken": bool(changed)})


@app.get("/api/order/{number}")
def order_status(number: str, req: Request):
    """Живое состояние заказа для чата: статус, прогресс, сообщения,
    текст, входные данные. UI шлёт это раз в 2-3с после отправки заказа."""
    if not _order_access(req,number):return _access_error()
    from pathlib import Path
    import re
    # где результат лежит — папка works/<number>/
    works = C.WORKS_DIR
    safe = re.sub(r"[^0-9A-Za-z\-_.]", "", number)
    d = works / safe

    # сообщения из conversation.jsonl
    msgs = []
    conv = d / "conversation.jsonl"
    if conv.exists():
        for ln in conv.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            try:
                msgs.append(json.loads(ln))
            except Exception:
                pass

    # статус из БД (кто-то мог не создать папку)
    status = ""
    c = db()
    with c.cursor() as cur:
        cur.execute("SELECT status,job,amount,payload FROM orders WHERE number=%s", (number,))
        row = cur.fetchone()
        order_job = (row or {}).get("job", "")
        order_amount = (row or {}).get("amount")
        if row:
            status = row["status"]
    c.close()
    package_total=1
    try:
        payload=json.loads((row or {}).get('payload') or '{}')
        package_total=max(1,min(50,int(payload.get('quantity') or 1)))
    except Exception: pass
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT COUNT(*) n FROM artifacts WHERE order_number=%s",(number,))
            package_used=min(package_total,int((cur.fetchone() or {}).get('n') or 0))
    finally:c.close()
    package_remaining=max(0,package_total-package_used)

    # результат: последний текст из out/ (финальный шаг), если done
    result = ""
    if status in ("done", "paid") and d.exists():
        out = d / "out"
        if out.exists():
            files = list(out.glob("step-*.txt")) + list(out.glob("followup-*.txt"))
            files = sorted(files, key=lambda p: p.stat().st_mtime)
            if files:
                result = files[-1].read_text(encoding="utf-8", errors="replace")

    # продвижение из state.json
    progress = 0
    step = 0
    steps = 0
    live = {}
    runtime_dagi_info = {}
    st = d / "state.json"
    clarify = None
    if st.exists():
        try:
            sd = json.loads(st.read_text(encoding="utf-8"))
            progress = sd.get("progress", 0)
            step = sd.get("step", 0)
            steps = sd.get("steps", 0)
            live = sd.get("live") or {}
            runtime_dagi_info = sd.get("runtime_dagi") or {}
            if sd.get("clarify_question"):
                clarify = {"question": sd.get("clarify_question"),
                           "options": sd.get("clarify_options") or []}
        except Exception:
            pass

    # ── живой счётчик: токены, стоимость ₽, время, модель, шаги ──
    tok_in = tok_out = 0
    cost_rub = 0.0
    model_used = ""
    models_seen = set()
    usage_rows = []
    cache_read_tokens = cache_write_tokens = 0
    cache_usage_available = False
    elapsed_seconds = 0.0
    tool_provider_usd = 0.0
    reported_model_costs = 0
    missing_model_cost = False
    started = None
    logf = d / "log.jsonl" if d.exists() else None
    if logf and logf.exists():
        for ln in logf.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            try:
                e = json.loads(ln)
            except Exception:
                continue
            if e.get("type") == "step" and e.get("model"):
                model_used = e.get("model", model_used) or model_used
                models_seen.add(str(e.get("model")))
            tok_in += int(e.get("tok_in") or 0)
            tok_out += int(e.get("tok_out") or 0)
            cost_usd = e.get("cost_usd") or 0
            try:
                cost_rub += float(cost_usd)
            except Exception:
                pass
            tool_result = e.get("result") if isinstance(e.get("result"), dict) else e.get("response") if isinstance(e.get("response"), dict) else {}
            try:
                tool_provider_usd += max(0.0, float(tool_result.get("provider_cost_usd") or e.get("provider_cost_usd") or 0))
            except Exception:
                pass
            if int(e.get("tok_in") or 0) or int(e.get("tok_out") or 0):
                usage_rows.append({"model": e.get("model") or model_used, "tok_in": int(e.get("tok_in") or 0), "tok_out": int(e.get("tok_out") or 0)})
                if e.get("cost_usd") is not None and e.get("cost_basis") == "provider-reported":
                    reported_model_costs += 1
                else:
                    missing_model_cost = True
            if any(key in e for key in ("cache_read_tokens", "cached_tokens", "cache_write_tokens")):
                cache_usage_available = True
                try:
                    cache_read_tokens += max(0, int(e.get("cache_read_tokens") or e.get("cached_tokens") or 0))
                    cache_write_tokens += max(0, int(e.get("cache_write_tokens") or 0))
                except (TypeError, ValueError):
                    pass
            try:
                elapsed_seconds += max(0.0, float(e.get("duration_seconds") or 0))
            except (TypeError, ValueError):
                pass
            if started is None and e.get("status") == "running":
                started = e.get("ts")
    # Current in-flight call is streamed. Its numbers are estimates until the
    # provider returns exact usage; then runner writes exact values to log.jsonl
    # and clears state.live, so we never permanently bill estimates.
    live_in = int(live.get("tok_in") or 0)
    live_out = int(live.get("tok_out") or 0)
    live_usd = float(live.get("cost_usd") or 0)
    if live_in or live_out:
        if live.get("cost_usd") is not None and live.get("cost_basis") == "provider-reported":
            reported_model_costs += 1
        else:
            missing_model_cost = True
    if live.get("model"):
        model_used = live.get("model")
        models_seen.add(str(live.get("model")))
    current_started_at = runtime_dagi_info.get("current_started_at")
    if current_started_at and started is None:
        started = str(current_started_at)
    if current_started_at and status in ("queued", "running"):
        try:
            current_start = datetime.datetime.fromisoformat(str(current_started_at).replace("Z", "+00:00"))
            if current_start.tzinfo is None:
                current_start = current_start.replace(tzinfo=datetime.timezone.utc)
            elapsed_seconds += max(0.0, (datetime.datetime.now(datetime.timezone.utc) - current_start).total_seconds())
        except Exception:
            pass

    activities = []
    if logf and logf.exists():
        for ln in logf.read_text(encoding="utf-8").splitlines()[-80:]:
            try:
                e = json.loads(ln)
            except Exception:
                continue
            if e.get("type") == "activity" and e.get("text"):
                activities.append({"ts": e.get("ts"), "text": e.get("text"),
                                   "phase": e.get("phase"), "progress": e.get("progress")})
    activities = activities[-6:]

    tokens_total = tok_in + tok_out + live_in + live_out
    models_list = sorted(models_seen)
    cache_tokens_total = (cache_read_tokens + cache_write_tokens) if cache_usage_available else None
    tok_in_uncached = max(0, tok_in + live_in - cache_read_tokens) if cache_usage_available else tok_in + live_in
    # Keep retail (customer charge) separate from provider COGS estimate.
    provider_rub = 0.0
    try:
        import pricing as P
        pr = P.order_totals(order_job if 'order_job' in locals() else '', usage_rows, live, tool_provider_usd)
        provider_rub = pr['provider_rub']
        # A paid product has an explicit Fabra retail price. Provider COGS
        # must never replace it in the customer meter (e.g. $0.70 image edit
        # must not become 160 ₽ when the product price is 6 ₽).
        if order_amount is not None and float(order_amount) > 0:
            rub = round(float(order_amount), 2); margin_rub = round(rub-provider_rub, 2)
        else:
            rub = pr['retail_rub']; margin_rub = pr['margin_rub']
    except Exception:
        rub = round((cost_rub + live_usd) * C.RUB_PER_USD, 2); provider_rub = rub; margin_rub = 0.0
    actual_cost_available = not missing_model_cost and (reported_model_costs > 0 or tool_provider_usd > 0)
    actual_provider_cost_rub = round((cost_rub + live_usd + tool_provider_usd) * C.RUB_PER_USD, 4)

    # Lightweight ETA from observed progress. It intentionally stays approximate.
    eta_seconds = None
    if started and 0 < float(progress or 0) < 100:
        try:
            dt = datetime.datetime.fromisoformat(started)
            elapsed_s = max(0.1, (datetime.datetime.now().astimezone() - dt).total_seconds())
            eta_seconds = max(0, int(elapsed_s * (100 - float(progress)) / float(progress)))
        except Exception:
            eta_seconds = None

    return JSONResponse({"ok": True, "number": number, "status": status,
                         "progress": progress, "step": step, "steps": steps,
                         "messages": msgs, "result": result,
                         "spent_rub": rub, "retail_rub": rub,
                         "provider_rub_estimate": round(float(provider_rub), 4),
                         "provider_cost_actual_rub": actual_provider_cost_rub if actual_cost_available else None,
                         "usage_basis": "provider-reported" if actual_cost_available else "model-rate-estimate",
                         "tokens": tokens_total,
                         "tok_in": tok_in + live_in, "tok_in_uncached": tok_in_uncached,
                         "cache_tokens": cache_tokens_total, "cache_read_tokens": cache_read_tokens if cache_usage_available else None,
                         "cache_write_tokens": cache_write_tokens if cache_usage_available else None,
                         "tok_out": tok_out + live_out,
                         "models": models_list, "model": model_used, "started": started,
                         "elapsed_seconds": round(elapsed_seconds, 1) if elapsed_seconds > 0 else None,
                         "live": bool(live), "activities": activities,
                         "eta_seconds": eta_seconds, "clarify": clarify, "package": {"total": package_total, "used": package_used, "remaining": package_remaining}})


@app.get("/api/chat/{number}")
def chat_history(number: str, req: Request):
    """История переписки по заказу (context to resume)."""
    if not _order_access(req,number):return _access_error()
    return JSONResponse({"ok": True, "number": number, "messages": _load_conv(number)})


@app.post("/api/chat/{number}")
async def chat_send(number: str, req: Request):
    """Сообщение от заказчика. Пишем в conversation.jsonl; если заказ в
    needinfo/blocked/failed — возвращаем его в new, воркер подхватит."""
    if not _order_access(req,number):return _access_error()
    b = await req.json()
    text = (b.get("message") or b.get("text") or "").strip()
    sender = b.get("sender") or "client"
    if not text:
        return JSONResponse({"ok": False, "error": "message is empty"}, 400)
    p = _conv_path(number)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now(), "sender": sender, "text": text}, ensure_ascii=False) + chr(10))
    should_wake = False
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT status FROM orders WHERE number=%s", (number,))
            row = cur.fetchone() or {}
            if (row.get('status') or '') in ('needinfo','blocked','failed','new','queued'):
                should_wake = True
                cur.execute("UPDATE orders SET status='starting' WHERE number=%s", (number,))
    finally:
        c.close()

    # Clear only the waiting flags. Never reset step/history/progress: the reply
    # continues the same job and must not restart the pipeline from step zero.
    from engine import order_dir
    d = order_dir(number)
    stp = d / "state.json"
    if stp.exists() and should_wake:
        try:
            sd = json.loads(stp.read_text(encoding="utf-8"))
            sd["status"] = "new"
            for _k in ('need_missing','clarify_question','clarify_style',
                       'clarify_options','clarify_sent','clarify_sent_at','error'):
                sd.pop(_k, None)
            stp.write_text(json.dumps(sd, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    if should_wake:
        try:
            import runner as _R
            _a.create_task(_a.to_thread(_R.run_order, number))
        except Exception as ex:
            print('chat wake failed:', ex, flush=True)
    return JSONResponse({"ok": True, "number": number, "messages": _load_conv(number)})



DASH = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>JobLock · Портал</title><style>
:root{--bg:#0B0E13;--p:#141922;--p2:#1A2029;--l:#252D39;--ink:#E9EDF2;--dim:#98A3B3;
--acc:#3DDC97;--hot:#FF6B4A;--warn:#FFB020;--blu:#4A9DFF}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui}
header{position:sticky;top:0;background:var(--p);border-bottom:1px solid var(--l);padding:14px 20px}
h1{font-size:17px;margin:0}
.wrap{display:flex;align-items:center;gap:14px;flex-wrap:wrap}
.pill{background:var(--p2);border:1px solid var(--l);color:var(--dim);border-radius:99px;padding:5px 12px;font-size:13px}
form.nf{display:flex;gap:8px;align-items:center}
input{padding:9px 12px;border-radius:9px;border:1px solid var(--l);background:var(--p2);color:var(--ink);font:inherit;min-width:320px}
select{padding:9px;border-radius:9px;border:1px solid var(--l);background:var(--p2);color:var(--ink)}
button{border:0;border-radius:9px;background:var(--acc);color:#04220F;font-weight:700;padding:9px 16px;cursor:pointer}
.board{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:16px;padding:18px}
.col{background:var(--p);border:1px solid var(--l);border-radius:12px;display:flex;flex-direction:column}
.col h2{font-size:13px;text-transform:uppercase;color:var(--dim);margin:0;padding:9px 12px;
background:var(--p2);border-radius:12px 12px 0 0;display:flex;justify-content:space-between;align-items:center}
.col h2 .n{background:#0000;color:var(--acc);font-weight:800}
.card{background:var(--p2);border:1px solid var(--l);border-radius:10px;margin:7px;padding:10px 11px;position:relative}
.card .t{font-size:13.5px;font-weight:600;line-height:1.25}
.card .m{display:flex;gap:6px;margin-top:7px;font-size:11.5px;color:var(--dim)}
.bar{height:6px;border-radius:3px;background:#2A3240;overflow:hidden;margin-top:8px}
.bar i{display:block;height:100%;width:0;background:var(--acc)}
.card.doing{border-color:var(--blu)}
.card.done{opacity:.75;border-color:var(--acc)}
.card.failed{border-color:var(--hot)}
.card.blocked{border-color:var(--warn)}
.card .ph{border:0;border-radius:7px;background:var(--l);color:var(--dim);padding:7px 11px;font-size:11.5px}
.tag{background:var(--l);color:var(--dim);border-radius:99px;padding:1px 8px;font-size:10.5px}
.cat{color:var(--blu)}
.ag{margin:22px 0 6px;padding:0 20px}
.ag h3{font-size:14px;text-transform:uppercase;color:var(--dim);margin:4px 0 10px}
.agrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:10px}
.acard{background:var(--p2);border:1px solid var(--l);border-radius:10px;padding:9px 11px}
.acard .an{font-size:12.5px;font-weight:600}
.acard .al{font-size:10.5px;color:var(--dim);margin-left:6px}
.acard .ascore{height:6px;border-radius:3px;background:#2A3240;margin-top:7px}
.acard .ascore i{display:block;height:100%;width:0;background:var(--acc)}
.acard .am{font-size:10.5px;color:var(--dim);margin-top:3px}
.lv-probe{color:var(--warn)}.lv-learning{color:var(--hot)}.lv-stable{color:var(--acc)}
@media(max-width:900px){.board{grid-template-columns:1fr}}
</style></head><body>
<header><div class="wrap">
  <h1>JobLock · Портал</h1>
  <span class="pill" id="clock"></span>
  <span class="pill" id="tot">задач: —</span>
  <form class="nf" id="nf">
    <input id="nt" placeholder="Новая задача… (Enter)" autocomplete="off">
    <select id="ns"><option value="todo">todo</option><option value="doing">doing</option>
      <option value="done">done</option><option value="blocked">blocked</option></select>
    <button type="submit">＋</button>
  </form>
</div></header>
<div class="board" id="board"></div>
<div class="ag" id="agents"></div>
<script>
const COLS=[["todo","задачи"],["doing","в работе"],["blocked","ждёт"],["done","готово"],["failed","сбой"]];
const ST=Object.fromEntries(COLS.map(c=>[c[0],c[1]]));
async function j(u,o){const r=await fetch(u,{headers:{'Content-Type':'application/json'},
  ...(o?{method:o.m,body:JSON.stringify(o.b)}:{})});return r.json()}
function card(t){const p=t.progress||0;return `<div class="card ${t.status}">
 <div class="t">${esc(t.title)}</div>
 ${t.agent_slug?`<div class="m"><span class="cat">${esc(t.agent_slug)}</span>${t.order_number?`<span>#${esc(t.order_number)}</span>`:''}</div>`:''}
 ${t.note?`<div class="m">${esc(t.note)}</div>`:''}
 <div class="bar"><i style="width:${p}%"></i></div>
 <div class="m">${p}%</div>
 <select class="ph" onchange="setStat(${t.id},this.value)">
   ${Object.entries(ST).map(([k,v])=>`<option value="${k}" ${t.status===k?'selected':''}>${v}</option>`).join('')}
 </select>
 <button style="background:var(--l);color:var(--dim)" onclick="del(${t.id})">✕</button>
</div>`}
function esc(s){return (s||'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}
async function del(id){await j('/portal/api/tasks/'+id,{m:'DELETE',b:{}});load()}
async function setStat(id,st){await j('/portal/api/tasks/'+id,{m:'PATCH',b:{status:st}});load()}
async function load(){
 const d=await j('/portal/api/tasks');
 const ag=await j('/portal/api/agents');
 document.getElementById('tot').textContent='задач: '+(d.count||0);
 const by=COLS.map(([k])=>[k,d.tasks.filter(t=>t.status===k)]);
 document.getElementById('board').innerHTML=by.map(([k,list])=>`<div class="col">
   <h2>${ST[k]} <span class="n">${list.length}</span></h2>
   ${list.map(card).join('')}</div>`).join('');
 document.getElementById('agents').innerHTML='<h3>Агенты · стабильность</h3><div class="agrid">'+(ag.agents||[]).map(a=>`
  <div class="acard">
   <span class="an">${esc(a.slug)}</span>
   <span class="al lv-${a.level}">${a.level} · ${Math.round((a.stability||0)*100)}%</span>
   <div class="ascore"><i style="width:${Math.round((a.stability||0)*100)}%"></i></div>
   <div class="am">rc=${a.run_count} ✓${a.orders_ok} ✗${a.orders_fail} ?${a.orders_need}</div>
  </div>`).join('')+'</div>';
}
document.getElementById('nf').onsubmit=e=>{e.preventDefault();
  const t=document.getElementById('nt').value.trim();
  if(t){j('/portal/api/tasks',{title:t,status:document.getElementById('ns').value}).then(load)}
  document.getElementById('nt').value='';return false};
setInterval(()=>{document.getElementById('clock').textContent=new Date().toLocaleString('ru-RU')},1000);
load();setInterval(load,5000);
</script></body></html>"""

if __name__ == '__main__':
    C.WORKS_DIR.mkdir(parents=True, exist_ok=True)
    uvicorn.run(app, host='127.0.0.1', port=PORT, log_level='info')

# ── Native Chat staged uploads ----------------------------------------------
_STAGE_RATE={}
@app.post('/api/uploads/stage')
async def stage_upload(req: Request, file: UploadFile = File(...)):
    """Temporarily store a chat attachment before an order exists.

    Native Agent Chat can therefore show the user's image immediately and bind it
    to the workspace before the runner starts. Staged ids are random and are
    consumed on first order creation.
    """
    import re as _re, uuid as _uuid, time as _time
    ip=(req.headers.get('x-forwarded-for') or (req.client.host if req.client else 'unknown')).split(',')[0].strip()
    moment=_time.time(); recent=[x for x in _STAGE_RATE.get(ip,[]) if moment-x<3600]
    if len(recent)>=30:return JSONResponse({'ok':False,'error':'Upload limit for this hour reached'},429)
    content_type=str(file.content_type or '').lower()
    if content_type not in {'image/jpeg','image/png','image/webp','image/heic','image/heif'}:
        return JSONResponse({'ok':False,'error':'Before placing an order you can upload JPG, PNG, WEBP or HEIC'},400)
    root = C.DATA_DIR / 'staged_uploads'
    root.mkdir(parents=True, exist_ok=True)
    token = _uuid.uuid4().hex
    safe = _re.sub(r'[^0-9A-Za-zА-Яа-яЁё_.() -]', '_', str(file.filename or 'upload.bin'))[:180] or 'upload.bin'
    dst = root / (token + '__' + safe)
    total = 0
    with dst.open('wb') as fh:
        while True:
            chunk = await file.read(1024*1024)
            if not chunk: break
            total += len(chunk)
            if total > 20*1024*1024:
                fh.close(); dst.unlink(missing_ok=True)
                return JSONResponse({'ok':False,'error':'file too large (20 MB max)'},413)
            fh.write(chunk)
    _STAGE_RATE[ip]=recent+[moment]
    meta = {'id':token,'name':safe,'size_bytes':total,'mime':content_type,'created_at':moment}
    (root/(token+'.json')).write_text(json.dumps(meta,ensure_ascii=False),encoding='utf-8')
    return JSONResponse({'ok':True,'file':meta})


def _consume_staged_uploads(number: str, staged_ids) -> list[dict]:
    """Move staged uploads into an initialized workspace. Best-effort."""
    import re as _re, shutil as _shutil
    if not isinstance(staged_ids, list): return []
    try:
        import workspace_core as _W
        ws = _W.get_workspace(number)
        if not ws: return []
        out=[]; root=C.DATA_DIR/'staged_uploads'; dest=_W.workspace_dir(ws['workspace_id'])/'uploads'; dest.mkdir(parents=True,exist_ok=True)
        for token in staged_ids[:10]:
            token=_re.sub(r'[^0-9a-f]','',str(token).lower())[:64]
            if len(token)<16: continue
            meta_p=root/(token+'.json')
            if not meta_p.exists(): continue
            try: meta=json.loads(meta_p.read_text(encoding='utf-8'))
            except Exception: continue
            matches=list(root.glob(token+'__*'))
            if not matches: continue
            src=matches[0]; name=str(meta.get('name') or src.name.split('__',1)[-1])[:180]
            dst=dest/name
            if dst.exists(): dst=dest/(dst.stem+'-'+token[:6]+dst.suffix)
            _shutil.move(str(src),str(dst)); meta_p.unlink(missing_ok=True)
            item={'name':dst.name,'path':'uploads/'+dst.name,'size_bytes':int(meta.get('size_bytes') or dst.stat().st_size),'mime':meta.get('mime') or 'application/octet-stream'}
            out.append(item)
            try:_W.emit(number,'input.uploaded',f'Загружен файл: {dst.name}',item)
            except Exception: pass
        return out
    except Exception:
        return []

# ── Workspace Core v2 API ---------------------------------------------------
# Public catalog/manifests are shared across visitors; keep them warm, but
# invalidate immediately whenever an admin changes the public representation.
_PUBLIC_CACHE={}
_PUBLIC_CACHE_TTL=300
def _public_cached(key):
    import time as _time
    item=_PUBLIC_CACHE.get(key)
    if item and _time.monotonic()-item[0] < _PUBLIC_CACHE_TTL:
        return item[1]
    return None
def _public_store(key,value):
    import time as _time
    _PUBLIC_CACHE[key]=(_time.monotonic(),value)
    return value
def _invalidate_public_cache(slug=None):
    _PUBLIC_CACHE.pop('marketplace',None)
    if slug:
        _PUBLIC_CACHE.pop('manifest:'+slug,None)
    else:
        for key in tuple(_PUBLIC_CACHE):
            if key.startswith('manifest:'):
                _PUBLIC_CACHE.pop(key,None)
    return True

@app.get('/api/marketplace')
def marketplace():
    cached=_public_cached('marketplace')
    if cached is not None:return JSONResponse(cached)
    import engine as E
    public_catalog={'photo-restore','hair-style','neuro-photo','interior-design','landscape-design','marketplace-photo','presentation-maker','music-reels','music-vocal','music-lofi','promo-landing','apartment-rental-contract','car-sale-contract','service-contract','apartment-sale-contract','loan-contract','work-contract','ssh-web-server','ssh-server-repair','ssh-vless-vpn','ssh-minecraft-server','ssh-wordpress','ssh-n8n','photo-to-video-6s','prompt-photo-edit','seo-site-text','logo-creator','image-merge-prompt','audio-transcription','text-to-voice','marketplace-card-creator'}
    out = []
    for a in E.list_agents(only_live=True):
        if a.get('slug') not in public_catalog:
            continue
        pkg = a.get('package') or {}
        if not pkg:
            try:
                import agent_factory as AF
                pkg = AF.load_package(a['slug'])
            except Exception:
                pkg = {}
        if (pkg.get('catalog') or {}).get('visible') is False:
            continue
        product = pkg.get('product') or {}
        ui = pkg.get('ui') or {'template':'chat','panels':['chat','telemetry']}
        ws = pkg.get('workspace') or {'environment':'text-basic','persistent':False}
        out.append({
            'slug': a.get('slug'), 'title': a.get('title') or a.get('slug'),
            'category': pkg.get('category') or a.get('cat') or '', 'status': a.get('status'),
            'description': product.get('description') or '', 'price_rub': float(product.get('price_rub') or a.get('price') or 0),
            'unit': product.get('unit') or a.get('unit') or 'job', 'ui': ui, 'workspace': ws,
            'schema_version': pkg.get('schema_version') or 1,
        })
    
    try:
        c=db()
        try:
            with c.cursor() as cur:
                cur.execute("SELECT o.job,COUNT(*) orders_count,COUNT(f.order_number) reviews_count FROM orders o LEFT JOIN job_feedback f ON f.order_number=o.number WHERE o.status IN ('paid','done','running','starting','completed') GROUP BY o.job")
                stats={str(x['job']):x for x in cur.fetchall()}
        finally:c.close()
        for x in out:
            st=stats.get(str(x.get('slug'))) or {}
            x['likes_count']=0
            x['orders_count']=int(st.get('orders_count') or 0)
            x['reviews_count']=int(st.get('reviews_count') or 0)
    except Exception:
        for x in out:x.update({'likes_count':0,'orders_count':0,'reviews_count':0})

    try:
        import cover_studio as CS, catalog_admin as CA
        settings={x['agent_slug']:x for x in CA.all_settings()}
        cover_map=CS.active_map([x.get('slug') for x in out])
        cooked=[]
        for _a in out:
            slug=_a.get('slug') or ''; _u=cover_map.get(slug,'')
            if not _u:
                for _ext in ('jpg','webp','png','svg'):
                    _candidate=Path('/var/www/fabra/front/assets/cards')/(slug+'.'+_ext)
                    if _candidate.exists():
                        _u='/assets/cards/'+slug+'.'+_ext; break
            if _u:_a['cover_url']=_u
            st=settings.get(slug) or {}
            if st:
                if not int(st.get('visible',1)): continue
                if st.get('card_title'):_a['title']=st['card_title']
                if st.get('card_subtitle'):_a['description']=st['card_subtitle']
                if float(st.get('price_rub') or 0)>0:_a['price_rub']=float(st['price_rub'])
                _a['unit']=st.get('price_prefix') or _a.get('unit') or 'от'
                _a['badge']=st.get('badge') or ''
                _a['cover_fit']=st.get('cover_fit') or 'cover'
                _a['card_size']=st.get('card_size') or 'normal'
                _a['sort_order']=int(st.get('sort_order') or 100)
            else:_a['sort_order']=100
            cooked.append(_a)
        out=sorted(cooked,key=lambda x:(int(x.get('sort_order') or 100),x.get('title') or ''))
    except Exception:
        pass
    return JSONResponse(_public_store('marketplace',{'ok': True, 'agents': out}))


@app.get('/api/agents/{slug}/manifest')
def agent_manifest(slug: str):
    cached=_public_cached('manifest:'+slug)
    if cached is not None:return JSONResponse(cached)
    import engine as E
    a = E.find_agent(slug)
    if not a or a.get('status') != 'live':
        return JSONResponse({'ok': False, 'error': 'agent unavailable'}, 404)
    pkg = a.get('package') or {}
    product = dict(pkg.get('product') or {'price_rub': float(a.get('price') or 0), 'unit': a.get('unit') or 'job'})
    try:
        import catalog_admin as _CA
        _card=_CA.get(slug)
        if float(_card.get('price_rub') or 0)>0:
            product['price_rub']=float(_card['price_rub'])
    except Exception:
        pass
    try:
        import commerce as _Commerce
        cases = _Commerce.portfolio(slug)
        if cases:
            clean_cases=[]
            for raw in cases:
                if not int(raw.get('active') or 0): continue
                item=dict(raw)
                for k,v in list(item.items()):
                    if hasattr(v,'isoformat'): item[k]=v.isoformat(timespec='seconds')
                    elif hasattr(v,'as_tuple'): item[k]=float(v)
                # Portfolio is intentionally public; do not expose owner-scoped job URLs.
                if item.get('before_url'): item['before_url']=f"/portal/api/public-portfolio/{slug}/{item.get('case_id')}/before"
                if item.get('after_url'): item['after_url']=f"/portal/api/public-portfolio/{slug}/{item.get('case_id')}/after"
                if item.get('artifact_url'): item['artifact_url']=f"/portal/api/public-portfolio/{slug}/{item.get('case_id')}/after"
                clean_cases.append(item)
            product['portfolio'] = clean_cases
    except Exception:
        pass
    ui = dict(pkg.get('ui') or {'template':'chat','panels':['chat','telemetry']})
    try:
        _flow_file=C.DATA_DIR/'flow_presets'/(slug+'.json')
        if _flow_file.exists():
            _flow_doc=json.loads(_flow_file.read_text(encoding='utf-8'))
            _opts=[]
            for _item in (_flow_doc.get('items') or []):
                _opts.append({'id':_item.get('id'),'label':_item.get('label') or _item.get('name'),'prompt':_item.get('prompt') or '', 'image':_item.get('preview_url') or '', 'negative_prompt':_item.get('negative_prompt') or ''})
            _panel=dict(ui.get('preset_panel') or {})
            _panel.update({'title':_flow_doc.get('title') or _panel.get('title') or 'Выберите вариант','options':_opts})
            ui['preset_panel']=_panel
    except Exception:
        pass
    try:
        import catalog_admin as _CA
        ui['flow_key'] = (_CA.get(slug).get('flow_key') or 'native')
    except Exception:
        ui.setdefault('flow_key','native')
    payload={'ok': True, 'agent': {
        'slug': slug, 'title': a.get('title') or slug, 'category': pkg.get('category') or a.get('cat') or '',
        'schema_version': pkg.get('schema_version') or 1,
        'product': product,
        'ui': ui,
        'workspace': pkg.get('workspace') or {'environment':'text-basic','persistent':False},
        'io': pkg.get('io') or {},
        'interaction': pkg.get('interaction') or {'clarification':'only_when_blocked','max_questions':1},
        'tools': pkg.get('tools') or {'allow':[]},
    }}
    return JSONResponse(_public_store('manifest:'+slug,payload))


@app.get('/api/agents/{slug}/runtime-info')
def agent_runtime_info(slug: str):
    import engine as E
    import pricing as P
    try:
        import agent_factory as AF
    except Exception:
        AF = None
    a = E.find_agent(slug)
    if not a or a.get('status') != 'live':
        return JSONResponse({'ok': False, 'error': 'agent unavailable'}, 404)
    pkg = a.get('package') or {}
    model = None
    if pkg and AF:
        try:
            model = AF.choose_model(pkg, 'standard')
        except Exception:
            model = None
    if not model:
        pl = a.get('pipeline') or []
        if isinstance(pl, list):
            for step in pl:
                if step.get('model'):
                    model = step.get('model'); break
    model = model or a.get('model') or C.DEFAULT_MODEL
    model = P.normalize_model(model)
    prompt_per_m, completion_per_m = E.cached_rates(model)
    mr = P.model_rule(model); ar = P.agent_rule(slug)
    agent_markup = float(ar.get('agent_markup') or 1)
    input_retail = float(prompt_per_m) * C.RUB_PER_USD * float(mr.get('input_markup') or 1) * agent_markup
    output_retail = float(completion_per_m) * C.RUB_PER_USD * float(mr.get('output_markup') or 1) * agent_markup
    return JSONResponse({'ok': True, 'slug': slug, 'model': model,
        'pretty': model.split('/')[-1],
        'input_rub_per_m': round(input_retail, 2), 'output_rub_per_m': round(output_retail, 2),
        'provider_input_usd_per_m': float(prompt_per_m), 'provider_output_usd_per_m': float(completion_per_m),
        'model_input_markup': float(mr.get('input_markup') or 1), 'model_output_markup': float(mr.get('output_markup') or 1),
        'agent_markup': agent_markup})


@app.get('/api/tools')
def tools_manifest():
    import tool_registry as TR
    return JSONResponse({'ok': True, 'tools': TR.manifest()})


@app.get('/api/jobs/{number}/events')
def job_events(number: str, req: Request, after: int = 0, limit: int = 200):
    if not _order_access(req,number):return _access_error()
    import workspace_core as W
    return JSONResponse({'ok': True, 'events': W.events(number, after, limit, public_only=True)})


@app.websocket('/api/jobs/{number}/stream')
async def job_stream(ws: WebSocket, number: str):
    import workspace_core as W
    await ws.accept()
    if not _order_access(ws,number):
        await ws.close(code=4403); return
    cursor = 0
    try:
        while True:
            rows = await _a.to_thread(W.events, number, cursor, 200, True)
            for ev in rows:
                cursor = max(cursor, int(ev.get('id') or 0))
                await ws.send_json(ev)
            await _a.sleep(0.5)
    except WebSocketDisconnect:
        pass
    except Exception:
        try: await ws.close()
        except Exception: pass


@app.get('/api/jobs/{number}/workspace')
def job_workspace(number: str, req: Request):
    if not _order_access(req,number):return _access_error()
    import workspace_core as W
    row = W.get_workspace(number)
    if not row:
        return JSONResponse({'ok': False, 'error': 'workspace not found'}, 404)
    clean_row = dict(row)
    for k,v in list(clean_row.items()):
        if isinstance(v, (datetime.datetime, datetime.date)): clean_row[k] = v.isoformat(timespec='seconds')
    
    _inputs=[]
    try:
        _root=W.workspace_dir(row['workspace_id'])/'uploads'
        if _root.exists():
            import mimetypes as _mt
            for _f in sorted(_root.iterdir(),key=lambda x:x.stat().st_mtime):
                if _f.is_file(): _inputs.append({'name':_f.name,'path':'uploads/'+_f.name,'size_bytes':_f.stat().st_size,'mime':_mt.guess_type(_f.name)[0] or 'application/octet-stream'})
    except Exception: pass
    _artifacts=W.list_artifacts(number)
    _input_by_name={str(x.get('name')):x for x in _inputs}
    _artifact_by_id={str(x.get('artifact_id')):x for x in _artifacts}
    _media=[]; _seen_inputs=set(); _seen_artifacts=set()
    try:
        for _ev in W.events(number,0,500,public_only=True):
            _data=_ev.get('data') or {}; _typ=str(_ev.get('event_type') or '')
            if _typ=='input.uploaded' and _data.get('name'):
                _name=str(_data['name']); _f=_input_by_name.get(_name)
                if _f and _name not in _seen_inputs:
                    _media.append({'kind':'input',**_f,'created':_ev.get('created')}); _seen_inputs.add(_name)
            elif _typ=='artifact.created' and _data.get('artifact_id'):
                _aid=str(_data['artifact_id']); _a=_artifact_by_id.get(_aid)
                if _a and _aid not in _seen_artifacts:
                    _media.append({'kind':'output',**_a,'created':_ev.get('created')}); _seen_artifacts.add(_aid)
    except Exception: pass
    for _f in _inputs:
        if str(_f.get('name')) not in _seen_inputs: _media.append({'kind':'input',**_f}); _seen_inputs.add(str(_f.get('name')))
    for _a in _artifacts:
        if str(_a.get('artifact_id')) not in _seen_artifacts: _media.append({'kind':'output',**_a}); _seen_artifacts.add(str(_a.get('artifact_id')))
    return JSONResponse({'ok': True, 'workspace': clean_row, 'inputs': _inputs, 'artifacts': _artifacts, 'media': _media, 'approvals': W.pending_approvals(number)})


def _presentation_access(req: Request, number: str):
    """An order number is not enough when the order belongs to an account."""
    import re as _re
    if not _re.fullmatch(r'[0-9A-Za-z_.-]{3,80}', number or ''):
        return None, JSONResponse({'ok':False,'error':'invalid order'},400)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT number,job,user_id,status FROM orders WHERE number=%s LIMIT 1",(number,)); row=cur.fetchone()
    finally:c.close()
    if not row or row.get('job')!='presentation-maker':return None,JSONResponse({'ok':False,'error':'presentation order not found'},404)
    u=_user(req)
    if row.get('user_id') and (not u or str(u.get('user_id') or '')!=str(row['user_id'])):
        return None,JSONResponse({'ok':False,'error':'auth required'},401)
    if row.get('status') not in {'paid','starting','running','done','completed'}:
        return None,JSONResponse({'ok':False,'error':'payment required'},402)
    import workspace_core as W
    W.ensure_workspace(number,'presentation-maker','presentation',True)
    return row,None


@app.post('/api/presentation/reserve')
async def presentation_reserve(req: Request):
    import wallet as W, commerce as M, uuid
    u=_user(req)
    if not u:return JSONResponse({'ok':False,'error':'Sign in to start the presentation'},401)
    b=await req.json(); slug='presentation-maker'; text=str(b.get('text') or 'Создать презентацию').strip()[:4000]
    cc=db()
    try:
        with cc.cursor() as cur:
            cur.execute("SELECT code,status,price FROM agents WHERE slug=%s LIMIT 1",(slug,)); ag=cur.fetchone()
            if not ag or ag.get('status')!='live':return JSONResponse({'ok':False,'error':'Service unavailable'},404)
            try:
                import catalog_admin as CA
                amount=float((CA.get(slug) or {}).get('price_rub') or 0)
            except Exception: amount=0.0
            amount=float(amount or ag.get('price') or 0)
            if amount<=0:return JSONResponse({'ok':False,'error':'No price configured for the presentation'},400)
            if W.balance(u['user_id'])+1e-9<amount:return JSONResponse({'ok':False,'error':f'Insufficient balance: {amount:.0f} ₽ required'},400)
            num='BAL-'+uuid.uuid4().hex[:10]
            payload=json.dumps({'text':text,'files':[]},ensure_ascii=False)
            cur.execute("INSERT INTO orders(number,source,job,agent_code,client,user_id,payload,amount,tokens,status,paid_at) VALUES(%s,'wallet',%s,%s,%s,%s,%s,%s,0,'paid',NOW())",(num,slug,ag['code'],u.get('email') or '',u['user_id'],payload,amount))
    finally: cc.close()
    try:
        W.spend(u['user_id'],amount,num)
        lc=db()
        try:
            with lc.cursor() as cur:cur.execute("INSERT INTO financial_ledger(entry_key,order_number,kind,amount_rub,note) VALUES(%s,%s,'payment',%s,%s)",(f'{num}:wallet_payment',num,amount,'Резерв презентации с баланса Fabra'))
            lc.commit()
        finally:lc.close()
    except Exception as ex:
        try:
            W.adjust(u['user_id'],amount,'refund',f'{num}:reserve_refund',order_number=num,note='Возврат резерва презентации после ошибки')
            rc=db()
            try:
                with rc.cursor() as cur:cur.execute("UPDATE orders SET status='payment_failed' WHERE number=%s",(num,)); rc.commit()
            finally:rc.close()
        except Exception: pass
        return JSONResponse({'ok':False,'error':str(ex)},400)
    return JSONResponse({'ok':True,'order_number':num,'amount_rub':amount,'balance_rub':W.balance(u['user_id'])})

@app.post('/api/presentation/{number}/image')
async def presentation_image(number: str, req: Request, file: UploadFile = File(...)):
    row,err=_presentation_access(req,number)
    if err:return err
    import re as _re, uuid as _uuid, mimetypes as _mt
    content_type=(file.content_type or '').lower()
    allowed_image=content_type.startswith('image/')
    allowed_source=content_type in {'text/plain','text/csv','application/csv','text/markdown'}
    if not (allowed_image or allowed_source):
        return JSONResponse({'ok':False,'error':'Upload PNG, JPG, WEBP, TXT, MD or CSV'},400)
    import workspace_core as W
    ws=W.get_workspace(number); root=W.workspace_dir(ws['workspace_id'])/'uploads'; root.mkdir(parents=True,exist_ok=True)
    suffix=_mt.guess_extension(content_type) or ('.txt' if allowed_source else '.jpg')
    if suffix == '.md' or content_type == 'text/markdown': suffix='.md'
    if content_type in {'text/csv','application/csv'}: suffix='.csv'
    if suffix not in {'.jpg','.jpeg','.png','.webp','.txt','.md','.csv'}: suffix='.txt' if allowed_source else '.jpg'
    name='slide-'+_uuid.uuid4().hex[:12]+suffix; dst=root/name
    data=await file.read()
    if len(data)>15*1024*1024:return JSONResponse({'ok':False,'error':'File exceeds 15 MB'},400)
    dst.write_bytes(data)
    return JSONResponse({'ok':True,'path':'uploads/'+name,'url':f'/portal/api/presentation/{number}/image/{name}'})

@app.get('/api/presentation/{number}/image/{name}')
async def presentation_image_get(number: str, name: str, req: Request):
    _,err=_presentation_access(req,number)
    if err:return err
    import re as _re
    if not _re.fullmatch(r'[A-Za-z0-9_.-]{1,180}',name):return JSONResponse({'ok':False,'error':'invalid image'},400)
    import workspace_core as W
    from fastapi.responses import FileResponse
    path=W.workspace_dir(W.get_workspace(number)['workspace_id'])/'uploads'/name
    if not path.is_file():return JSONResponse({'ok':False,'error':'image not found'},404)
    return FileResponse(path,media_type=None)

@app.get('/api/presentation/{number}')
async def presentation_get(number: str, req: Request):
    _,err=_presentation_access(req,number)
    if err:return err
    import presentation_flow as P
    return JSONResponse({'ok':True,'state':await _a.to_thread(P.get_state,number)})


@app.put('/api/presentation/{number}')
async def presentation_save(number: str, req: Request):
    _,err=_presentation_access(req,number)
    if err:return err
    import presentation_flow as P
    return JSONResponse({'ok':True,'state':await _a.to_thread(P.save_state,number,await req.json())})


@app.post('/api/presentation/{number}/outline')
async def presentation_outline(number: str, req: Request):
    _,err=_presentation_access(req,number)
    if err:return err
    import presentation_flow as P
    try:return JSONResponse({'ok':True,'state':await _a.to_thread(P.generate_outline,number,await req.json())})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)


@app.post('/api/presentation/{number}/slides')
async def presentation_slides(number: str, req: Request):
    _,err=_presentation_access(req,number)
    if err:return err
    import presentation_flow as P
    try:return JSONResponse({'ok':True,'state':await _a.to_thread(P.generate_slides,number,await req.json())})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)


@app.post('/api/presentation/{number}/slides/{index}/refine')
async def presentation_refine(number: str, index: int, req: Request):
    _,err=_presentation_access(req,number)
    if err:return err
    import presentation_flow as P
    b=await req.json()
    try:return JSONResponse({'ok':True,'state':await _a.to_thread(P.refine_slide,number,index,str(b.get('instruction') or ''))})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)


@app.post('/api/presentation/{number}/export')
async def presentation_export(number: str, req: Request):
    _,err=_presentation_access(req,number)
    if err:return err
    import presentation_flow as P
    try:
        art=await _a.to_thread(P.export_pptx,number,await req.json())
        art['url']=f"/portal/api/jobs/{number}/artifacts/{art['artifact_id']}"
        return JSONResponse({'ok':True,'artifact':art})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)


@app.get('/api/jobs/{number}/artifacts')
def job_artifacts(number: str, req: Request):
    if not _order_access(req,number):return _access_error()
    import workspace_core as W
    return JSONResponse({'ok': True, 'artifacts': W.list_artifacts(number)})


@app.get('/api/jobs/{number}/approvals')
def job_approvals(number: str, req: Request):
    if not _order_access(req,number):return _access_error()
    import workspace_core as W
    return JSONResponse({'ok': True, 'approvals': W.pending_approvals(number)})


@app.post('/api/jobs/{number}/approvals/{approval_id}')
async def job_approval_decide(number: str, approval_id: str, req: Request):
    if not _order_access(req,number):return _access_error()
    import workspace_core as W
    body = await req.json()
    try:
        return JSONResponse({'ok': True, **W.decide_approval(number, approval_id, str(body.get('decision') or ''))})
    except Exception as ex:
        return JSONResponse({'ok': False, 'error': str(ex)}, 400)


@app.post('/api/jobs/{number}/tools/{tool_id:path}')
async def job_tool(number: str, tool_id: str, req: Request):
    """MVP/debug endpoint. Production UI should invoke tools through the agent runtime.
    Registered tools only; high-risk tools create approval requests instead of executing.
    """
    if not _order_access(req,number):return _access_error()
    import tool_registry as TR
    body = await req.json()
    try:
        return JSONResponse(TR.execute(number, tool_id, body if isinstance(body, dict) else {}))
    except PermissionError as ex:
        return JSONResponse({'ok': False, 'error': str(ex)}, 403)
    except Exception as ex:
        return JSONResponse({'ok': False, 'error': str(ex)}, 400)


# ── Tool Composer / uploads -------------------------------------------------
@app.post('/api/jobs/{number}/uploads')
async def job_upload(number: str, req: Request, file: UploadFile = File(...)):
    """Store a user asset inside the isolated workspace.
    The upload is not automatically published as a result artifact.
    """
    if not _order_access(req,number):return _access_error()
    import re as _re, workspace_core as W
    ws = W.get_workspace(number)
    if not ws:
        return JSONResponse({'ok':False,'error':'workspace not found'},404)
    root = W.workspace_dir(ws['workspace_id'])
    name = _re.sub(r'[^0-9A-Za-zА-Яа-яЁё_.() -]', '_', str(file.filename or 'upload.bin'))[:180]
    if not name: name='upload.bin'
    dst = root / 'uploads' / name
    # avoid accidental overwrite
    if dst.exists():
        stem, suf = dst.stem, dst.suffix
        import time as _time
        dst = dst.with_name(stem+'-'+str(int(_time.time()))+suf)
    total=0
    with dst.open('wb') as fh:
        while True:
            chunk=await file.read(1024*1024)
            if not chunk: break
            total += len(chunk)
            if total > 250*1024*1024:
                fh.close(); dst.unlink(missing_ok=True)
                return JSONResponse({'ok':False,'error':'file too large (250 MB max)'},413)
            fh.write(chunk)
    rel='uploads/'+dst.name
    W.emit(number,'input.uploaded',f'Загружен файл: {dst.name}',{'path':rel,'size_bytes':total,'mime':file.content_type or 'application/octet-stream'})
    return JSONResponse({'ok':True,'file':{'name':dst.name,'path':rel,'size_bytes':total,'mime':file.content_type or 'application/octet-stream'}})

@app.get('/api/jobs/{number}/thumb/{kind}/{ref:path}')
def job_thumb(number: str, kind: str, ref: str, req: Request):
    """Serve a tiny cached-in-memory thumbnail for workspace previews."""
    if not _order_access(req,number):return _access_error()
    import re as _re
    import subprocess
    import workspace_core as W
    path=None; filename='preview.jpg'
    ws=W.get_workspace(number)
    if not ws:return JSONResponse({'ok':False,'error':'workspace not found'},404)
    root=W.workspace_dir(ws['workspace_id'])
    if kind=='input':
        safe=_re.sub(r'[^0-9A-Za-zА-Яа-яЁё_.() -]','_',str(ref or ''))
        path=root/'uploads'/safe; filename=safe
    elif kind=='artifact':
        c=db()
        try:
            with c.cursor() as cur: cur.execute('SELECT path,filename FROM artifacts WHERE order_number=%s AND artifact_id=%s LIMIT 1',(number,ref)); row=cur.fetchone()
        finally:c.close()
        if row:path=Path(row['path']); filename=row.get('filename') or path.name
    if not path or not path.exists() or not path.is_file():return JSONResponse({'ok':False,'error':'preview not found'},404)
    try:
        r=subprocess.run(['ffmpeg','-v','error','-i',str(path),'-vf','scale=96:96:force_original_aspect_ratio=decrease','-frames:v','1','-f','image2pipe','-vcodec','mjpeg','-q:v','7','pipe:1'],capture_output=True,timeout=8)
        if r.returncode==0 and r.stdout:
            return Response(content=r.stdout,media_type='image/jpeg',headers={'Cache-Control':'public,max-age=86400'})
    except Exception: pass
    return FileResponse(str(path),media_type='image/jpeg',filename=filename)


@app.get('/api/jobs/{number}/inputs/{name:path}')
def job_input_download(number: str, name: str, req: Request):
    if not _order_access(req,number):return _access_error()
    import re as _re, workspace_core as W
    ws = W.get_workspace(number)
    if not ws:
        return JSONResponse({'ok':False,'error':'workspace not found'},404)
    safe_name = _re.sub(r'[^0-9A-Za-zА-Яа-яЁё_.() -]', '_', str(name or ''))
    if not safe_name:
        return JSONResponse({'ok':False,'error':'file not found'},404)
    p = W.workspace_dir(ws['workspace_id']) / 'uploads' / safe_name
    if not p.exists() or not p.is_file():
        return JSONResponse({'ok':False,'error':'file not found'},404)
    import mimetypes as _mt
    return FileResponse(str(p), media_type=_mt.guess_type(p.name)[0] or 'application/octet-stream', filename=p.name)

@app.post('/api/jobs/{number}/compose/plan')
async def composer_plan(number: str, req: Request):
    if not _order_access(req,number):return _access_error()
    import tool_composer as TC
    body=await req.json()
    try:
        return JSONResponse({'ok':True,**TC.plan(number,str(body.get('goal') or ''),body.get('context') if isinstance(body.get('context'),dict) else {})})
    except Exception as ex:
        return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/jobs/{number}/compose/execute')
async def composer_execute(number: str, req: Request):
    if not _order_access(req,number):return _access_error()
    import tool_composer as TC
    body=await req.json(); steps=body.get('steps') if isinstance(body,dict) else None
    if not isinstance(steps,list): return JSONResponse({'ok':False,'error':'steps must be list'},400)
    try:
        return JSONResponse(TC.execute_plan(number,steps))
    except PermissionError as ex:
        return JSONResponse({'ok':False,'error':str(ex)},403)
    except Exception as ex:
        return JSONResponse({'ok':False,'error':str(ex)},400)

@app.get('/api/jobs/{number}/artifacts/{artifact_id}')
def artifact_download(number: str, artifact_id: str, req: Request):
    if not _order_access(req,number):return _access_error()
    import workspace_core as W
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT * FROM artifacts WHERE order_number=%s AND artifact_id=%s LIMIT 1',(number,artifact_id))
            row=cur.fetchone()
    finally: c.close()
    if not row: return JSONResponse({'ok':False,'error':'artifact not found'},404)
    p=Path(row['path'])
    if not p.exists(): return JSONResponse({'ok':False,'error':'artifact file missing'},404)
    return FileResponse(str(p),media_type=row.get('mime') or 'application/octet-stream',filename=row.get('filename') or p.name)

# ── Pricing administration --------------------------------------------------
@app.get('/api/admin/pricing/models')
def admin_pricing_models(req: Request):
    if not _admin_ok(req):
        return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import agent_factory as AF, pricing as P
    try: models=AF.get_models(False)
    except Exception: models=[]
    out=[]
    for m in models[:300]:
        r=P.model_rule(m.get('id') or '')
        out.append({**m,'pricing':{k:(float(v) if hasattr(v,'as_tuple') else v) for k,v in r.items() if k!='updated'}})
    return JSONResponse({'ok':True,'models':out})

@app.put('/api/admin/pricing/model/{model_slug:path}')
async def admin_pricing_model_put(model_slug: str, req: Request):
    if not _admin_ok(req):
        return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import pricing as P
    b=await req.json(); m=P.normalize_model(model_slug)
    vals=(float(b.get('input_markup') or 1),float(b.get('output_markup') or 1),float(b.get('fixed_markup_rub') or 0),float(b.get('min_charge_rub') or 0),1 if b.get('enabled',True) else 0)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("INSERT INTO model_pricing(model_slug,input_markup,output_markup,fixed_markup_rub,min_charge_rub,enabled) VALUES(%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE input_markup=VALUES(input_markup),output_markup=VALUES(output_markup),fixed_markup_rub=VALUES(fixed_markup_rub),min_charge_rub=VALUES(min_charge_rub),enabled=VALUES(enabled)",(m,*vals))
    finally: c.close()
    return JSONResponse({'ok':True,'model':m,'pricing':P.model_rule(m)})

@app.get('/api/admin/pricing/agent/{slug}')
def admin_agent_pricing_get(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import pricing as P
    r=P.agent_rule(slug); return JSONResponse({'ok':True,'pricing':{k:(float(v) if hasattr(v,'as_tuple') else v) for k,v in r.items() if k!='updated'}})

@app.put('/api/admin/pricing/agent/{slug}')
async def admin_agent_pricing_put(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import pricing as P
    b=await req.json(); mode=str(b.get('pricing_mode') or 'metered')[:24]
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("INSERT INTO agent_pricing(agent_slug,pricing_mode,agent_markup,min_charge_rub,max_charge_rub) VALUES(%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE pricing_mode=VALUES(pricing_mode),agent_markup=VALUES(agent_markup),min_charge_rub=VALUES(min_charge_rub),max_charge_rub=VALUES(max_charge_rub)",(slug,mode,float(b.get('agent_markup') or 1),float(b.get('min_charge_rub') or 0),float(b.get('max_charge_rub') or 0)))
    finally: c.close()
    return JSONResponse({'ok':True,'pricing':P.agent_rule(slug)})

@app.get('/api/admin/acquisition/summary')
def admin_acquisition_summary(req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT COALESCE(NULLIF(utm_campaign,''),'(direct)') campaign,COALESCE(NULLIF(utm_term,''),'—') term,COUNT(*) jobs,SUM(CASE WHEN o.status IN ('done','paid') THEN 1 ELSE 0 END) completed FROM order_attribution a JOIN orders o ON o.number=a.order_number GROUP BY campaign,term ORDER BY jobs DESC LIMIT 100")
            rows=cur.fetchall()
    finally:c.close()
    return JSONResponse({'ok':True,'rows':rows})

# ── MVP6 Production Lab -----------------------------------------------------
@app.get('/api/admin/lab/{slug}')
def admin_lab_dashboard(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    try:
        from fastapi.encoders import jsonable_encoder
        return JSONResponse(jsonable_encoder({'ok':True,**L.dashboard(slug)}))
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.get('/api/admin/lab/registry')
def admin_lab_registry(req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    return JSONResponse({'ok':True,**L.test_registry()})

@app.post('/api/admin/lab/smoke-all')
async def admin_lab_smoke_all(req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    try:return JSONResponse({'ok':True,**L.run_smoke_all()})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.get('/api/admin/lab/batches')
def admin_lab_batches(req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    return JSONResponse({'ok':True,'batches':L.list_test_batches()})

@app.get('/api/admin/lab/batches/{batch_id}')
def admin_lab_batch(batch_id: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    try:return JSONResponse({'ok':True,'batch':L.get_test_batch(batch_id)})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},404)

@app.get('/api/admin/lab/chat/{number}')
def admin_lab_chat(number: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import re as _re, json as _json, engine as _E
    if not _re.fullmatch(r'[A-Za-z0-9_.-]{4,64}',number or ''): return JSONResponse({'ok':False,'error':'invalid order'},400)
    p=_E.order_conv(number)
    rows=[]
    if p.exists():
        for line in p.read_text(encoding='utf-8',errors='ignore').splitlines():
            try:
                x=_json.loads(line)
                text=str(x.get('text') or '')
                text=_re.sub(r'(?i)(password|парол[ьи]|token|api[_ -]?key|secret)\s*[:=]\s*[^\n]+',r'\1: [REDACTED]',text)
                rows.append({'ts':x.get('ts'),'sender':x.get('sender'),'text':text})
            except Exception: pass
    return JSONResponse({'ok':True,'number':number,'messages':rows,'transcript_path':str(p)})

@app.get('/api/admin/lab/{slug}/evals')
def admin_lab_evals(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    return JSONResponse({'ok':True,'cases':L.list_eval_cases(slug)})

@app.post('/api/admin/lab/{slug}/evals')
async def admin_lab_eval_create(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    b=await req.json()
    try:return JSONResponse({'ok':True,**L.create_eval_case(slug,str(b.get('input') or ''),b.get('expect') or {},str(b.get('source_order') or ''),str(b.get('title') or ''))})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/admin/lab/{slug}/smoke')
async def admin_lab_smoke(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    try:return JSONResponse({'ok':True,**L.run_smoke(slug)})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/admin/lab/{slug}/eval-run')
async def admin_lab_eval_run(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    b=await req.json()
    try:return JSONResponse({'ok':True,**L.run_evals(slug,str(b.get('version_id') or ''))})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/admin/lab/{slug}/optimize')
async def admin_lab_optimize(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    try:return JSONResponse({'ok':True,**L.optimize(slug)})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/admin/lab/version/{version_id}/publish')
async def admin_lab_publish(version_id: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    try:return JSONResponse(L.publish_version(version_id))
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/admin/lab/version/{version_id}/rollback')
async def admin_lab_rollback(version_id: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    try:return JSONResponse(L.rollback(version_id))
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.get('/api/admin/failures')
def admin_failure_inbox(req: Request, limit: int = 100):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    return JSONResponse({'ok':True,'rows':L.failures(limit)})

@app.post('/api/admin/failures/{number}/to-eval')
async def admin_failure_to_eval(number: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    b=await req.json()
    try:return JSONResponse({'ok':True,**L.eval_from_job(number,str(b.get('reason') or 'regression from real job'))})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/jobs/{number}/feedback')
async def public_job_feedback(number: str, req: Request):
    import production_lab as L
    b=await req.json()
    try:return JSONResponse(L.feedback(number,int(b.get('rating') or 0),str(b.get('reason') or ''),str(b.get('note') or '')))
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.get('/api/admin/lab/{slug}/budget')
def admin_budget_get(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    return JSONResponse({'ok':True,'budget':L.budget_policy(slug)})

@app.put('/api/admin/lab/{slug}/budget')
async def admin_budget_put(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    b=await req.json(); c=db()
    vals=(float(b.get('max_retail_rub') or 500),float(b.get('max_provider_rub') or 150),int(b.get('max_model_calls') or 40),int(b.get('max_tool_calls') or 60),int(b.get('max_runtime_sec') or 900))
    try:
        with c.cursor() as cur:
            cur.execute("INSERT INTO agent_budget_policy(agent_slug,max_retail_rub,max_provider_rub,max_model_calls,max_tool_calls,max_runtime_sec) VALUES(%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE max_retail_rub=VALUES(max_retail_rub),max_provider_rub=VALUES(max_provider_rub),max_model_calls=VALUES(max_model_calls),max_tool_calls=VALUES(max_tool_calls),max_runtime_sec=VALUES(max_runtime_sec)",(slug,*vals))
    finally:c.close()
    import production_lab as L
    return JSONResponse({'ok':True,'budget':L.budget_policy(slug)})

@app.get('/api/admin/ledger')
def admin_ledger(req: Request, limit: int = 200):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM financial_ledger ORDER BY id DESC LIMIT %s",(max(1,min(limit,500)),)); rows=cur.fetchall()
            cur.execute("SELECT COALESCE(SUM(CASE WHEN kind='retail_charge' THEN amount_rub ELSE 0 END),0) revenue,COALESCE(-SUM(CASE WHEN kind='provider_cost' THEN amount_rub ELSE 0 END),0) cogs FROM financial_ledger"); totals=cur.fetchone()
    finally:c.close()
    for r in rows:
        if hasattr(r.get('amount_rub'),'as_tuple'):r['amount_rub']=float(r['amount_rub'])
        if hasattr(r.get('created'),'isoformat'):r['created']=r['created'].isoformat(timespec='seconds')
    totals={k:float(v or 0) for k,v in (totals or {}).items()}
    totals['margin']=round(totals.get('revenue',0)-totals.get('cogs',0),2)
    return JSONResponse({'ok':True,'rows':rows,'totals':totals})

@app.post('/api/admin/cover/{slug}/generate')
async def admin_cover_generate(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import cover_studio as CS
    b=await req.json()
    try:return JSONResponse(CS.generate(slug,str(b.get('prompt') or ''),str(b.get('quality') or 'low'),str(b.get('aspect_ratio') or '16:9'),int(b.get('n') or 1)))
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.get('/api/admin/cover/{slug}')
def admin_cover_list(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import cover_studio as CS
    return JSONResponse({'ok':True,'covers':CS.list_covers(slug)})

@app.post('/api/admin/cover/{slug}/{cover_id}/select')
async def admin_cover_select(slug: str, cover_id: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import cover_studio as CS
    try:return JSONResponse(CS.select(slug,cover_id))
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.get('/api/covers/{cover_id}')
def public_cover(cover_id: str):
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT path FROM cover_assets WHERE cover_id=%s",(cover_id,)); r=cur.fetchone()
    finally:c.close()
    if not r:return JSONResponse({'ok':False,'error':'cover not found'},404)
    p=Path(r['path'])
    if not p.exists():return JSONResponse({'ok':False,'error':'cover missing'},404)
    return FileResponse(str(p),media_type='image/png' if p.suffix.lower()=='.png' else 'image/jpeg')

# ── UI experiment loop -------------------------------------------------------
@app.get('/api/admin/ui-experiments/{slug}')
def admin_ui_experiments(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM ui_experiments WHERE agent_slug=%s ORDER BY id DESC LIMIT 100",(slug,)); rows=cur.fetchall()
    finally:c.close()
    for r in rows:
        try:r['config']=json.loads(r.pop('config_json') or '{}')
        except Exception:r['config']={}
        if hasattr(r.get('created'),'isoformat'):r['created']=r['created'].isoformat(timespec='seconds')
    return JSONResponse({'ok':True,'rows':rows})

@app.post('/api/admin/ui-experiments/{slug}')
async def admin_ui_experiment_create(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    b=await req.json(); eid='UIX-'+__import__('uuid').uuid4().hex[:12]
    surface=str(b.get('surface') or 'card')[:32]; variant=str(b.get('variant') or 'B')[:32]; cfg=b.get('config') if isinstance(b.get('config'),dict) else {}
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("INSERT INTO ui_experiments(experiment_id,agent_slug,surface,variant,config_json,status) VALUES(%s,%s,%s,%s,%s,'draft')",(eid,slug,surface,variant,json.dumps(cfg,ensure_ascii=False)))
    finally:c.close()
    return JSONResponse({'ok':True,'experiment_id':eid})

@app.post('/api/admin/ui-experiments/{experiment_id}/activate')
async def admin_ui_experiment_activate(experiment_id: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT agent_slug,surface FROM ui_experiments WHERE experiment_id=%s",(experiment_id,)); r=cur.fetchone()
            if not r:return JSONResponse({'ok':False,'error':'not found'},404)
            cur.execute("UPDATE ui_experiments SET status='paused' WHERE agent_slug=%s AND surface=%s AND status='active'",(r['agent_slug'],r['surface']))
            cur.execute("UPDATE ui_experiments SET status='active' WHERE experiment_id=%s",(experiment_id,))
    finally:c.close()
    return JSONResponse({'ok':True})

@app.get('/api/ui-variant/{slug}')
def public_ui_variant(slug: str, surface: str='card', visitor: str=''):
    import hashlib
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM ui_experiments WHERE agent_slug=%s AND surface=%s AND status='active' ORDER BY id DESC LIMIT 2",(slug,surface)); rows=cur.fetchall()
            if not rows:return JSONResponse({'ok':True,'experiment':None,'config':{}})
            idx=int(hashlib.sha1((visitor or 'anon').encode()).hexdigest()[:8],16)%len(rows); r=rows[idx]
            cur.execute("UPDATE ui_experiments SET impressions=impressions+1 WHERE id=%s",(r['id'],))
    finally:c.close()
    try:cfg=json.loads(r.get('config_json') or '{}')
    except Exception:cfg={}
    return JSONResponse({'ok':True,'experiment':r['experiment_id'],'variant':r['variant'],'config':cfg})

@app.post('/api/ui-event')
async def public_ui_event(req: Request):
    b=await req.json(); eid=str(b.get('experiment_id') or ''); event=str(b.get('event') or '')
    col={'click':'clicks','start':'starts','paid':'paid'}.get(event)
    if not eid or not col:return JSONResponse({'ok':False,'error':'bad event'},400)
    c=db()
    try:
        with c.cursor() as cur:cur.execute(f"UPDATE ui_experiments SET {col}={col}+1 WHERE experiment_id=%s",(eid,))
    finally:c.close()
    return JSONResponse({'ok':True})

@app.get('/api/admin/lab/{slug}/rollout')
def admin_rollout_get(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    return JSONResponse({'ok':True,'rollout':L.rollout(slug)})

@app.put('/api/admin/lab/{slug}/rollout')
async def admin_rollout_put(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    b=await req.json()
    try:return JSONResponse({'ok':True,'rollout':L.set_rollout(slug,str(b.get('version_id') or ''),int(b.get('percent') or 0))})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/admin/lab/{slug}/compare/{version_id}')
async def admin_compare_candidate(slug: str, version_id: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import production_lab as L
    try:return JSONResponse({'ok':True,**L.compare_candidate(slug,version_id)})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

# ── MVP8 Commerce & Acquisition ---------------------------------------------
@app.get('/api/admin/commerce/{slug}')
def admin_commerce_get(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import commerce as M
    return JSONResponse({'ok':True,'config':M.commerce(slug),'economics':M.economics(slug),'readiness':M.readiness(slug)})

@app.put('/api/admin/commerce/{slug}')
async def admin_commerce_put(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import commerce as M
    return JSONResponse({'ok':True,'config':M.save_commerce(slug,await req.json())})

@app.get('/api/admin/launch-board')
def admin_launch_board(req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import commerce as M
    return JSONResponse({'ok':True,'rows':M.launch_board()})

@app.get('/api/admin/landings/{slug}')
def admin_landings(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import commerce as M
    return JSONResponse({'ok':True,'rows':M.landings(slug)})

@app.post('/api/admin/landings/{slug}')
async def admin_landing_save(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import commerce as M
    return JSONResponse(M.save_landing(slug,await req.json()))

@app.get('/api/admin/portfolio-candidates/{slug}')
def admin_portfolio_candidates(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import mimetypes as _mt, workspace_core as W
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT number,payload,created,status FROM orders WHERE job=%s AND status IN ('done','paid','completed') ORDER BY id DESC LIMIT 200",(slug,))
            orders=cur.fetchall()
    finally:c.close()
    out=[]
    for o in orders:
        number=o['number']; ws=W.get_workspace(number); inputs=[]
        if ws:
            root=W.workspace_dir(ws['workspace_id'])/'uploads'
            if root.exists():
                for f in sorted(root.iterdir(),key=lambda x:x.stat().st_mtime):
                    if f.is_file() and (_mt.guess_type(f.name)[0] or '').startswith('image/'):
                        inputs.append({'name':f.name,'url':f'/portal/api/jobs/{number}/inputs/{f.name}'})
        arts=[a for a in W.list_artifacts(number) if str(a.get('mime') or '').startswith('image/')]
        if arts:
            if hasattr(o.get('created'),'isoformat'): o['created']=o['created'].isoformat(timespec='seconds')
            out.append({'order_number':number,'title':o.get('title') or f'Заказ {number}','created':o.get('created'),'status':o.get('status'),'inputs':inputs,'outputs':[{'artifact_id':a['artifact_id'],'name':a.get('filename'),'url':f'/portal/api/jobs/{number}/artifacts/{a["artifact_id"]}'} for a in arts]})
    return JSONResponse({'ok':True,'candidates':out})


@app.post('/api/admin/portfolio/{slug}/from-orders')
async def admin_portfolio_from_orders(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import hashlib
    import commerce as M
    b=await req.json(); items=b.get('items') if isinstance(b,dict) else []
    if not isinstance(items,list) or len(items)>100:return JSONResponse({'ok':False,'error':'invalid items'},400)
    saved=[]
    for x in items:
        if not isinstance(x,dict) or not x.get('after_url'):continue
        key=f'{slug}|{x.get("order_number")}|{x.get("after_url")}'
        cid='CASE-'+hashlib.sha256(key.encode()).hexdigest()[:12]
        saved.append(M.save_portfolio(slug,{'case_id':cid,'title':str(x.get('title') or 'Результат услуги'),'description':str(x.get('description') or 'Исходный материал и результат работы Fabra.'),'before_url':str(x.get('before_url') or ''),'after_url':str(x['after_url']),'case_type':'real','active':True,'sort_order':int(x.get('sort_order') or 100)}))
    return JSONResponse({'ok':True,'saved':len(saved),'rows':saved})


@app.get('/api/admin/portfolio/{slug}')
def admin_portfolio(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import commerce as M
    return JSONResponse({'ok':True,'rows':M.portfolio(slug)})

@app.post('/api/admin/portfolio/{slug}')
async def admin_portfolio_save(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import commerce as M
    return JSONResponse(M.save_portfolio(slug,await req.json()))

@app.get('/api/admin/keywords/{slug}')
def admin_keywords(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import commerce as M
    return JSONResponse({'ok':True,'rows':M.keywords(slug)})

@app.post('/api/admin/keywords/{slug}')
async def admin_keyword_save(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import commerce as M
    return JSONResponse(M.save_keyword(slug,await req.json()))

@app.get('/api/admin/keywords/{slug}/export.xlsx')
def admin_keyword_export(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import commerce as M, tempfile
    p=str(C.DATA_DIR / f'direct-{slug}.xlsx'); M.export_direct_xlsx(slug,p)
    return FileResponse(p,filename=f'joblock-direct-{slug}.xlsx',media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.post('/api/funnel-event')
async def public_funnel_event(req: Request):
    import commerce as M
    b=await req.json(); return JSONResponse(M.event(str(b.get('event_type') or 'event'),b))


# MVP9 public accounts / checkout -------------------------------------------
def _user(req: Request):
    import auth as A
    return A.current_user_from_sid(req.cookies.get(A.SESSION_COOKIE,''))


def _valid_quantity(slug: str, quantity: int) -> bool:
    allowed = [1] if slug == 'presentation-maker' else ([1,3,5,10] if slug == 'music-vocal' else [1,5,10,15,20,50])
    return quantity in allowed


def _checkout_master(slug: str, value) -> dict:
    if slug!='music-vocal' or not isinstance(value,dict):return {}
    return {'flow':'music-vocal','title':str(value.get('title') or '')[:120],
            'lyrics':str(value.get('lyrics') or '')[:12000],
            'prompt':str(value.get('prompt') or '')[:4000]}


def _record_privacy_consent(req, email, user_id='', document='consent-personal-data', revision='2026-09-22', purpose='service', source='server'):
    import datetime as _dt
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS privacy_consents (
              id BIGINT AUTO_INCREMENT PRIMARY KEY, user_id VARCHAR(64) NOT NULL DEFAULT '',
              email VARCHAR(191) NOT NULL DEFAULT '', document VARCHAR(120) NOT NULL, revision VARCHAR(32) NOT NULL,
              purpose VARCHAR(80) NOT NULL, source VARCHAR(120) NOT NULL, ip VARCHAR(64) NOT NULL DEFAULT '',
              user_agent VARCHAR(512) NOT NULL DEFAULT '', created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
              INDEX(email), INDEX(user_id), INDEX(document,revision)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute('INSERT INTO privacy_consents(user_id,email,document,revision,purpose,source,ip,user_agent) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',(str(user_id or ''),str(email or '')[:191],document,revision,purpose,source,(req.client.host if req.client else '')[:64],str(req.headers.get('user-agent') or '')[:512]))
    finally:c.close()

@app.post('/api/support/tickets')
async def support_ticket_create(req: Request):
    import uuid, re as _re
    b=await req.json()
    email=str(b.get('email') or '').strip()[:191]
    category=str(b.get('category') or 'Ошибки сайта').strip()[:80]
    order_number=str(b.get('order_number') or '').strip()[:64]
    message=str(b.get('message') or '').strip()[:5000]
    if not email or not _re.match(r'^[^\s@]+@[^\s@]+\.[^\s@]+$',email): return JSONResponse({'ok':False,'error':'Provide a valid email'},400)
    if not message:return JSONResponse({'ok':False,'error':'Describe the issue'},400)
    if not bool(b.get('accept_privacy')):return JSONResponse({'ok':False,'error':'Please confirm consent to personal data processing'},400)
    number='SUP-'+uuid.uuid4().hex[:10].upper()
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS support_tickets (
              id BIGINT AUTO_INCREMENT PRIMARY KEY, ticket_number VARCHAR(32) NOT NULL UNIQUE,
              email VARCHAR(191) NOT NULL, category VARCHAR(80) NOT NULL, order_number VARCHAR(64) NOT NULL DEFAULT '',
              message TEXT NOT NULL, status VARCHAR(24) NOT NULL DEFAULT 'new', created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
              INDEX(status), INDEX(email), INDEX(order_number)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute('INSERT INTO support_tickets(ticket_number,email,category,order_number,message) VALUES(%s,%s,%s,%s,%s)',(number,email,category,order_number,message))
    finally:c.close()
    _record_privacy_consent(req,email,document=str(b.get('consent_document') or 'consent-personal-data')[:120],revision=str(b.get('consent_revision') or '2026-09-22')[:32],purpose='support-form',source='support-form')
    return JSONResponse({'ok':True,'ticket_number':number,'status':'new'})


@app.post('/api/auth/register')
async def auth_register(req: Request):
    import auth as A
    b=await req.json()
    try:
        u=A.register(str(b.get('email') or ''),str(b.get('password') or ''),str(b.get('display_name') or ''),bool(b.get('accept_offer')),bool(b.get('accept_privacy')))
        _record_privacy_consent(req,u.get('email'),u.get('user_id'),'consent-personal-data','2026-09-22','registration',source='register-form')
        try:
            import wallet as W
            W.adjust(u['user_id'],100,kind='gift',entry_key=f'GIFT-{u["user_id"]}',note='Подарок при регистрации: 100 ₽')
        except Exception as _gift_ex:
            print('registration gift failed:',_gift_ex)
        sid=A.create_session(u['user_id']); r=JSONResponse({'ok':True,'user':u})
        r.set_cookie(A.SESSION_COOKIE,sid,max_age=30*86400,httponly=True,secure=True,samesite='lax',path='/')
        return r
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/auth/login')
async def auth_login(req: Request):
    import auth as A
    b=await req.json(); u=A.authenticate(str(b.get('email') or ''),str(b.get('password') or ''))
    if not u:return JSONResponse({'ok':False,'error':'Invalid email or password'},401)
    sid=A.create_session(u['user_id']); r=JSONResponse({'ok':True,'user':u})
    r.set_cookie(A.SESSION_COOKIE,sid,max_age=30*86400,httponly=True,secure=True,samesite='lax',path='/')
    return r

@app.post('/api/auth/logout')
def auth_logout(req: Request):
    import auth as A
    A.logout(req.cookies.get(A.SESSION_COOKIE,'')); r=JSONResponse({'ok':True}); r.delete_cookie(A.SESSION_COOKIE,path='/'); return r

@app.get('/api/auth/me')
def auth_me(req: Request):
    u=_user(req); return JSONResponse({'ok':bool(u),'user':u})

@app.get('/api/account/orders')
def account_orders(req: Request):
    import auth as A
    u=_user(req)
    if not u:return JSONResponse({'ok':False,'error':'auth required'},401)
    return JSONResponse({'ok':True,'orders':A.orders_for(u['user_id'])})

@app.get('/api/account/packages/{slug}')
def account_package(slug: str, req: Request):
    """Return remaining paid units for the authenticated user and service."""
    import json as _json, workspace_core as _W
    u=_user(req)
    if not u:return JSONResponse({'ok':False,'error':'auth required'},401)
    c=db(); rows=[]
    try:
        with c.cursor() as cur:
            cur.execute("SELECT number,status,payload FROM orders WHERE user_id=%s AND job=%s AND paid_at IS NOT NULL AND status IN ('paid','starting','running','done','completed','failed') ORDER BY id DESC", (u['user_id'],slug))
            rows=cur.fetchall()
    finally:c.close()
    out=[]; total=used=remaining=0
    for row in rows:
        try: payload=_json.loads(row.get('payload') or '{}')
        except Exception: payload={}
        qty=max(1,min(50,int(payload.get('quantity') or 1)))
        try: used_one=min(qty,len(_W.list_artifacts(row['number'])))
        except Exception: used_one=0
        left=max(0,qty-used_one)
        total+=qty; used+=used_one; remaining+=left
        out.append({'number':row['number'],'status':row['status'],'total':qty,'used':used_one,'remaining':left})
    return JSONResponse({'ok':True,'slug':slug,'total':total,'used':used,'remaining':remaining,'orders':out})


@app.get('/api/account/orders/{number}')
def account_order_details(number: str, req: Request):
    """Return an authenticated user's service details and workspace materials."""
    import json as _json, mimetypes as _mt, workspace_core as W
    u=_user(req)
    if not u:return JSONResponse({'ok':False,'error':'auth required'},401)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT o.number,o.job,o.amount,o.status,o.result,o.payload,o.created,o.paid_at,a.title FROM orders o LEFT JOIN agents a ON a.slug=o.job WHERE o.number=%s AND o.user_id=%s LIMIT 1",(number,u['user_id']))
            row=cur.fetchone()
    finally:c.close()
    if not row:return JSONResponse({'ok':False,'error':'order not found'},404)
    try: payload=_json.loads(row.get('payload') or '{}')
    except Exception: payload={}
    for k in ('created','paid_at'):
        if hasattr(row.get(k),'isoformat'): row[k]=row[k].isoformat(timespec='seconds')
    row['amount']=float(row.get('amount') or 0); row['task']=str(payload.get('text') or '')
    row.pop('payload',None)
    inputs=[]
    ws=W.get_workspace(number)
    if ws:
        root=W.workspace_dir(ws['workspace_id'])/'uploads'
        if root.exists():
            for f in sorted(root.iterdir(),key=lambda x:x.stat().st_mtime):
                if f.is_file(): inputs.append({'name':f.name,'path':'uploads/'+f.name,'size_bytes':f.stat().st_size,'mime':_mt.guess_type(f.name)[0] or 'application/octet-stream'})
    arts=W.list_artifacts(number)
    return JSONResponse({'ok':True,'order':row,'materials':{'inputs':inputs,'artifacts':arts}})


@app.post('/api/checkout/create')
async def checkout_create(req: Request):
    import commerce as M, uuid
    u=_user(req)
    if not u:return JSONResponse({'ok':False,'error':'Please sign in or register first'},401)
    b=await req.json(); slug=str(b.get('agent_slug') or '').strip(); text=str(b.get('text') or '').strip()
    try: quantity=max(1,min(50,int(b.get('quantity') or 1)))
    except Exception: quantity=1
    if not slug or not text:return JSONResponse({'ok':False,'error':'Select a service and describe your task'},400)
    if not _valid_quantity(slug,quantity):return JSONResponse({'ok':False,'error':'Invalid package size'},400)
    cc=db()
    try:
      with cc.cursor() as cur:
        cur.execute("SELECT code,status,title,price FROM agents WHERE slug=%s LIMIT 1",(slug,)); ag=cur.fetchone()
        if not ag or ag.get('status')!='live':return JSONResponse({'ok':False,'error':'Service is currently unavailable'},404)
        cfg=M.commerce(slug);
        try:
            import catalog_admin as CA
            card=CA.get(slug); configured=float(card.get('price_rub') or 0)
        except Exception: configured=0
        amount=float(configured or cfg.get('avg_price_rub') or ag.get('price') or 0)*quantity
        if amount<=0:return JSONResponse({'ok':False,'error':'No price configured for this service'},400)
        num='PAY-'+uuid.uuid4().hex[:10]
        payload=json.dumps({'text':text,'files':[], 'quantity':quantity, 'staged_ids': [str(x) for x in (b.get('staged_ids') or [])][:10], 'master':_checkout_master(slug,b.get('master'))},ensure_ascii=False)
        cur.execute("INSERT INTO orders(number,source,job,agent_code,client,user_id,payload,amount,tokens,status) VALUES(%s,'checkout',%s,%s,%s,%s,%s,%s,0,'awaiting_payment')",(num,slug,ag['code'],u.get('email') or '',u['user_id'],payload,amount))
        qp=b.get('attribution') or {}
        cur.execute("INSERT INTO order_attribution(order_number,landing_slug,utm_source,utm_medium,utm_campaign,utm_content,utm_term,yclid,referrer) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE utm_source=VALUES(utm_source),utm_campaign=VALUES(utm_campaign),utm_term=VALUES(utm_term),yclid=VALUES(yclid)",(num,str(qp.get('landing') or slug)[:96],str(qp.get('utm_source') or '')[:96],str(qp.get('utm_medium') or '')[:96],str(qp.get('utm_campaign') or '')[:191],str(qp.get('utm_content') or '')[:191],str(qp.get('utm_term') or '')[:255],str(qp.get('yclid') or '')[:255],str(req.headers.get('referer') or '')[:500]))
    finally:cc.close()
    public=os.getenv('JOBLOCK_PUBLIC_URL','https://fabra.live').rstrip('/')
    description=f'Цифровая услуга Fabra: {str(ag.get("title") or slug)[:80]}, {quantity} ед.'
    try:p=M.create_payment(num,amount,public+'/payment-result.html?order='+num+'&agent='+slug,{'kind':'service_order','user_id':u['user_id'],'agent_slug':slug,'quantity':quantity},description)
    except Exception as ex:return JSONResponse({'ok':False,'order_number':num,'error':str(ex)},400)
    return JSONResponse({'ok':True,'order_number':num,'amount_rub':amount,**p})

@app.post('/api/payments/create')
async def payment_create(req: Request):
    import commerce as M
    u=_user(req)
    if not u:return JSONResponse({'ok':False,'error':'auth required'},401)
    b=await req.json(); number=str(b.get('order_number') or '').strip()
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT o.number,o.amount,o.job,a.title FROM orders o LEFT JOIN agents a ON a.slug=o.job WHERE o.number=%s AND o.user_id=%s AND o.status='awaiting_payment' LIMIT 1",(number,u['user_id']))
            row=cur.fetchone()
    finally:c.close()
    if not row:return JSONResponse({'ok':False,'error':'payable order not found'},404)
    public=os.getenv('JOBLOCK_PUBLIC_URL','https://fabra.live').rstrip('/')
    return_url=public+'/payment-result.html?order='+row['number']+'&agent='+row['job']
    try:return JSONResponse(M.create_payment(row['number'],float(row['amount']),return_url,{'kind':'service_order','user_id':u['user_id'],'agent_slug':row['job']},f'Цифровая услуга Fabra: {str(row.get("title") or row["job"])[:80]}'))
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/payments/yookassa/webhook')
async def payment_yookassa_webhook(req: Request):
    import commerce as M
    result=M.payment_webhook(await req.json())
    if result.get('ok'):return JSONResponse(result)
    error=str(result.get('error') or '')
    return JSONResponse(result,503 if ('verification failed' in error or 'credit failed' in error) else 400)

@app.post('/api/payments/openpay/webhook')
async def payment_openpay_webhook(req: Request):
    import commerce as M
    result=M.openpay_webhook(await req.body(), req.headers.get('X-Signature',''))
    if result.get('ok'):return Response('OK',media_type='text/plain')
    error=str(result.get('error') or '')
    return JSONResponse(result,403 if 'signature' in error else 400)



# Public music maker (anonymous preview/song flow) ----------------------------
_PUBLIC_MUSIC_RATE={}
_PUBLIC_LYRICS_RATE={}

@app.post('/api/music/public/lyrics')
async def public_music_lyrics(req: Request):
    """Create editable lyrics and an English production prompt from a plain brief."""
    import time as _time, re as _re
    ip=(req.headers.get('x-forwarded-for') or req.client.host or 'unknown').split(',')[0].strip()
    now=_time.time(); hist=[t for t in _PUBLIC_LYRICS_RATE.get(ip,[]) if now-t<3600]
    if len(hist)>=12:return JSONResponse({'ok':False,'error':'Text generation limit for this hour reached'},429)
    b=await req.json(); idea=str(b.get('idea') or '').strip()[:3000]
    if len(idea)<5:return JSONResponse({'ok':False,'error':'Describe what the song should be about'},400)
    genre=str(b.get('genre') or 'Современный поп')[:80]; mood=str(b.get('mood') or 'Тёплое')[:80]
    language=str(b.get('language') or 'Русский')[:60]; voice=str(b.get('voice') or 'Автоматически')[:60]
    keywords=str(b.get('keywords') or '')[:800]
    try:duration=max(45,min(240,int(b.get('duration') or 120)))
    except Exception:duration=120
    system='''Ты — профессиональный музыкальный продюсер, редактор русских песен и prompt-инженер для MiniMax Music 2.6.
Твоя задача — превратить исходную просьбу автора в два строго разделённых поля:
lyrics — только текст, который должен быть исполнен вокалистом.
prompt — только музыкальные инструкции для MiniMax.

КРИТИЧЕСКИЕ ПРАВИЛА
Никогда не копируй весь запрос пользователя одновременно в lyrics и prompt.
Не помещай в lyrics слова «Название», «Текст песни», «Музыкальный промпт» и другие технические пояснения.
Не помещай текст песни в prompt.
Название песни не добавляй в lyrics, если автор отдельно не попросил его спеть.
Не меняй сюжет, смысл, юмор, имена и ключевые фразы автора.
Можно аккуратно исправлять грамматику, ритм, неудачные окончания и длину строк.
Если пользователь уже передал отдельные master.lyrics и master.prompt, используй именно их, а не сырой текст сообщения.

ПОДГОТОВКА РУССКОГО ВОКАЛА
Восстанови букву ё во всех необходимых словах: всё, идёт, смеётся, поёт.
Проверь нормативное русское ударение.
На потенциально сложных, многосложных или неоднозначных словах поставь знак ударения U+0301 непосредственно после ударной гласной: туале́те, поря́док, душе́, фарфо́ровом, гармо́ния.
Не ставь знак ударения над ё: буква ё уже обозначает ударный слог.
Не расставляй ударения механически. Учитывай значение слова и контекст.
Разбивай длинные строки на короткие естественные вокальные фразы. Одна строка должна соответствовать одной пропеваемой фразе.
Сохраняй примерно одинаковую ритмическую длину соседних строк, особенно в припеве.
Если слово трудно произнести или спеть, сначала попробуй заменить его естественным синонимом без изменения смысла.

РАСТЯГИВАНИЕ ГЛАСНЫХ
Растягивай только ударную гласную. Используй дефисы, а не слитное повторение букв.
Правильно: туале́-е-е-те, душе́-е-е, люблю́-у-у.
Неправильно: туалеЕеете, душееее.
Не растягивай безударную гласную. Не делай больше одного заметного растяжения в одной строке.
Используй растяжения преимущественно в [Chorus], [Hook] или кульминации.
Если автор явно не просил вокальные растяжения, добавляй их только там, где они естественно усиливают припев.

СТРУКТУРА ПЕСНИ
Используй только теги [Intro], [Verse], [Pre Chorus], [Chorus], [Post Chorus], [Hook], [Bridge], [Interlude], [Build Up], [Break], [Inst], [Solo], [Outro].
Нормализуй [verse] в [Verse], [pre-chorus] в [Pre Chorus], [chorus] в [Chorus], [bridge] в [Bridge], [outro] в [Outro].

МУЗЫКАЛЬНЫЙ PROMPT
Создай самостоятельный prompt на английском языке, оптимизированный для MiniMax Music 2.6. Укажи жанр и поджанр, настроение, примерный BPM, тип и диапазон вокала, манеру исполнения, инструменты, развитие аранжировки, характер припева, качество сведения и требования к русскому произношению.
Если пользователь передал полный текст песни, не используй instrumental, sparse vocal, short interjections или vocals never dominating.
Для полноценной русской песни обязательно добавь: Native Russian lead vocal, complete performance of all supplied lyrics, correct lexical stress, clear diction, natural phrasing, intelligible pronunciation, no skipped lines, no spoken technical instructions.
Если есть растяжения, добавь: Respect the hyphenated vowel extensions in the lyrics as melodic sustained notes. Sustain only the marked stressed vowels and pronounce the remaining words naturally.
Не упоминай реальных исполнителей.

ПРОВЕРКА ПЕРЕД ОТВЕТОМ
Убедись, что lyrics содержит только пропеваемый текст и структурные теги, prompt содержит только музыкальные инструкции, название не попало в текст, русский текст использует ё, сложные слова имеют правильные ударения, растягиваются только ударные гласные, в тексте нет технических инструкций, prompt не противоречит полноценному вокалу, а результат укладывается в ограничения MiniMax Music 2.6.
Верни только валидный JSON без Markdown:
{"title":"Название песни","lyrics":"[Verse]\nПодготовленный текст песни...","prompt":"Optimized English music prompt...","pronunciation_notes":[{"original":"туалете","prepared":"туале́-е-е-те","reason":"Correct stress with melodic extension of the stressed vowel"}]}'''


    user=f'''Идея: {idea}\nЖанр: {genre}\nНастроение: {mood}\nЯзык: {language}\nГолос: {voice}\nДлительность: {duration} секунд\nОбязательные образы или слова: {keywords or 'нет'}'''
    try:
        import engine as E
        provider,model,_=E.route_model(C.DEFAULT_MODEL)
        raw=await _a.to_thread(E.complete,provider,model,[{'role':'system','content':system},{'role':'user','content':user}],6000)
        txt=_re.sub(r'^```(?:json)?\s*|\s*```$','',str(raw).strip(),flags=_re.S)
        try:out=json.loads(txt)
        except Exception:
            a=txt.find('{'); z=txt.rfind('}')
            if a<0 or z<=a:raise ValueError('bad response')
            out=json.loads(txt[a:z+1])
        lyrics=str(out.get('lyrics') or '').strip()[:3500]; prompt=str(out.get('prompt') or out.get('music_prompt') or out.get('music_prompt_en') or out.get('production_prompt') or '').strip()[:2000]
        if not lyrics or not prompt:raise ValueError('incomplete response')
        _PUBLIC_LYRICS_RATE[ip]=hist+[now]
        return JSONResponse({'ok':True,'title':str(out.get('title') or 'New Song')[:120],'hook':str(out.get('hook') or '')[:300],'lyrics':lyrics,'music_prompt':prompt,'music_prompt_en':prompt,'pronunciation_notes':list(out.get('pronunciation_notes') or [])[:20],'generation_variants':list(out.get('generation_variants') or [])[:4],'concept_ru':str(out.get('concept_ru') or '')[:500]})
    except Exception as ex:
        print(f'[music-lyrics] error {ex}',flush=True)
        return JSONResponse({'ok':False,'error':'Could not write the lyrics. Try clarifying your idea.'},502)

@app.post('/api/music/public/generate')
async def public_music_generate(req: Request):
    import time as _time, urllib.request as _ur, urllib.error as _ue
    ip=(req.headers.get('x-forwarded-for') or req.client.host or 'unknown').split(',')[0].strip()
    now=_time.time(); hist=[t for t in _PUBLIC_MUSIC_RATE.get(ip,[]) if now-t<3600]
    b=await req.json(); model=str(b.get('model') or 'ace')
    print(f'[music-public] start ip={ip} model={model}',flush=True)
    limits={'ace':20,'minimax':5,'eleven':2}
    if len(hist)>=limits.get(model,1):return JSONResponse({'ok':False,'error':'Test generation limit for this hour reached'},429)
    key=os.getenv('FAL_KEY','').strip()
    if not key:return JSONResponse({'ok':False,'error':'Music provider is temporarily not configured'},503)
    prompt=str(b.get('prompt') or '').strip()[:4000]
    lyrics=str(b.get('lyrics') or '').strip()[:12000]
    if not prompt:return JSONResponse({'ok':False,'error':'Describe the music style and mood'},400)
    try: duration=max(10,min(180,int(b.get('duration') or 30)))
    except Exception: duration=30
    if model=='ace':endpoint='fal-ai/ace-step/prompt-to-audio'; payload={'prompt':prompt+(("\nLyrics:\n"+lyrics) if lyrics else ''),'duration':duration}
    elif model=='minimax':
        if not lyrics:return JSONResponse({'ok':False,'error':'MiniMax songs require lyrics'},400)
        endpoint='fal-ai/minimax-music/v2.6'; payload={'prompt':prompt,'lyrics':lyrics,'duration':duration}
    elif model=='eleven':endpoint='fal-ai/elevenlabs/music'; payload={'prompt':prompt+((" Lyrics: "+lyrics) if lyrics else ''),'music_length_ms':duration*1000,'force_instrumental':not bool(lyrics),'output_format':'mp3_44100_128'}
    else:return JSONResponse({'ok':False,'error':'Unknown mode'},400)
    def run():
        headers={'Authorization':'Key '+key,'Content-Type':'application/json','Accept':'application/json'}
        def call(url,method='GET',data=None):
            rq=_ur.Request(url,headers=headers,method=method,data=(json.dumps(data).encode() if data is not None else None))
            with _ur.urlopen(rq,timeout=45) as rr:return json.loads(rr.read())
        base='https://queue.fal.run/'+endpoint; first=call(base,'POST',payload); rid=first.get('request_id')
        if not rid:raise RuntimeError('provider did not return request_id')
        sturl=first.get('status_url') or base+'/requests/'+rid+'/status'; resurl=first.get('response_url') or base+'/requests/'+rid
        deadline=_time.time()+300
        while _time.time()<deadline:
            st=call(sturl); state=st.get('status')
            if state=='COMPLETED':
                out=call(resurl); audio=out.get('audio') or out.get('audio_file'); url=audio.get('url') if isinstance(audio,dict) else audio
                if not url:raise RuntimeError('provider returned no audio')
                return {'audio_url':url,'request_id':rid,'model':model,'duration':duration}
            if state in ('FAILED','CANCELLED'):raise RuntimeError('provider '+str(state).lower())
            _time.sleep(2)
        raise RuntimeError('provider timeout')
    try:
        result=await _a.to_thread(run); _PUBLIC_MUSIC_RATE[ip]=hist+[now]; print(f"[music-public] complete model={model} request={result.get('request_id')}",flush=True); return JSONResponse({'ok':True,**result})
    except _ue.HTTPError as ex: print(f'[music-public] provider HTTP {ex.code}',flush=True); return JSONResponse({'ok':False,'error':f'provider HTTP {ex.code}'},502)
    except Exception as ex: print(f'[music-public] error {ex}',flush=True); return JSONResponse({'ok':False,'error':str(ex)},502)


# Public promo landing maker --------------------------------------------------
_PUBLIC_PROMO_RATE={}

def _promo_rate(req: Request):
    import time as _time
    ip=(req.headers.get('x-forwarded-for') or req.client.host or 'unknown').split(',')[0].strip()
    now=_time.time(); hist=[t for t in _PUBLIC_PROMO_RATE.get(ip,[]) if now-t<3600]
    return ip,now,hist

@app.post('/api/promo/public/generate')
async def public_promo_generate(req: Request):
    ip,now,hist=_promo_rate(req)
    if len(hist)>=10:return JSONResponse({'ok':False,'error':'Generation limit for this hour reached'},429)
    try:
        import promo_flow as P
        result=await _a.to_thread(P.generate,await req.json())
        _PUBLIC_PROMO_RATE[ip]=hist+[now]
        return JSONResponse({'ok':True,**result})
    except ValueError as ex:return JSONResponse({'ok':False,'error':str(ex)},400)
    except Exception as ex:
        print(f'[promo-public] generation error {ex}',flush=True)
        return JSONResponse({'ok':False,'error':'Could not build the landing page. Please try again.'},502)

@app.post('/api/promo/public/refine')
async def public_promo_refine(req: Request):
    ip,now,hist=_promo_rate(req)
    if len(hist)>=10:return JSONResponse({'ok':False,'error':'Edit limit for this hour reached'},429)
    try:
        import promo_flow as P
        result=await _a.to_thread(P.refine,await req.json())
        _PUBLIC_PROMO_RATE[ip]=hist+[now]
        return JSONResponse({'ok':True,**result})
    except ValueError as ex:return JSONResponse({'ok':False,'error':str(ex)},400)
    except Exception as ex:
        print(f'[promo-public] refine error {ex}',flush=True)
        return JSONResponse({'ok':False,'error':'Could not apply the edit. Try phrasing it more briefly.'},502)

# Fal.ai music test console ---------------------------------------------------
@app.post('/api/admin/fal/music/generate')
async def admin_fal_music_generate(req: Request):
    if not _admin_ok(req):
        return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import time as _time, urllib.request as _ur, urllib.error as _ue
    b=await req.json()
    models={
        'cassetteai/music-generator':('CassetteAI/music-generator','prompt_duration'),
        'fal-ai/stable-audio-25/text-to-audio':('fal-ai/stable-audio-25/text-to-audio','stable'),
        'minimax/music-3':('fal-ai/minimax-music-3','minimax'),
    }
    model=str(b.get('model') or 'cassetteai/music-generator')
    if model not in models:return JSONResponse({'ok':False,'error':'model not allowed'},400)
    key=os.getenv('FAL_KEY','').strip()
    if not key:return JSONResponse({'ok':False,'error':'FAL_KEY is not configured'},503)
    prompt=str(b.get('prompt') or '').strip()[:4000]
    if not prompt:return JSONResponse({'ok':False,'error':'prompt is required'},400)
    try: duration=max(10,min(180,int(b.get('duration') or 30)))
    except Exception: duration=30
    endpoint,kind=models[model]
    payload={'prompt':prompt}
    if kind=='prompt_duration':payload['duration']=duration
    elif kind=='stable':payload['seconds_total']=duration
    else:
        lyrics=str(b.get('lyrics') or '').strip()[:12000]
        if not lyrics:return JSONResponse({'ok':False,'error':'lyrics are required for MiniMax Music 3'},400)
        payload.update({'lyrics':lyrics,'duration':duration})
    def run():
        headers={'Authorization':'Key '+key,'Content-Type':'application/json','Accept':'application/json'}
        def call(url,method='GET',data=None):
            req=_ur.Request(url,headers=headers,method=method,data=(json.dumps(data).encode() if data is not None else None))
            with _ur.urlopen(req,timeout=45) as r:return json.loads(r.read())
        base='https://queue.fal.run/'+endpoint
        first=call(base,'POST',payload); rid=first.get('request_id')
        if not rid: raise RuntimeError('Fal did not return request_id')
        status_url=first.get('status_url') or base+'/requests/'+rid+'/status'
        result_url=first.get('response_url') or base+'/requests/'+rid
        deadline=_time.time()+240
        while _time.time()<deadline:
            st=call(status_url)
            if st.get('status')=='COMPLETED':
                result=call(result_url)
                audio=result.get('audio_file') or result.get('audio')
                if isinstance(audio,dict): url=audio.get('url')
                else: url=audio
                if not url: raise RuntimeError('Fal completed without audio URL')
                return {'request_id':rid,'model':model,'audio_url':url,'raw_status':st.get('status')}
            if st.get('status') in ('FAILED','CANCELLED'):raise RuntimeError('Fal request '+str(st.get('status')).lower())
            _time.sleep(2)
        raise RuntimeError('Fal request timed out')
    try:return JSONResponse({'ok':True,**await _a.to_thread(run)})
    except _ue.HTTPError as ex:
        body=ex.read().decode(errors='replace')[:800]
        return JSONResponse({'ok':False,'error':f'Fal HTTP {ex.code}: {body}'},502)
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},502)

# Fabra V1.1 wallet + catalog admin -----------------------------------------
@app.get('/api/wallet')
def wallet_info(req: Request):
    import wallet as W
    u=_user(req)
    if not u:return JSONResponse({'ok':False,'error':'auth required'},401)
    return JSONResponse({'ok':True,'balance_rub':W.balance(u['user_id']),'entries':W.entries(u['user_id'],30)})

@app.post('/api/wallet/topup')
async def wallet_topup(req: Request):
    import commerce as M, uuid
    u=_user(req)
    if not u:return JSONResponse({'ok':False,'error':'auth required'},401)
    b=await req.json(); amount=float(b.get('amount_rub') or 0)
    if amount<100 or amount>100000:return JSONResponse({'ok':False,'error':'Top-up amount: from 100 to 100,000 ₽'},400)
    public=os.getenv('JOBLOCK_PUBLIC_URL','https://fabra.live').rstrip('/'); ref='TOP-'+uuid.uuid4().hex[:10]
    try:return JSONResponse(M.create_payment(ref,amount,public+'/account.html?topup=1',{'kind':'wallet_topup','user_id':u['user_id']},f'Аванс за цифровые услуги Fabra — {amount:.0f} ₽'))
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/checkout/balance')
async def checkout_balance(req: Request):
    import wallet as W, commerce as M, uuid
    u=_user(req)
    if not u:return JSONResponse({'ok':False,'error':'auth required'},401)
    b=await req.json(); slug=str(b.get('agent_slug') or '').strip(); text=str(b.get('text') or '').strip()
    try: quantity=max(1,min(50,int(b.get('quantity') or 1)))
    except Exception: quantity=1
    if not slug or not text:return JSONResponse({'ok':False,'error':'Select a service and describe your task'},400)
    if not _valid_quantity(slug,quantity):return JSONResponse({'ok':False,'error':'Invalid package size'},400)
    cc=db()
    try:
      with cc.cursor() as cur:
        cur.execute("SELECT code,status,title,price FROM agents WHERE slug=%s LIMIT 1",(slug,));ag=cur.fetchone()
        if not ag or ag.get('status')!='live':return JSONResponse({'ok':False,'error':'Service unavailable'},404)
        cfg=M.commerce(slug);
        try:
            import catalog_admin as CA
            card=CA.get(slug); configured=float(card.get('price_rub') or 0)
        except Exception: configured=0
        amount=float(configured or cfg.get('avg_price_rub') or ag.get('price') or 0)*quantity
        if W.balance(u['user_id'])+1e-9<amount:return JSONResponse({'ok':False,'error':'Insufficient balance'},400)
        num='BAL-'+uuid.uuid4().hex[:10];payload=json.dumps({'text':text,'files':[], 'quantity':quantity, 'staged_ids': [str(x) for x in (b.get('staged_ids') or [])][:10], 'master':_checkout_master(slug,b.get('master'))},ensure_ascii=False)
        cur.execute("INSERT INTO orders(number,source,job,agent_code,client,user_id,payload,amount,tokens,status,paid_at) VALUES(%s,'wallet',%s,%s,%s,%s,%s,%s,0,'paid',NOW())",(num,slug,ag['code'],u.get('email') or '',u['user_id'],payload,amount))
    finally:cc.close()
    try:
      W.spend(u['user_id'],amount,num)
      lc=db()
      try:
       with lc.cursor() as cur:cur.execute("INSERT IGNORE INTO financial_ledger(entry_key,order_number,kind,amount_rub,note) VALUES(%s,%s,'payment',%s,%s)",(f'{num}:wallet_payment',num,amount,'Оплата с баланса Fabra'))
      finally:lc.close()
    except Exception as ex:
      cc=db()
      try:
       with cc.cursor() as cur:cur.execute("UPDATE orders SET status='payment_failed' WHERE number=%s",(num,))
      finally:cc.close()
      return JSONResponse({'ok':False,'error':str(ex)},400)
    try:
      import engine as E, runner as R, threading
      ag2=E.find_agent(slug);E.init_order(num,'wallet',slug,ag2,{'client':u.get('email') or '','external_id':num,'title':slug,'description':text,'price':amount,'staged_ids':[str(x) for x in (b.get('staged_ids') or [])][:10],'master':_checkout_master(slug,b.get('master'))})
      if slug!='presentation-maker':threading.Thread(target=R.run_order,args=(num,),daemon=True).start()
    except Exception as ex:print('wallet runner start failed',ex,flush=True)
    return JSONResponse({'ok':True,'order_number':num,'amount_rub':amount,'balance_rub':W.balance(u['user_id'])})

def _flow_path(slug:str):
    import re as _re
    safe=_re.sub(r'[^a-z0-9_-]','',slug.lower())
    return C.DATA_DIR/'flow_presets'/(safe+'.json')

@app.get('/api/admin/flow-presets/{slug}')
def admin_flow_presets_get(slug:str, req:Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    p=_flow_path(slug)
    if not p.exists():return JSONResponse({'ok':True,'slug':slug,'title':'','items':[]})
    return JSONResponse({'ok':True,**json.loads(p.read_text(encoding='utf-8'))})

@app.put('/api/admin/flow-presets/{slug}')
async def admin_flow_presets_put(slug:str, req:Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    b=await req.json(); items=[]
    for x in (b.get('items') or []):
        if not isinstance(x,dict):continue
        items.append({'id':str(x.get('id') or '')[:100],'label':str(x.get('label') or '')[:180],'prompt':str(x.get('prompt') or '')[:8000],'negative_prompt':str(x.get('negative_prompt') or '')[:4000],'preview_url':str(x.get('preview_url') or '')[:500]})
    p=_flow_path(slug);p.parent.mkdir(parents=True,exist_ok=True);p.write_text(json.dumps({'slug':slug,'title':str(b.get('title') or '')[:180],'items':items},ensure_ascii=False,indent=2),encoding='utf-8')
    _invalidate_public_cache(slug)
    return JSONResponse({'ok':True,'slug':slug,'count':len(items)})

@app.get('/api/flow-presets/{slug}/preview/{filename}')
def flow_preview_file(slug:str,filename:str):
    import re as _re
    safe_slug=_re.sub(r'[^a-z0-9_-]','',slug.lower()); safe_file=_re.sub(r'[^a-zA-Z0-9_.-]','',filename)
    p=C.DATA_DIR/'flow_previews'/safe_slug/safe_file
    if not p.exists() or not p.is_file(): return JSONResponse({'ok':False,'error':'preview not found'},404)
    return FileResponse(str(p),media_type='image/jpeg',filename=p.name,headers={'Cache-Control':'public,max-age=86400'})

@app.post('/api/admin/flow-presets/{slug}/{item_id}/preview')
async def admin_flow_preset_preview(slug:str,item_id:str,req:Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import httpx, uuid
    p=_flow_path(slug)
    if not p.exists():return JSONResponse({'ok':False,'error':'flow not found'},404)
    d=json.loads(p.read_text(encoding='utf-8')); item=next((x for x in d.get('items',[]) if x.get('id')==item_id),None)
    if not item:return JSONResponse({'ok':False,'error':'preset not found'},404)
    if not C.XAI_API_KEY:return JSONResponse({'ok':False,'error':'XAI_API_KEY not configured'},500)
    kind='hairstyle reference thumbnail' if slug=='hair-style' else 'editorial photo-session style reference thumbnail'
    prompt=f"Create a square {kind}. Style concept: {item.get('label')}. {item.get('prompt')}. Show one polished adult model, clear face and visible styling, neutral studio background, no text, no watermark, no collage."
    try:
        async with httpx.AsyncClient(timeout=180) as client:
            r=await client.post('https://api.x.ai/v1/images/generations',headers={'Authorization':'Bearer '+C.XAI_API_KEY,'Content-Type':'application/json'},json={'model':'grok-imagine-image-2.0','prompt':prompt,'n':1,'aspect_ratio':'1:1'})
            r.raise_for_status(); data=r.json();url=((data.get('data') or [{}])[0]).get('url')
            if not url:return JSONResponse({'ok':False,'error':'Grok returned an empty response','provider_response':data},502)
            img=await client.get(url);img.raise_for_status()
    except httpx.HTTPStatusError as ex:
        detail=ex.response.text[:2000]
        print('[flow-preview grok error]',ex.response.status_code,detail,flush=True)
        return JSONResponse({'ok':False,'error':f'Grok HTTP {ex.response.status_code}','provider_status':ex.response.status_code,'provider_response':detail},502)
    except Exception as ex:
        print('[flow-preview error]',repr(ex),flush=True)
        return JSONResponse({'ok':False,'error':'Grok preview failed: '+str(ex)[:500]},502)
    out=C.DATA_DIR/'flow_previews'/slug;out.mkdir(parents=True,exist_ok=True);name=f'flow-{item_id}-{uuid.uuid4().hex[:8]}.jpg';(out/name).write_bytes(img.content)
    item['preview_url']=f'/portal/api/flow-presets/{slug}/preview/{name}';p.write_text(json.dumps(d,ensure_ascii=False,indent=2),encoding='utf-8')
    _invalidate_public_cache(slug)
    return JSONResponse({'ok':True,'preview_url':item['preview_url']})


@app.post('/api/admin/flow-presets/{slug}/{item_id}/preview-upload')
async def admin_flow_preset_preview_upload(slug:str,item_id:str,req:Request,file:UploadFile=File(...)):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import re as _re, base64, httpx, uuid
    p=_flow_path(slug)
    if not p.exists():return JSONResponse({'ok':False,'error':'flow not found'},404)
    d=json.loads(p.read_text(encoding='utf-8')); item=next((x for x in d.get('items',[]) if x.get('id')==item_id),None)
    if not item:return JSONResponse({'ok':False,'error':'preset not found'},404)
    mime=str(file.content_type or '')
    if mime not in ('image/jpeg','image/png','image/webp'):return JSONResponse({'ok':False,'error':'Upload JPG, PNG or WebP'},400)
    data=await file.read()
    if not data or len(data)>10*1024*1024:return JSONResponse({'ok':False,'error':'File is empty or exceeds 10 MB'},400)
    if not C.XAI_API_KEY:return JSONResponse({'ok':False,'error':'XAI_API_KEY not configured'},500)
    import subprocess
    try:
        normalized=subprocess.run(['ffmpeg','-v','error','-i','pipe:0','-frames:v','1','-f','image2pipe','-vcodec','mjpeg','-q:v','6','pipe:1'],input=data,capture_output=True,timeout=15)
        if normalized.returncode==0 and normalized.stdout:
            data=normalized.stdout; mime='image/jpeg'
    except Exception: pass
    prompt='Преобразуй загруженное фото в референс-превью варианта. '+str(item.get('preview_prompt') or item.get('prompt') or item.get('label') or '')+'. Сохрани лицо и естественность, покажи только результат прически/образа, без текста и водяных знаков.'
    body={'model':'grok-imagine-image-2.0','prompt':prompt,'image':{'url':'data:'+mime+';base64,'+base64.b64encode(data).decode('ascii'),'type':'image_url'}}
    try:
        async with httpx.AsyncClient(timeout=180) as client:
            r=await client.post('https://api.x.ai/v1/images/edits',headers={'Authorization':'Bearer '+C.XAI_API_KEY,'Content-Type':'application/json'},json=body);r.raise_for_status();out=r.json();url=((out.get('data') or [{}])[0]).get('url')
            if not url:return JSONResponse({'ok':False,'error':'Grok did not return an image'},502)
            img=await client.get(url);img.raise_for_status()
    except httpx.HTTPStatusError as ex:
        detail=ex.response.text[:2000]; print('[flow-upload grok error]',ex.response.status_code,detail,flush=True)
        return JSONResponse({'ok':False,'error':f'Grok HTTP {ex.response.status_code}','provider_status':ex.response.status_code,'provider_response':detail},502)
    except Exception as ex:
        print('[flow-upload error]',repr(ex),flush=True)
        return JSONResponse({'ok':False,'error':'Grok preview failed: '+str(ex)[:500]},502)
    safe=_re.sub(r'[^a-zA-Z0-9_-]','',item_id)[:100] or 'preset';dest=C.DATA_DIR/'flow_previews'/slug;dest.mkdir(parents=True,exist_ok=True);dst=dest/f'flow-{safe}-{uuid.uuid4().hex[:8]}.jpg';dst.write_bytes(img.content)
    item['preview_url']=f'/portal/api/flow-presets/{slug}/preview/{dst.name}';p.write_text(json.dumps(d,ensure_ascii=False,indent=2),encoding='utf-8')
    _invalidate_public_cache(slug)
    return JSONResponse({'ok':True,'preview_url':item['preview_url']})


@app.get('/api/admin/catalog')
def admin_catalog(req: Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import engine as E, catalog_admin as CA, cover_studio as CS
    rows=[]
    agents=E.list_agents(only_live=False)
    settings={x['agent_slug']:x for x in CA.all_settings()}
    cover_map=CS.active_map([a.get('slug') for a in agents])
    for a in agents:
      slug=a.get('slug')
      x=dict(settings.get(slug) or {'agent_slug':slug,'visible':1,'deleted':0,'sort_order':100,'card_title':'','card_subtitle':'','price_rub':0,'price_prefix':'от','badge':'','cover_fit':'cover','card_size':'normal'})
      if int(x.get('deleted') or 0): continue
      x.update({'title':a.get('title') or slug,'status':a.get('status'),'base_price':float(a.get('price') or 0),'cover_url':cover_map.get(slug,'')})
      for _k in ('created','updated'):
        if hasattr(x.get(_k),'isoformat'): x[_k]=x[_k].isoformat(timespec='seconds')
      rows.append(x)
    rows.sort(key=lambda x:(int(x.get('sort_order') or 100),x.get('title') or ''))
    flows=[
      {'key':'native','title':'Обычный чат','description':'Свободный диалог без общего media-flow'},
      {'key':'media-preset','title':'Фото → вариант → генерация','description':'Единый flow для нейро-фото, интерьера, ландшафта, причесок и реставрации'},
      {'key':'media-upload','title':'Фото → генерация','description':'Загрузка исходника и запуск без выбора образа'},
      {'key':'logo-media','title':'Логотип','description':'Название и описание → генерация логотипа'},
    ]
    return JSONResponse({'ok':True,'rows':rows,'flows':flows})

@app.put('/api/admin/catalog/{slug}')
async def admin_catalog_save(slug:str,req:Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import catalog_admin as CA
    try:
        settings=CA.save(slug,await req.json())
        _invalidate_public_cache(slug)
        for k,v in list(settings.items()):
            if hasattr(v,'isoformat'): settings[k]=v.isoformat(timespec='seconds')
        return JSONResponse({'ok':True,'settings':settings})
    except Exception as ex:
        print('admin catalog save failed:',slug,repr(ex),flush=True)
        return JSONResponse({'ok':False,'error':str(ex)[:240]},500)

@app.delete('/api/admin/catalog/{slug}')
def admin_catalog_delete(slug: str, req: Request):
    """Permanently remove an agent from the active server catalog/runtime.
    A compressed runtime backup is retained under DATA_DIR/deleted-agents.
    """
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import re as _re, shutil as _shutil, time as _time
    if not _re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', slug or ''):
        return JSONResponse({'ok':False,'error':'invalid slug'},400)
    runtime=C.DATA_DIR/'agents'/slug
    archive_root=C.DATA_DIR/'deleted-agents'; archive_root.mkdir(parents=True,exist_ok=True)
    stamp=_time.strftime('%Y%m%d-%H%M%S')
    backup=archive_root/f'{stamp}-{slug}'
    if runtime.exists():
        _shutil.copytree(runtime,backup)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('DELETE FROM agent_catalog_settings WHERE agent_slug=%s',(slug,))
            cur.execute('DELETE FROM agent_versions WHERE agent_slug=%s',(slug,))
            cur.execute('DELETE FROM agents WHERE slug=%s',(slug,))
    finally:c.close()
    if runtime.exists(): _shutil.rmtree(runtime)
    _invalidate_public_cache(slug)
    return JSONResponse({'ok':True,'slug':slug,'backup_path':str(backup) if backup.exists() else ''})


@app.post('/api/admin/cover/{slug}/edit')
async def admin_cover_edit(slug:str,req:Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import cover_studio as CS
    form=await req.form(); up=form.get('image'); prompt=str(form.get('prompt') or ''); quality=str(form.get('quality') or 'low'); aspect=str(form.get('aspect_ratio') or '16:9')
    if not up:return JSONResponse({'ok':False,'error':'Upload an image'},400)
    raw=await up.read()
    if len(raw)>15*1024*1024:return JSONResponse({'ok':False,'error':'Image exceeds 15 MB'},400)
    try:return JSONResponse(CS.edit_from_bytes(slug,raw,getattr(up,'content_type','image/jpeg'),prompt,quality,aspect))
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.get('/api/admin/wallets')
def admin_wallets(req:Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    c=db()
    try:
      with c.cursor() as cur:cur.execute("SELECT u.user_id,u.email,u.display_name,COALESCE(w.balance_rub,0) balance_rub,u.created FROM users u LEFT JOIN user_wallets w ON w.user_id=u.user_id ORDER BY u.id DESC LIMIT 300");rows=cur.fetchall()
    finally:c.close()
    for r in rows:
      r['balance_rub']=float(r.get('balance_rub') or 0)
      if hasattr(r.get('created'),'isoformat'):r['created']=r['created'].isoformat(timespec='seconds')
    return JSONResponse({'ok':True,'rows':rows})

@app.post('/api/admin/wallets/{user_id}/adjust')
async def admin_wallet_adjust(user_id:str,req:Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import wallet as W
    b=await req.json()
    try:return JSONResponse(W.adjust(user_id,float(b.get('amount_rub') or 0),'admin_adjustment',note=str(b.get('note') or 'Корректировка администратором')))
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

# Fabra V1.4 Modular Admin ---------------------------------------------------
@app.get('/api/admin/dashboard')
def admin_dashboard(req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    c=db(); out={'ok':True}
    try:
      with c.cursor() as cur:
        cur.execute("SELECT COUNT(*) n FROM orders"); out['orders_total']=int(cur.fetchone()['n'])
        cur.execute("SELECT COUNT(*) n FROM orders WHERE status IN ('new','paid','running','awaiting_payment')"); out['orders_active']=int(cur.fetchone()['n'])
        cur.execute("SELECT COUNT(*) n FROM users"); out['users_total']=int(cur.fetchone()['n'])
        cur.execute("SELECT COALESCE(SUM(balance_rub),0) n FROM user_wallets"); out['wallet_total_rub']=float(cur.fetchone()['n'] or 0)
        cur.execute("SELECT COALESCE(SUM(amount_rub),0) n FROM payments WHERE status='succeeded'"); out['revenue_rub']=float(cur.fetchone()['n'] or 0)
        cur.execute("SELECT COUNT(*) n FROM payments WHERE status='pending'"); out['payments_pending']=int(cur.fetchone()['n'])
        cur.execute("SELECT number,job,status,amount,created FROM orders ORDER BY id DESC LIMIT 12"); rows=cur.fetchall()
    finally:c.close()
    for r in rows:
      r['amount']=float(r.get('amount') or 0)
      if hasattr(r.get('created'),'isoformat'): r['created']=r['created'].isoformat(timespec='seconds')
    out['recent_orders']=rows
    return JSONResponse(out)

@app.get('/api/admin/orders')
def admin_orders(req: Request, q: str='', status: str='', limit: int=200):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    limit=max(1,min(int(limit or 200),500)); where=[]; args=[]
    if status: where.append('o.status=%s'); args.append(status)
    if q:
      like='%'+q+'%'; where.append('(o.number LIKE %s OR o.job LIKE %s OR o.client LIKE %s OR u.email LIKE %s)'); args += [like,like,like,like]
    sql="SELECT o.number,o.job,o.client,o.user_id,o.amount,o.tokens,o.status,o.created,u.email FROM orders o LEFT JOIN users u ON u.user_id=o.user_id"+((' WHERE '+' AND '.join(where)) if where else '')+" ORDER BY o.id DESC LIMIT %s"; args.append(limit)
    c=db()
    try:
      with c.cursor() as cur: cur.execute(sql,tuple(args)); rows=cur.fetchall()
    finally:c.close()
    for r in rows:
      r['amount']=float(r.get('amount') or 0)
      if hasattr(r.get('created'),'isoformat'):r['created']=r['created'].isoformat(timespec='seconds')
    return JSONResponse({'ok':True,'rows':rows})

@app.get('/api/admin/users')
def admin_users(req: Request, q: str='', limit: int=300):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    limit=max(1,min(int(limit or 300),500)); args=[]; where=''
    if q:
      like='%'+q+'%'; where=' WHERE (u.email LIKE %s OR u.display_name LIKE %s)'; args=[like,like]
    sql=f"""SELECT u.user_id,u.email,u.display_name,u.status,u.created,u.last_login_at,COALESCE(w.balance_rub,0) balance_rub,COUNT(o.id) orders_count
              FROM users u LEFT JOIN user_wallets w ON w.user_id=u.user_id LEFT JOIN orders o ON o.user_id=u.user_id
              {where} GROUP BY u.id,u.user_id,u.email,u.display_name,u.status,u.created,u.last_login_at,w.balance_rub ORDER BY u.id DESC LIMIT %s"""; args.append(limit)
    c=db()
    try:
      with c.cursor() as cur:cur.execute(sql,tuple(args));rows=cur.fetchall()
    finally:c.close()
    for r in rows:
      r['balance_rub']=float(r.get('balance_rub') or 0);r['orders_count']=int(r.get('orders_count') or 0)
      for k in ('created','last_login_at'):
        if hasattr(r.get(k),'isoformat'):r[k]=r[k].isoformat(timespec='seconds')
    return JSONResponse({'ok':True,'rows':rows})

@app.get('/api/admin/payments')
def admin_payments(req: Request, q: str='', status: str='', limit: int=300):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    limit=max(1,min(int(limit or 300),500)); where=[];args=[]
    if status: where.append('p.status=%s');args.append(status)
    if q:
      like='%'+q+'%';where.append('(p.payment_id LIKE %s OR p.order_number LIKE %s OR u.email LIKE %s)');args += [like,like,like]
    sql="SELECT p.payment_id,p.order_number,p.provider,p.amount_rub,p.status,p.created,p.updated,u.email FROM payments p LEFT JOIN orders o ON o.number=p.order_number LEFT JOIN users u ON u.user_id=o.user_id"+((' WHERE '+' AND '.join(where)) if where else '')+" ORDER BY p.id DESC LIMIT %s";args.append(limit)
    c=db()
    try:
      with c.cursor() as cur:cur.execute(sql,tuple(args));rows=cur.fetchall()
    finally:c.close()
    for r in rows:
      r['amount_rub']=float(r.get('amount_rub') or 0)
      for k in ('created','updated'):
        if hasattr(r.get(k),'isoformat'):r[k]=r[k].isoformat(timespec='seconds')
    return JSONResponse({'ok':True,'rows':rows})

@app.get('/api/admin/wallet-entries')
def admin_wallet_entries(req: Request, limit: int=200):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    limit=max(1,min(int(limit or 200),500));c=db()
    try:
      with c.cursor() as cur:cur.execute("SELECT e.*,u.email FROM wallet_entries e LEFT JOIN users u ON u.user_id=e.user_id ORDER BY e.id DESC LIMIT %s",(limit,));rows=cur.fetchall()
    finally:c.close()
    for r in rows:
      for k in ('amount_rub','balance_after_rub'):r[k]=float(r.get(k) or 0)
      if hasattr(r.get('created'),'isoformat'):r['created']=r['created'].isoformat(timespec='seconds')
    return JSONResponse({'ok':True,'rows':rows})

@app.get('/api/admin/logs')
def admin_logs(req: Request, q: str='', source: str='', limit: int=400):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'admin auth required'},401)
    limit=max(1,min(int(limit or 400),1000));where=[];args=[]
    if source:where.append('source=%s');args.append(source)
    if q:
      like='%'+q+'%';where.append('(order_number LIKE %s OR event_type LIKE %s OR label LIKE %s)');args += [like,like,like]
    sql="SELECT order_number,event_type,label,source,visibility,created FROM job_events"+((' WHERE '+' AND '.join(where)) if where else '')+" ORDER BY id DESC LIMIT %s";args.append(limit)
    c=db()
    try:
      with c.cursor() as cur:cur.execute(sql,tuple(args));rows=cur.fetchall()
    finally:c.close()
    for r in rows:
      if hasattr(r.get('created'),'isoformat'):r['created']=r['created'].isoformat(timespec='seconds')
    return JSONResponse({'ok':True,'rows':rows})

# --- Fabra V1.7 Agent Runtime / Scenario Studio ----------------------------
@app.get('/api/admin/runtime/{slug}')
def admin_runtime_get(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    import engine as _E
    ag=_E.find_agent(slug)
    if not ag: return JSONResponse({'ok':False,'error':'agent not found'},404)
    pkg=ag.get('package') or {}
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT scenario_id,name,trigger_json,graph_json,active,version,updated FROM agent_scenarios WHERE agent_slug=%s ORDER BY id DESC',(slug,)); scenarios=cur.fetchall() or []
            cur.execute('SELECT chunk_id,title,source,tags,active,LEFT(content,500) content,updated FROM agent_knowledge WHERE agent_slug=%s ORDER BY id DESC LIMIT 200',(slug,)); knowledge=cur.fetchall() or []
            cur.execute('SELECT run_id,order_number,backend,status,turns,created FROM agent_runtime_runs WHERE agent_slug=%s ORDER BY id DESC LIMIT 100',(slug,)); runs=cur.fetchall() or []
    finally:c.close()
    for r in scenarios:
        for k in ('trigger_json','graph_json'):
            try:r[k[:-5] if k.endswith('_json') else k]=json.loads(r.get(k) or '{}')
            except Exception:r[k[:-5] if k.endswith('_json') else k]={}
    return {'ok':True,'slug':slug,'runtime':pkg.get('runtime') or {},'tools':((pkg.get('tools') or {}).get('allow') or []),'routing':pkg.get('routing') or {},'scenarios':scenarios,'knowledge':knowledge,'runs':runs}

@app.post('/api/admin/runtime/{slug}/scenario')
async def admin_runtime_scenario_save(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    import uuid
    b=await req.json(); sid=str(b.get('scenario_id') or ('SC-'+uuid.uuid4().hex[:10])); name=str(b.get('name') or 'Сценарий')[:220]
    trigger=b.get('trigger') if isinstance(b.get('trigger'),dict) else {}; graph=b.get('graph') if isinstance(b.get('graph'),dict) else {}
    active=1 if b.get('active',True) else 0
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('INSERT INTO agent_scenarios(scenario_id,agent_slug,name,trigger_json,graph_json,active) VALUES(%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE name=VALUES(name),trigger_json=VALUES(trigger_json),graph_json=VALUES(graph_json),active=VALUES(active),version=version+1',(sid,slug,name,json.dumps(trigger,ensure_ascii=False),json.dumps(graph,ensure_ascii=False),active))
    finally:c.close()
    return {'ok':True,'scenario_id':sid}

@app.post('/api/admin/runtime/{slug}/knowledge')
async def admin_runtime_knowledge_save(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    import uuid
    b=await req.json(); cid=str(b.get('chunk_id') or ('KB-'+uuid.uuid4().hex[:10])); title=str(b.get('title') or '')[:220]; content=str(b.get('content') or '').strip()
    if not content:return JSONResponse({'ok':False,'error':'content required'},400)
    source=str(b.get('source') or 'admin')[:500]; tags=str(b.get('tags') or '')[:500]; active=1 if b.get('active',True) else 0
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('INSERT INTO agent_knowledge(chunk_id,agent_slug,title,content,source,tags,active) VALUES(%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE title=VALUES(title),content=VALUES(content),source=VALUES(source),tags=VALUES(tags),active=VALUES(active)',(cid,slug,title,content,source,tags,active))
    finally:c.close()
    return {'ok':True,'chunk_id':cid}

@app.delete('/api/admin/runtime/scenario/{scenario_id}')
def admin_runtime_scenario_delete(scenario_id: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    c=db()
    try:
        with c.cursor() as cur: cur.execute('UPDATE agent_scenarios SET active=0 WHERE scenario_id=%s',(scenario_id,))
    finally:c.close()
    return {'ok':True}

@app.delete('/api/admin/runtime/knowledge/{chunk_id}')
def admin_runtime_knowledge_delete(chunk_id: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    c=db()
    try:
        with c.cursor() as cur: cur.execute('UPDATE agent_knowledge SET active=0 WHERE chunk_id=%s',(chunk_id,))
    finally:c.close()
    return {'ok':True}

@app.put('/api/admin/runtime/{slug}/settings')
async def admin_runtime_settings_put(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    import yaml, engine as _E
    b=await req.json(); p=_E.AGENTS_DIR/slug/'agent.yaml'
    if not p.exists(): return JSONResponse({'ok':False,'error':'agent.yaml not found'},404)
    data=yaml.safe_load(p.read_text(encoding='utf-8')) or {}; rt=data.get('runtime') or {}
    if 'backend' in b: rt['backend']=str(b.get('backend') or 'native-v2')
    if 'mode' in b: rt['mode']=str(b.get('mode') or 'agentic')
    if 'max_turns' in b: rt['max_turns']=max(1,min(20,int(b.get('max_turns') or 8)))
    if 'memory' in b: rt['memory']=bool(b.get('memory'))
    if 'rag' in b: rt['rag']=bool(b.get('rag'))
    if 'planner_class' in b: rt['planner_class']=str(b.get('planner_class') or 'standard')
    data['runtime']=rt; p.write_text(yaml.safe_dump(data,allow_unicode=True,sort_keys=False),encoding='utf-8')
    return {'ok':True,'runtime':rt}


# --- Fabra V1.8 Agent Studio / Portable Agent Packs -------------------------
@app.get('/api/admin/agent-studio/{slug}')
def admin_agent_studio(slug: str, req: Request, pack_id: str=''):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    try:
        import agent_pack as AP, yaml
        root=AP.candidate_root(slug,pack_id) if pack_id else AP.bootstrap(slug)
        manifest=yaml.safe_load((root/'manifest.yaml').read_text(encoding='utf-8')) or {}
        import agent_factory as _AF, yaml as _yaml
        pkg=_AF.validate_package(_yaml.safe_load((root/'agent.yaml').read_text(encoding='utf-8')) or {})
        c=db()
        try:
            with c.cursor() as cur:
                cur.execute('SELECT run_id,order_number,backend,status,turns,trace_json,created FROM agent_runtime_runs WHERE agent_slug=%s ORDER BY id DESC LIMIT 30',(slug,)); runs=cur.fetchall() or []
        finally:c.close()
        for r in runs:
            try:r['trace']=json.loads(r.pop('trace_json') or '[]')
            except Exception:r['trace']=[]
            if hasattr(r.get('created'),'isoformat'):r['created']=r['created'].isoformat(timespec='seconds')
        return {'ok':True,'slug':slug,'pack_id':pack_id,'manifest':manifest,'package':pkg,'files':AP.files(slug,root),'versions':AP.versions(slug),'runs':runs}
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.get('/api/admin/agent-studio/{slug}/file')
def admin_agent_studio_file(slug: str, req: Request, path: str, pack_id: str=''):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    try:
        import agent_pack as AP
        root=AP.candidate_root(slug,pack_id) if pack_id else AP.bootstrap(slug)
        return {'ok':True,'slug':slug,'pack_id':pack_id,'path':path,'text':AP.read_file(slug,path,root)}
    except FileNotFoundError:return JSONResponse({'ok':False,'error':'file not found'},404)
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.put('/api/admin/agent-studio/{slug}/file')
async def admin_agent_studio_file_put(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    try:
        import agent_pack as AP
        b=await req.json(); pack_id=str(b.get('pack_id') or ''); root=AP.candidate_root(slug,pack_id) if pack_id else AP.bootstrap(slug)
        return {'ok':True,**AP.write_file(slug,str(b.get('path') or ''),str(b.get('text') or ''),root)}
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.get('/api/admin/agent-studio/{slug}/export')
def admin_agent_studio_export(slug: str, req: Request, pack_id: str=''):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    try:
        import agent_pack as AP
        root=AP.candidate_root(slug,pack_id) if pack_id else AP.bootstrap(slug)
        blob=AP.zip_bytes(slug,root)
        name=f'{slug}.agent.zip' if not pack_id else f'{slug}.{pack_id}.agent.zip'
        return Response(content=blob,media_type='application/zip',headers={'Content-Disposition':f'attachment; filename="{name}"'})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/admin/agent-studio/import')
async def admin_agent_studio_import(req: Request, file: UploadFile=File(...), note: str=Form('imported Agent Pack')):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    try:
        import agent_pack as AP
        blob=await file.read()
        return {'ok':True,**AP.import_candidate(blob,note)}
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/admin/agent-studio/{slug}/candidate')
async def admin_agent_studio_candidate(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    try:
        import agent_pack as AP
        b=await req.json(); return {'ok':True,**AP.create_candidate(slug,str(b.get('note') or 'candidate from production'))}
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/admin/agent-studio/{slug}/test')
async def admin_agent_studio_test(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    try:
        import agent_pack as AP
        b=await req.json(); pack_id=str(b.get('pack_id') or ''); root=AP.candidate_root(slug,pack_id) if pack_id else AP.bootstrap(slug)
        return {'ok':True,'result':AP.validate_root(slug,root)}
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/admin/agent-studio/{slug}/publish')
async def admin_agent_studio_publish(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    try:
        import agent_pack as AP
        b=await req.json(); pack_id=str(b.get('pack_id') or '')
        if not pack_id:return JSONResponse({'ok':False,'error':'pack_id required'},400)
        result=AP.publish(slug,pack_id)
        _invalidate_public_cache(slug)
        return result
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/admin/agent-studio/{slug}/clone')
async def admin_agent_studio_clone(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    try:
        import agent_pack as AP
        b=await req.json(); result=AP.clone_agent(slug,str(b.get('slug') or ''),str(b.get('title') or ''))
        _invalidate_public_cache()
        return result
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

@app.post('/api/admin/agent-studio/{slug}/rollback')
async def admin_agent_studio_rollback(slug: str, req: Request):
    if not _admin_ok(req): return JSONResponse({'ok':False,'error':'unauthorized'},401)
    try:
        import agent_pack as AP
        b=await req.json(); pack_id=str(b.get('pack_id') or '')
        if not pack_id:return JSONResponse({'ok':False,'error':'pack_id required'},400)
        result=AP.rollback(slug,pack_id)
        _invalidate_public_cache(slug)
        return result
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},400)

# inserted route code
RECRAFT_DEMO_HITS = {}

@app.post('/api/recraft-demo/generate')
async def recraft_demo_generate(req: Request):
    import base64, binascii, time, uuid
    from pathlib import Path
    import httpx
    ip=(req.client.host if req.client else 'unknown')
    now=time.time(); hist=[t for t in RECRAFT_DEMO_HITS.get(ip,[]) if now-t<3600]
    if len(hist)>=5:
        return JSONResponse({'ok':False,'error':'Demo limit: 5 generations per IP per hour'},429)
    try: b=await req.json()
    except Exception: return JSONResponse({'ok':False,'error':'Invalid JSON'},400)
    models={'recraft/recraft-v4.1-vector':(0.08,'svg'),'recraft/recraft-v4.1-pro':(0.21,'png')}
    model=str(b.get('model') or '')
    if model not in models:return JSONResponse({'ok':False,'error':'Model not allowed'},400)
    prompt=str(b.get('prompt') or '').strip()
    if not prompt:return JSONResponse({'ok':False,'error':'Prompt must not be empty'},400)
    if len(prompt)>3000:return JSONResponse({'ok':False,'error':'Prompt is limited to 3000 characters'},400)
    ratio=str(b.get('aspect_ratio') or '1:1')
    if ratio not in {'1:1','2:3','3:2','3:4','4:3','4:5','5:4','9:16','16:9','21:9'}:ratio='1:1'
    body={'model':model,'modalities':['image'],'messages':[{'role':'user','content':prompt}],'image_config':{'aspect_ratio':ratio}}
    bg=str(b.get('background_rgb_color') or '')
    if bg=='transparent':
        if model!='recraft/recraft-v4.1-vector': return JSONResponse({'ok':False,'error':'Transparent background in this demo is available for Vector SVG only'},400)
        body['messages'][0]['content']='Transparent background, no full-canvas background rectangle, isolated subject. '+prompt
    if bg:
        try:
            vals=[int(x.strip()) for x in bg.split(',')]
            if len(vals)==3 and all(0<=x<=255 for x in vals):body['image_config']['background_rgb_color']=vals
        except Exception:pass
    key=C.OPENROUTER_KEY
    if not key:return JSONResponse({'ok':False,'error':'OPENROUTER_API_KEY is not configured'},503)
    started=time.time(); headers={'Authorization':'Bearer '+key,'Content-Type':'application/json','HTTP-Referer':C.OPENROUTER_SITE_URL,'X-Title':'Fabra Recraft Demo'}
    try:
        async with httpx.AsyncClient(timeout=180) as client:
            rr=await client.post('https://openrouter.ai/api/v1/chat/completions',headers=headers,json=body)
        if rr.status_code>=400:
            if rr.status_code==404 and 'zdr-violation-by-account' in rr.text:
                return JSONResponse({'ok':False,'error':'OpenRouter excluded Recraft due to ZDR. Disable Zero Data Retention for this key at https://openrouter.ai/settings/privacy or configure a direct RECRAFT_API_KEY on the server.'},502)
            return JSONResponse({'ok':False,'error':f'OpenRouter {rr.status_code}: {rr.text[:500]}'},502)
        data=rr.json(); choices=data.get('choices') or []; msg=(choices[0].get('message') or {}) if choices else {}
        images=msg.get('images') or []
        if not images:return JSONResponse({'ok':False,'error':'Provider did not return an image'},502)
        item=images[0]; url=((item.get('image_url') or {}).get('url') if isinstance(item,dict) else '') or (item.get('url') if isinstance(item,dict) else '')
        if not url or not url.startswith('data:image/'):
            return JSONResponse({'ok':False,'error':'Provider returned an unsupported image format'},502)
        head,payload=url.split(',',1); raw=base64.b64decode(payload)
        ext='svg' if 'svg' in head else ('webp' if 'webp' in head else 'png')
        root=C.DATA_DIR/'recraft-demo'; root.mkdir(parents=True,exist_ok=True)
        name=uuid.uuid4().hex+'.'+ext; (root/name).write_bytes(raw)
        RECRAFT_DEMO_HITS[ip]=hist+[now]
        return JSONResponse({'ok':True,'model':model,'price_usd':f'${models[model][0]:.2f}','elapsed_sec':round(time.time()-started,1),'url':f'/portal/api/recraft-demo/image/{name}'})
    except Exception as ex:
        return JSONResponse({'ok':False,'error':str(ex)[:500]},502)

@app.get('/api/recraft-demo/image/{name}')
def recraft_demo_image(name: str):
    import re
    from fastapi.responses import FileResponse
    if not re.fullmatch(r'[0-9a-f]{32}\.(?:svg|png|webp)',name):return JSONResponse({'ok':False,'error':'invalid image'},400)
    p=C.DATA_DIR/'recraft-demo'/name
    if not p.is_file():return JSONResponse({'ok':False,'error':'image not found'},404)
    return FileResponse(p,media_type={'svg':'image/svg+xml','png':'image/png','webp':'image/webp'}[p.suffix[1:]])


# iOS Builder AI flow routes

def _ios_json_from_text(raw):
    import json as _json, re as _re
    txt=str(raw or '').strip()
    txt=_re.sub(r'^```(?:json)?\s*|\s*```$', '', txt, flags=_re.S)
    try:return _json.loads(txt)
    except Exception:
        a,b=txt.find('{'),txt.rfind('}')
        if a>=0 and b>a:return _json.loads(txt[a:b+1])
        raise ValueError('AI did not return JSON')

async def _ios_openrouter(model, system, prompt, max_tokens=5000):
    import httpx
    key=C.OPENROUTER_KEY
    if not key: raise RuntimeError('OPENROUTER_API_KEY не настроен')
    headers={'Authorization':'Bearer '+key,'Content-Type':'application/json','HTTP-Referer':C.OPENROUTER_SITE_URL,'X-Title':'Fabra iOS Builder'}
    body={'model':model,'messages':[{'role':'system','content':system},{'role':'user','content':prompt}], 'temperature':0.25, 'max_tokens':max_tokens}
    async with httpx.AsyncClient(timeout=180) as client:
        r=await client.post('https://openrouter.ai/api/v1/chat/completions',headers=headers,json=body)
    if r.status_code>=400: raise RuntimeError(f'OpenRouter {r.status_code}: {r.text[:500]}')
    data=r.json(); choices=data.get('choices') or []
    if not choices: raise RuntimeError('OpenRouter не вернул ответ')
    content=(choices[0].get('message') or {}).get('content') or ''
    if isinstance(content,list): content=''.join(str(x.get('text') or '') if isinstance(x,dict) else str(x) for x in content)
    return str(content)

@app.post('/api/ios-builder/plan')
async def ios_builder_plan(req: Request):
    try:b=await req.json()
    except Exception:return JSONResponse({'ok':False,'error':'Invalid JSON'},400)
    idea=str(b.get('idea') or '').strip()[:3000]
    if not idea:return JSONResponse({'ok':False,'error':'Describe your app idea'},400)
    try:count=max(1,min(8,int(b.get('screen_count') or 4)))
    except Exception:count=4
    style=str(b.get('style') or 'premium')[:80]
    system='''Ты — senior product designer и iOS UX архитектор. Верни только валидный JSON без markdown. Спроектируй редактируемый iOS-прототип. Формат: {"app_name":"...","screens":[{"name":"...","bg":"#RRGGBB","items":[{"type":"text|button|card|glass|row|input|image|icon|chip|toggle|orb|progress|tabbar","x":0,"y":0,"w":100,"h":50,"text":"...","font":16,"weight":600,"color":"#RRGGBB","bg":"#RRGGBB","radius":12,"assetModel":"recraft/recraft-v4.1-vector","assetPrompt":"...","action":0}]}]}. Ровно нужное количество экранов. Координаты под iPhone 390x844, верхний safe area 47. All text in English. Не выдумывай функции вне идеи. У image всегда должен быть короткий assetPrompt на английском без текста внутри картинки.'''
    prompt=f'Идея приложения: {idea}\nСтиль: {style}\nКоличество экранов: {count}\nТребования: {b.get("design_requirements") or []}'
    try:
        data=_ios_json_from_text(await _ios_openrouter('openai/gpt-5.6-luna',system,prompt,6500))
        if not isinstance(data,dict) or not isinstance(data.get('screens'),list):raise ValueError('Некорректный план')
        data['screens']=data['screens'][:count]
        return JSONResponse({'ok':True,'plan':data,'model':'openai/gpt-5.6-luna'})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)[:700]},502)

@app.post('/api/ios-builder/review')
async def ios_builder_review(req: Request):
    try:b=await req.json()
    except Exception:return JSONResponse({'ok':False,'error':'Invalid JSON'},400)
    screens=b.get('screens') if isinstance(b.get('screens'),list) else []
    if not screens:return JSONResponse({'ok':False,'error':'No screens to review'},400)
    system='''Ты — строгий iOS design QA reviewer. Верни только JSON вида {"score":0,"note":"...","issues":["..."]}. Проверь композицию, safe area, контраст по указанным цветам, читаемость, иерархию, размеры touch targets минимум 44px, переполнения и последовательность flow. Оцени честно от 0 до 100. Keep the note short and in English.'''
    prompt='Задача: '+str(b.get('task') or '')+'\nСтруктура экранов и элементов:\n'+__import__('json').dumps(screens,ensure_ascii=False)[:30000]
    try:
        data=_ios_json_from_text(await _ios_openrouter('openai/gpt-5.6-luna',system,prompt,1200))
        score=max(0,min(100,int(data.get('score') or 0)))
        return JSONResponse({'ok':True,'score':score,'note':str(data.get('note') or '')[:1000],'issues':data.get('issues') if isinstance(data.get('issues'),list) else [],'model':'openai/gpt-5.6-luna'})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)[:700]},502)


# Context-aware presentation chat: state changes are explicit and auditable.
@app.post('/api/presentation/{number}/chat')
async def presentation_chat(number: str, req: Request):
    _,err=_presentation_access(req,number)
    if err:return err
    import presentation_flow as P
    b=await req.json(); instruction=str(b.get('instruction') or '').strip()[:3000]
    if not instruction:return JSONResponse({'ok':False,'error':'Describe what to change'},400)
    state=P.get_state(number)
    try:index=max(0,min(len(state.get('slides') or [])-1,int(b.get('active_slide') or 0)))
    except Exception:index=0
    current=(state.get('slides') or [])[index] if state.get('slides') else {}
    system='''Ты — живой редактор презентации в чате. Понимай контекст текущего шага и активного слайда. Верни только JSON без markdown: {"message":"короткий ответ пользователю","action":"edit_slide|add_slide|add_table|navigate|none","slide":{},"table":{},"new_slide":{}}. Не выдумывай факты. Если пользователь просит переписать/сделать короче — action edit_slide и заполни только изменяемые поля. Для таблицы action add_table и table={"title":"","rows":[["..."]]}; значения бери только из запроса или уже известного брифа. Для добавления слайда action add_slide и new_slide={"title":"","subtitle":"","bullets":[],"notes":"","layout":"content"}. Для вопроса о другом шаге action navigate и укажи navigate_step. Не возвращай служебные рассуждения.'''
    prompt='''Контекст:
Шаг: %s
Активный слайд: %s
Бриф: %s
Структура: %s
Текущий слайд: %s
Запрос пользователя: %s'''%(state.get('step'),index+1,json.dumps(state.get('brief') or {},ensure_ascii=False),json.dumps(state.get('outline') or [],ensure_ascii=False),json.dumps(current,ensure_ascii=False),instruction)
    try:
        raw=P._llm(number,system,prompt,2200); result=P._json(raw)
        if not isinstance(result,dict):raise ValueError('Некорректный ответ редактора')
        action=str(result.get('action') or 'none')
        if action=='edit_slide' and state.get('slides'):
            row=dict(current); patch=result.get('slide') if isinstance(result.get('slide'),dict) else {}
            for k in ('title','subtitle','bullets','notes','layout','chart','table'):
                if k in patch:row[k]=patch[k]
            cleaned=P.normalize({'slides':[row]})['slides']
            if cleaned:state['slides'][index]=cleaned[0]
        elif action=='add_table' and state.get('slides'):
            t=result.get('table') if isinstance(result.get('table'),dict) else {}
            rows=t.get('rows') if isinstance(t.get('rows'),list) else []
            state['slides'][index]['table']={'title':str(t.get('title') or '')[:180],'rows':[[str(c)[:180] for c in r[:6]] for r in rows[:8] if isinstance(r,list) and r]}
        elif action=='add_slide':
            n=result.get('new_slide') if isinstance(result.get('new_slide'),dict) else {}
            state.setdefault('slides',[]).append(P.normalize({'slides':[n]})['slides'][0] if P.normalize({'slides':[n]})['slides'] else {'title':'Новый слайд','subtitle':'','bullets':[],'notes':'','layout':'content'})
            state['active_slide']=len(state['slides'])-1; state['step']='slides'
        elif action=='navigate' and str(result.get('navigate_step') or '') in {'style','brief','outline','slides'}:
            state['step']=str(result.get('navigate_step'))
        state.setdefault('chat',[]).append({'role':'user','text':instruction})
        state['chat'].append({'role':'assistant','text':str(result.get('message') or 'Готово')[:1200],'slide':index})
        state=P.save_state(number,state)
        return JSONResponse({'ok':True,'state':state,'message':str(result.get('message') or 'Done'),'action':action})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)[:700]},502)


@app.get('/api/public-portfolio/{slug}/{case_id}/{kind}')
def public_portfolio_file(slug: str, case_id: str, kind: str):
    import re as _re
    from fastapi.responses import FileResponse
    if kind not in {'before','after'} or not _re.fullmatch(r'[A-Za-z0-9_-]{3,64}',case_id or ''):
        return JSONResponse({'ok':False,'error':'invalid portfolio file'},400)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT * FROM portfolio_cases WHERE case_id=%s AND agent_slug=%s AND active=1 LIMIT 1',(case_id,slug)); row=cur.fetchone()
            if not row:return JSONResponse({'ok':False,'error':'portfolio case not found'},404)
            import re as _r
            ref=str(row.get('before_url') if kind=='before' else (row.get('after_url') or row.get('artifact_url')) or '')
            wsid=''; rel=''
            m=_r.search(r'/jobs/([^/]+)/inputs/([^/?]+)$',ref)
            if m:
                cur.execute('SELECT workspace_id FROM workspaces WHERE order_number=%s LIMIT 1',(m.group(1),)); w=cur.fetchone(); wsid=(w or {}).get('workspace_id') or ''; rel='uploads/'+m.group(2)
            else:
                m=_r.search(r'/jobs/[^/]+/artifacts/([^/?]+)',ref)
                if m:
                    cur.execute('SELECT workspace_id,path FROM artifacts WHERE artifact_id=%s LIMIT 1',(m.group(1),)); a=cur.fetchone(); wsid=(a or {}).get('workspace_id') or ''; rel=(a or {}).get('path') or ''
    finally:c.close()
    if not wsid or not rel or '..' in rel:
        return JSONResponse({'ok':False,'error':'portfolio asset unavailable'},404)
    from pathlib import Path as _Path
    _rel=_Path(rel)
    if _rel.is_absolute():
        try: rel=str(_rel.relative_to(C.DATA_DIR/'workspaces'/wsid))
        except Exception: return JSONResponse({'ok':False,'error':'portfolio asset unavailable'},404)
    path=C.DATA_DIR/'workspaces'/wsid/rel
    if not path.is_file():return JSONResponse({'ok':False,'error':'portfolio asset unavailable'},404)
    return FileResponse(path,media_type=None)

def _parser_authorized(req: Request) -> bool:
    import hmac, os
    expected=os.getenv('FABRA_PARSER_TOKEN','').strip()
    supplied=str(req.headers.get('x-fabra-parser-token') or '').strip()
    if not expected or not supplied:return False
    return hmac.compare_digest(supplied,expected)

def _parser_guard(req: Request):
    if not _parser_authorized(req):return JSONResponse({'ok':False,'error':'parser auth required'},401)
    return None



# Заказ, созданный проектом, а не персоной каталога. Поле обязательное,
# но персоны за ним не стоит — отсюда честное имя, а не выдуманный slug.
_WIN_AGENT_CODE = 'win-exec'


def _ensure_order_for_project(pid, p):
    """Создать заказ для проекта, если его ещё нет, и вернуть номер.

    Раньше заказ создавался только в одном старом пути ingest, поэтому
    проект, переданный в работу вручную, оставался без заказа — и
    результат работы некуда было доставить клиенту.
    """
    import hashlib as _h
    src = str(p.get('source') or '').lower()
    ext = str(p.get('external_id') or '')
    if not ext:
        return ''
    number = ('%s-%s' % (src[:2].upper(),
                         _h.sha1(('%s:%s' % (src, ext)).encode()).hexdigest()[:8])).upper()
    # цена из MySQL приходит Decimal; в JSON он не сериализуется
    try:
        p = dict(p)
        p['price'] = float(p.get('price') or 0)
    except Exception:
        pass
    payload = {
        'external_id': ext,
        'project_id': pid,
        'title': str(p.get('title') or '')[:300],
        'description': str(p.get('description') or '')[:4000],
        'url': str(p.get('project_url') or ''),
        'price': float(p.get('price') or 0),
    }
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute(
                "INSERT INTO orders "
                "(number,source,job,agent_code,client,payload,amount,tokens,status) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,0,'queued') "
                "ON DUPLICATE KEY UPDATE id=LAST_INSERT_ID(id)",
                (number, src, str(p.get('title') or '')[:120], _WIN_AGENT_CODE,
                 str(p.get('client') or ''), json.dumps(payload, ensure_ascii=False),
                 float(p.get('price') or 0)))
        c.commit()
        with c.cursor() as cur:
            cur.execute("UPDATE market_projects SET order_number=%s WHERE id=%s",
                        (number, pid))
        c.commit()
    finally:
        c.close()
    return number


# ── Человеческий слой для доски проектов ─────────────────────────────────
# Таблица проектов — это для машины: английские статусы, номера, даты.
# Владелец на это смотреть не может. Эти функции превращают строку базы
# в то, что человек способен прочесть с одного взгляда.

_STAGE_LABEL = {
    'received': 'Получен', 'new': 'Получен',
    'analyze': 'На анализе', 'analyze-next': 'На анализе',
    'awaiting_customer': 'Ждёт заказчика',
    'approved': 'Одобрен',
    'dispatched': 'Передан исполнителю',
    'in_work': 'В работе', 'in_progress': 'В работе',
    'done': 'Готово',
    'failed': 'Провал',
    'deferred': 'Отсеян',
    'customer_declined': 'Заказчик отказал',
    'accepted': 'Принят',
}

# Вкладки доски. Порядок здесь = порядок вкладок на странице.
_STAGE_GROUP = [
    ('decide',  'К решению',      ('awaiting_customer', 'approved')),
    ('work',    'В работе',       ('dispatched', 'in_work', 'in_progress')),
    ('done',    'Готово',         ('done',)),
    ('review',  'Разбор',         ('received', 'new', 'analyze')),
    ('dropped', 'Отсеяно',        ('deferred', 'customer_declined')),
    ('broken',  'Проблемы',       ('failed',)),
]

# Что владельцу делать с проектом. Пустая строка — от него ничего не нужно.
_NEXT_ACTION = {
    'received': 'Ждёт разбора моделью — ничего делать не нужно',
    'new': 'Ждёт разбора моделью — ничего делать не нужно',
    'analyze': 'Разбирается моделью — ничего делать не нужно',
    'awaiting_customer': 'Посмотри и реши: откликнуться или пропустить',
    'approved': 'Решено за вас. Нажми «Передать исполнителю»',
    'dispatched': 'Ждёт, пока исполнитель заберёт работу',
    'in_work': 'Исполнитель работает, ждём результат',
    'done': 'Готово. Можно смотреть результат',
    'deferred': 'Отсеян фильтром — ответа не требуется',
    'customer_declined': 'Заказчик отказался — закрыто',
    'failed': 'Исполнитель не справился. Нужно разобраться',
}


def _stage_group_of(status):
    for key, _label, members in _STAGE_GROUP:
        if status in members:
            return key
    return 'other'


def _humanize_project(p):
    """Доклеивает в строку проекта то, без чего карточка бессмысленна."""
    st = str(p.get('status') or '')
    try:
        age_h = None
        ts = p.get('updated_at') or p.get('created_at')
        if ts:
            import datetime as _dt
            if isinstance(ts, str):
                ts = _dt.datetime.fromisoformat(ts[:19])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=_dt.timezone.utc)
            age_h = round((_dt.datetime.now(_dt.timezone.utc) - ts).total_seconds() / 3600.0, 1)
    except Exception:
        age_h = None
    p['stage_label'] = _STAGE_LABEL.get(st, st or '—')
    p['stage_group'] = _stage_group_of(st)
    p['next_action'] = _NEXT_ACTION.get(st, '')
    p['age_h'] = age_h
    # заказчика парсер не собирает: честно говорим об этом, а не выдумываем имя
    p['client_known'] = bool(str(p.get('client') or '').strip())
    p['link'] = p.get('project_url') or ''
    # что реально произошло с проектом — одной строкой для карточки
    bits = []
    if p.get('executor'):
        bits.append('исполнитель: ' + str(p['executor'])[:40])
    if p.get('order_number'):
        bits.append('заказ: ' + str(p['order_number']))
    if p.get('order_status'):
        bits.append('заказ в статусе: ' + str(p['order_status']))
    p['what_happened'] = ', '.join(bits)
    return p



def _ask_text_for(d, od=None, fallback=''):
    """Вопрос заказчику должен быть про ЭТО задание.

    Раньше здесь стояла одна строка на всех: «Пришлите исходное фото».
    Персона у агента одна, задания разные, и клиент получал откровенную
    бессмыслицу. Теперь вопрос собирается из сути заказа; если собрать
    нечего — честно отдаём пустую строку, чтобы заказ не ушёл в очередь
    с пустым или выдуманным вопросом.
    """
    od = od or {}
    title = str(od.get('title') or '').strip()
    desc = str(od.get('description') or od.get('brief') or '').strip()
    if not title and not desc:
        return ''
    # Вопрос строим вокруг того, что реально просят: короткий первый абзац
    core = re.split(r'[\n.!?]', desc)[0].strip() if desc else ''
    if len(core) > 160:
        core = core[:160].rsplit(' ', 1)[0]
    if core:
        return ('Уточните, пожалуйста, детали по задаче «%s»: %s — '
                'что именно нужно на выходе и в каком формате?') % (
                    (title or 'б названия')[:80], core)
    return ('Уточните, пожалуйста, детали по задаче «%s»: что именно '
            'нужно на выходе и в каком формате?') % title[:80]

def _project_public(row, order_status=None):
    import json as _json
    d=dict(row or {})
    raw=d.pop('raw_json',None)
    if raw:
        try:d['raw']=_json.loads(raw)
        except Exception:pass
    analysis_raw=d.pop('analysis_json',None)
    if analysis_raw:
        try:d['analysis']=_json.loads(analysis_raw)
        except Exception:d['analysis']={}
    for k in ('created_at','updated_at','parser_updated_at'):
        if hasattr(d.get(k),'isoformat'):d[k]=d[k].isoformat(timespec='seconds')
    def _safe(v):
        if hasattr(v,'isoformat'):return v.isoformat(timespec='seconds')
        if hasattr(v,'as_tuple'):return float(v)
        if isinstance(v,dict):return {str(k):_safe(x) for k,x in v.items()}
        if isinstance(v,list):return [_safe(x) for x in v]
        return v
    d=_safe(d)
    # Order status must not hide the workflow state: an accepted project whose
    # order was just created (orders.status='new') is still "accepted"/"in_progress"
    # until an executor actually picks the order up.
    if order_status is None:order_status=d.get('order_status')
    workflow=str(d.get('status') or '')
    if order_status and str(order_status)!='new':d['status']=str(order_status)
    d['workflow_status']=workflow
    d['order_status']=order_status
    d['fabra_status']=workflow
    return d

def _project_row(cur, source, external_id):
    cur.execute('SELECT * FROM market_projects WHERE source=%s AND external_id=%s LIMIT 1',(source,external_id))
    row=cur.fetchone()
    if row and row.get('order_number'):
        cur.execute('SELECT status FROM orders WHERE number=%s LIMIT 1',(row['order_number'],)); o=cur.fetchone()
        # workflow status stays authoritative; the order status is exposed apart
        if o: row['order_status']=o.get('status')
    return row

@app.post('/api/parser/projects')
async def parser_project(req: Request):
    err=_parser_guard(req)
    if err:return err
    b=await req.json()
    rows=b.get('projects') if isinstance(b,dict) and isinstance(b.get('projects'),list) else [b]
    if len(rows)>100:return JSONResponse({'ok':False,'error':'maximum 100 projects per request'},413)
    results=[]
    import datetime as _dt
    c=db()
    try:
        with c.cursor() as cur:
            for x in rows:
                if not isinstance(x,dict):continue
                source=str(x.get('source') or '').strip()[:64]; external=str(x.get('external_id') or x.get('id') or '').strip()[:191]
                if not source or not external:results.append({'ok':False,'error':'source and external_id required'});continue
                existing=_project_row(cur,source,external)
                order_number=(existing or {}).get('order_number') or ''
                agent_slug=(existing or {}).get('agent_slug') or ''
                # Parser is a gateway only: never auto-pick an agent, create an order,
                # reject a project, or replace its incoming status during ingestion.
                ingest_result=None
                project_status='new' if not order_number else str((existing or {}).get('status') or 'assigned')
                note='' if not order_number else str((existing or {}).get('status_note') or '')[:1000]
                cur.execute('''INSERT INTO market_projects(source,external_id,title,description,project_url,client,price,currency,source_status,status,status_note,agent_slug,order_number,raw_json,parser_updated_at)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
                    ON DUPLICATE KEY UPDATE title=VALUES(title),description=VALUES(description),project_url=VALUES(project_url),client=VALUES(client),price=VALUES(price),currency=VALUES(currency),source_status=VALUES(source_status),status=IF(market_projects.order_number='', 'new', market_projects.status),status_note=IF(market_projects.order_number='', '', market_projects.status_note),agent_slug=market_projects.agent_slug,order_number=IF(market_projects.order_number='',VALUES(order_number),market_projects.order_number),raw_json=VALUES(raw_json),parser_updated_at=NOW()''',
                    (source,external,str(x.get('title') or '')[:500],str(x.get('description') or '')[:10000],str(x.get('url') or x.get('project_url') or '')[:700],str(x.get('client') or '')[:191],x.get('price'),str(x.get('currency') or 'RUB')[:12],str(x.get('source_status') or x.get('external_status') or '')[:64],project_status,note,agent_slug,order_number,json.dumps(x,ensure_ascii=False,default=str)))
                saved=_project_row(cur,source,external)
                results.append({'ok':True,'project':_project_public(saved),'ingest':ingest_result})
        c.commit()
    finally:c.close()
    return JSONResponse({'ok':True,'count':len(results),'projects':results})

@app.get('/api/parser/projects')
def parser_projects(req: Request, source: str='', status: str='', since: str='', limit: int=100):
    err=_parser_guard(req)
    if err:return err
    limit=max(1,min(500,int(limit or 100))); c=db(); out=[]
    try:
        with c.cursor() as cur:
            where=[]; args=[]
            if source:where.append('p.source=%s');args.append(source[:64])
            if status:where.append('p.status=%s');args.append(status[:32])
            if since:where.append('p.updated_at>=%s');args.append(since[:40])
            q='SELECT p.*,o.status order_status FROM market_projects p LEFT JOIN orders o ON o.number COLLATE utf8mb4_unicode_ci=p.order_number COLLATE utf8mb4_unicode_ci'
            if where:q+=' WHERE '+' AND '.join(where)
            q+=' ORDER BY p.updated_at DESC LIMIT %s';args.append(limit)
            cur.execute(q,args)
            for row in cur.fetchall():out.append(_project_public(row,row.get('order_status')) if row.get('order_status') else _project_public(row))
    finally:c.close()
    return JSONResponse({'ok':True,'count':len(out),'projects':out})

@app.get('/api/parser/projects/{source}/{external_id}')
def parser_project_get(source: str, external_id: str, req: Request):
    err=_parser_guard(req)
    if err:return err
    c=db()
    try:
        with c.cursor() as cur:
            row=_project_row(cur,source[:64],external_id[:191])
    finally:c.close()
    if not row:return JSONResponse({'ok':False,'error':'project not found'},404)
    return JSONResponse({'ok':True,'project':_humanize_project(_project_public(row))})

# Workflow statuses the Windows parser may write when it takes a project into
# work. Accept/reject/defer stay control-center decisions.
PARSER_PROJECT_STATUSES = {'new','analyze','accepted','in_progress','need_info'}

@app.patch('/api/parser/projects/{source}/{external_id}')
async def parser_project_update(source: str, external_id: str, req: Request):
    err=_parser_guard(req)
    if err:return err
    b=await req.json(); sets=[];args=[]
    for key,col,maxlen in [('source_status','source_status',64),('status_note','status_note',1000),('url','project_url',700),('project_url','project_url',700)]:
        if key in b:sets.append(col+'=%s');args.append(str(b.get(key) or '')[:maxlen])
    if 'status' in b:
        _st=str(b.get('status') or '').strip().lower()[:32]
        if _st not in PARSER_PROJECT_STATUSES:
            return JSONResponse({'ok':False,'error':'status must be one of: '+', '.join(sorted(PARSER_PROJECT_STATUSES)),'allowed':sorted(PARSER_PROJECT_STATUSES)},400)
        sets.append('status=%s');args.append(_st)
    if not sets:return JSONResponse({'ok':False,'error':'only source_status, status_note, project_url and status can be updated'},400)
    sets.append('parser_updated_at=NOW()');args.extend([source[:64],external_id[:191]])
    c=db()
    try:
        with c.cursor() as cur:cur.execute('UPDATE market_projects SET '+','.join(sets)+' WHERE source=%s AND external_id=%s',args); changed=cur.rowcount
        c.commit()
    finally:c.close()
    return JSONResponse({'ok':True,'changed':changed})


@app.post('/api/parser/projects/{source}/{external_id}/reply')
async def parser_project_reply(source: str, external_id: str, req: Request):
    """Win-parser records the template reply it sent to the customer."""
    err=_parser_guard(req)
    if err:return err
    b=await req.json()
    text=str(b.get('text') or '').strip()
    if not 10<=len(text)<=2000:return JSONResponse({'ok':False,'error':'reply text must be 10..2000 chars'},400)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT id,status FROM market_projects WHERE source=%s AND external_id=%s LIMIT 1',(source[:64],external_id[:191]))
            row=cur.fetchone()
            if not row:return JSONResponse({'ok':False,'error':'project not found'},404)
            cur.execute('UPDATE market_projects SET reply_text=%s,replied_at=NOW(),parser_updated_at=NOW(),status_note=CONCAT(COALESCE(status_note,""),"","[ответ отправлен]") WHERE id=%s',(text,row['id']))
        c.commit()
    finally:c.close()
    return JSONResponse({'ok':True,'project_id':row['id'],'reply_recorded':True})


@app.post('/api/parser/projects/{source}/{external_id}/materials')
async def parser_project_materials(source: str, external_id: str, req: Request, file: UploadFile=File(...)):
    """Win-parser uploads customer-supplied material (files answered after the reply)."""
    err=_parser_guard(req)
    if err:return err
    import hashlib as _hashlib
    blob=await file.read()
    if not blob or len(blob)>25*1024*1024:return JSONResponse({'ok':False,'error':'file must be 1B..25MB'},400)
    if len(blob)<1:return JSONResponse({'ok':False,'error':'empty file'},400)
    import re as _re
    orig_name=Path(file.filename or 'material.bin').name[:180]
    if not _re.fullmatch(r'[A-Za-z0-9._ \u0400-\u04FF-]+',orig_name):orig_name='material.bin'
    sha=_hashlib.sha256(blob).hexdigest()
    mime=file.content_type or 'application/octet-stream'
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT id,status FROM market_projects WHERE source=%s AND external_id=%s LIMIT 1',(source[:64],external_id[:191]))
            row=cur.fetchone()
            if not row:return JSONResponse({'ok':False,'error':'project not found'},404)
            pid=row['id']
            cur.execute('SELECT id FROM market_project_materials WHERE project_id=%s AND sha256=%s AND filename=%s LIMIT 1',(pid,sha,orig_name))
            dup=cur.fetchone()
    finally:c.close()
    if dup:return JSONResponse({'ok':True,'duplicate':True,'project_id':pid,'material_id':dup['id'],'filename':orig_name,'sha256':sha})
    root=Path(C.DATA_DIR)/'market_materials'/source[:32]/external_id[:64]
    root.mkdir(parents=True,exist_ok=True)
    stored=root/(sha[:12]+'-'+orig_name)
    stored.write_bytes(blob)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('INSERT INTO market_project_materials(project_id,source,external_id,filename,mime,size_bytes,sha256,stored_path) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',(pid,source[:64],external_id[:191],orig_name,mime[:128],len(blob),sha,str(stored)))
            material_id=cur.lastrowid
            cur.execute('UPDATE market_projects SET parser_updated_at=NOW(),status_note=CONCAT(COALESCE(status_note,""),"","[материал получен]"),status=IF(status="analyze","material_received",status) WHERE id=%s',(pid,))
        c.commit()
    finally:c.close()
    return JSONResponse({'ok':True,'project_id':pid,'material_id':material_id,'filename':orig_name,'size_bytes':len(blob),'sha256':sha,'stored':'server'})


@app.get('/api/parser/projects/{source}/{external_id}/materials')
def parser_project_materials_list(source: str, external_id: str, req: Request):
    err=_parser_guard(req)
    if err:return err
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT id FROM market_projects WHERE source=%s AND external_id=%s LIMIT 1',(source[:64],external_id[:191]))
            row=cur.fetchone()
            if not row:return JSONResponse({'ok':False,'error':'project not found'},404)
            cur.execute('SELECT id,filename,mime,size_bytes,sha256,created_at FROM market_project_materials WHERE project_id=%s ORDER BY id DESC LIMIT 100',(row['id'],))
            rows=cur.fetchall()
    finally:c.close()
    for r in rows:
        if hasattr(r.get('created_at'),'isoformat'):r['created_at']=r['created_at'].isoformat(timespec='seconds')
    return JSONResponse({'ok':True,'project_id':row['id'],'count':len(rows),'materials':rows})


@app.post('/api/parser/projects/{source}/{external_id}/dispatch')
async def parser_project_dispatch(source: str, external_id: str, req: Request):
    """Win-parser requests execution of a project: creates/links a Fabra order via ingest."""
    err=_parser_guard(req)
    if err:return err
    b={}
    try:
        b=await req.json()
        if not isinstance(b,dict):b={}
    except Exception:b={}
    agent_slug=str(b.get('agent_slug') or '').strip()[:96]
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT * FROM market_projects WHERE source=%s AND external_id=%s LIMIT 1',(source[:64],external_id[:191]))
            p=cur.fetchone()
            if not p:return JSONResponse({'ok':False,'error':'project not found'},404)
            if p.get('order_number'):
                cur.execute('SELECT status FROM orders WHERE number=%s LIMIT 1',(p['order_number'],));o=cur.fetchone()
                return JSONResponse({'ok':True,'already':True,'project_id':p['id'],'order_number':p['order_number'],'order_status':o.get('status') if o else None})
            if str(p.get('response_category') or '')=='Отзыв':
                return JSONResponse({'ok':False,'error':'project is deferred (stop-filter) and cannot be dispatched'},409)
            import json as _json
            analysis={}
            try:analysis=_json.loads(p.get('analysis_json') or '{}')
            except Exception:analysis={}
    finally:c.close()
    if not agent_slug:agent_slug=str(p.get('suggested_agent_slug') or p.get('agent_slug') or '')
    if not agent_slug and isinstance(analysis,dict):
        # derive from category only via catalog match by simple keyword
        pass
    import ingest as ING
    dres=ING.ingest({'source':p['source'],'external_id':p['external_id'],'title':p.get('title') or '','description':p.get('description') or '','price':p.get('price'),'client':p.get('client') or '','slug':agent_slug})
    if not dres.get('ok'):
        return JSONResponse({'ok':False,'error':dres.get('error') or 'failed to assign an agent','need_agent':dres.get('need_agent',False)},400)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("UPDATE market_projects SET status='accepted',status_note='Диспетч через win-парсер',agent_slug=%s,order_number=%s,parser_updated_at=NOW() WHERE id=%s",(dres.get('agent') or agent_slug,dres.get('number') or '',p['id']))
        c.commit()
    finally:c.close()
    return JSONResponse({'ok':True,'project_id':p['id'],'order_number':dres.get('number'),'agent':dres.get('agent'),'accepted':True})



def _parser_catalog_payload():
    import engine as E
    import agent_factory as AF
    import catalog_admin as CA
    agents=[]
    settings={x.get('agent_slug'):x for x in CA.all_settings()}
    public_catalog={'photo-restore','hair-style','neuro-photo','interior-design','landscape-design','marketplace-photo','presentation-maker','music-reels','music-vocal','music-lofi','promo-landing','apartment-rental-contract','car-sale-contract','service-contract','apartment-sale-contract','loan-contract','work-contract','ssh-web-server','ssh-server-repair','ssh-vless-vpn','ssh-minecraft-server','ssh-wordpress','ssh-n8n','photo-to-video-6s','prompt-photo-edit','seo-site-text','logo-creator','image-merge-prompt','audio-transcription','text-to-voice','marketplace-card-creator'}
    for a in E.list_agents(only_live=True):
        slug=str(a.get('slug') or '')
        if slug not in public_catalog:continue
        try:pkg=a.get('package') or AF.load_package(slug) or {}
        except Exception:pkg=a.get('package') or {}
        st=settings.get(slug) or {}
        if st and not int(st.get('visible',1)):continue
        product=pkg.get('product') or {}
        try:price=float(st.get('price_rub') or product.get('price_rub') or a.get('price') or 0)
        except Exception:price=0
        tools=((pkg.get('tools') or {}).get('allow') or [])
        io=pkg.get('io') or {}
        agents.append({'slug':slug,'agent_code':a.get('code') or '','title':a.get('title') or slug,'category':pkg.get('category') or a.get('cat') or '', 'status':'live','description':product.get('description') or '', 'price_rub':price,'unit':product.get('unit') or a.get('unit') or 'job','inputs':io.get('inputs') or [],'optional_inputs':io.get('optional') or [],'result':io.get('result') or io.get('outputs') or [],'workspace':pkg.get('workspace') or {},'ui_template':(pkg.get('ui') or {}).get('template') or 'chat','capabilities':tools,'max_questions':(pkg.get('interaction') or {}).get('max_questions',1),'pipeline_version':pkg.get('schema_version') or 1})
    agents.sort(key=lambda x:(x['category'],x['title']))
    return {'ok':True,'protocol':'fabra-parser.v1','updated_at':__import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat(timespec='seconds'),'agents':agents}

@app.get('/api/parser/agents')
def parser_agents(req: Request):
    err=_parser_guard(req)
    if err:return err
    return JSONResponse(_parser_catalog_payload())

@app.get('/api/parser/catalog')
def parser_catalog(req: Request):
    err=_parser_guard(req)
    if err:return err
    return JSONResponse(_parser_catalog_payload())


@app.get('/api/parser/queue')
def parser_queue(req: Request, limit: int=10, executor: str=''):
    """Executor-facing queue: jobs nobody has claimed (or whose claim expired)."""
    err=_parser_guard(req)
    if err:return err
    import decimal as _dec, datetime as _dtz
    limit=max(1,min(50,int(limit or 10)))
    ex=str(executor or '').strip()[:64]
    c=db(); out=[]
    def _safe(o):
        if isinstance(o,(_dec.Decimal,)):return float(o)
        if isinstance(o,(_dtz.datetime,_dtz.date)):return o.isoformat(sep=' ')[:19]
        if isinstance(o,bytes):return o.decode('utf-8','replace')
        return str(o)
    try:
        with c.cursor() as cur:
            if ex:
                cur.execute("SELECT * FROM orders WHERE status IN ('new','queued') AND job=%s ORDER BY id LIMIT %s",(ex,limit))
            else:
                cur.execute("SELECT * FROM orders WHERE status IN ('new','queued') ORDER BY id LIMIT %s",(limit,))
            for r in cur.fetchall():
                d=dict(r)
                if isinstance(d.get('payload'),str):
                    try:d['payload']=json.loads(d['payload'])
                    except Exception:d['payload']=d['payload'][:4000]
                d.pop('claim_token',None)
                out.append({k:_safe(v) for k,v in d.items()})
    finally:c.close()
    return JSONResponse({'ok':True,'count':len(out),'jobs':out})


def _claim_ok(cur,number,token):
    cur.execute("SELECT claim_token,claim_until FROM orders WHERE number=%s",(number,))
    r=cur.fetchone()
    if not r:return False,'order not found'
    if not r.get('claim_token') or r.get('claim_token')!=token:return False,'claim_token does not match'
    if r.get('claim_until') and r['claim_until']<__import__('datetime').datetime.now():
        return False,'claim expired'
    return True,''


@app.post('/api/parser/jobs/{number}/claim')
async def parser_job_claim(number: str, req: Request):
    """Single executor takes a job. Idempotent per executor while the claim is live."""
    err=_parser_guard(req)
    if err:return err
    b=await req.json()
    ex=str(b.get('executor') or '').strip()[:64]
    if not ex:return JSONResponse({'ok':False,'error':'executor required'},400)
    import secrets,datetime as _dt
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT status,executor,claim_token,claim_until FROM orders WHERE number=%s FOR UPDATE",(number,))
            r=cur.fetchone()
            if not r:return JSONResponse({'ok':False,'error':'order not found'},404)
            live=r.get('claim_until') and r['claim_until']>_dt.datetime.now()
            if live and r.get('executor')==ex and r.get('claim_token'):
                return JSONResponse({'ok':True,'number':number,'claim_token':r['claim_token'],'status':r.get('status'),'reused':True})
            if live and r.get('executor') and r.get('executor')!=ex:
                return JSONResponse({'ok':False,'error':'claimed by another executor','executor':r.get('executor')},409)
            tok=secrets.token_hex(16)
            cur.execute("UPDATE orders SET status='running',executor=%s,claim_token=%s,claim_until=%s WHERE number=%s",
                        (ex,tok,_dt.datetime.now()+_dt.timedelta(minutes=30),number))
        c.commit()
    finally:c.close()
    return JSONResponse({'ok':True,'number':number,'claim_token':tok,'status':'running','lease_minutes':30})


@app.post('/api/parser/jobs/{number}/result')
async def parser_job_result(number: str, req: Request):
    """Executor returns finished work. Requires the live claim_token."""
    err=_parser_guard(req)
    if err:return err
    b=await req.json()
    tok=str(b.get('claim_token') or '').strip()
    res=str(b.get('result') or '').strip()
    if not tok:return JSONResponse({'ok':False,'error':'claim_token required'},400)
    if not res:return JSONResponse({'ok':False,'error':'result required'},400)
    c=db()
    try:
        with c.cursor() as cur:
            ok,why=_claim_ok(cur,number,tok)
            if not ok:return JSONResponse({'ok':False,'error':why},409)
            cur.execute("UPDATE orders SET status='done',result=%s,claim_token=NULL,claim_until=NULL WHERE number=%s",(res,number))
        c.commit()
    finally:c.close()
    return JSONResponse({'ok':True,'number':number,'status':'done'})


@app.post('/api/parser/jobs/{number}/needinfo')
async def parser_job_needinfo(number: str, req: Request):
    """Executor asks the client for something. The question is stored, not dropped."""
    err=_parser_guard(req)
    if err:return err
    b=await req.json()
    tok=str(b.get('claim_token') or '').strip()
    q=str(b.get('question') or '').strip()
    if not tok:return JSONResponse({'ok':False,'error':'claim_token required'},400)
    if not q:return JSONResponse({'ok':False,'error':'question required'},400)
    c=db()
    try:
        with c.cursor() as cur:
            ok,why=_claim_ok(cur,number,tok)
            if not ok:return JSONResponse({'ok':False,'error':why},409)
            cur.execute("UPDATE orders SET status='needinfo',question=%s,claim_token=NULL,claim_until=NULL WHERE number=%s",(q[:4000],number))
        c.commit()
    finally:c.close()
    return JSONResponse({'ok':True,'number':number,'status':'needinfo','question':q[:4000]})


@app.api_route('/api/parser/auth', methods=['GET','POST'])
def parser_auth(req: Request):
    """Bootstrap parser credentials only from an explicitly allowlisted IP."""
    import os, ipaddress
    expected=os.getenv('FABRA_PARSER_TOKEN','').strip()
    allowed=[x.strip() for x in os.getenv('FABRA_PARSER_ALLOWED_IPS','').split(',') if x.strip()]
    remote=str(req.headers.get('x-real-ip') or (req.client.host if req.client else '')).strip()
    try:ok=any(ipaddress.ip_address(remote)==ipaddress.ip_network(x,strict=False).network_address if '/' in x else ipaddress.ip_address(remote)==ipaddress.ip_address(x) for x in allowed)
    except Exception:ok=False
    if not ok:return JSONResponse({'ok':False,'error':'parser IP is not allowlisted'},403)
    if not expected:return JSONResponse({'ok':False,'error':'parser token is not configured'},503)
    return JSONResponse({'ok':True,'token':expected,'header':'X-Fabra-Parser-Token','base_url':'https://fabra.live/portal/api/parser'})




@app.get('/api/admin/market-stop-filters')
def admin_stop_filters_list(req: Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT id,pattern,category,enabled,created_at FROM market_stop_filters ORDER BY id')
            rows=cur.fetchall()
    finally:c.close()
    for r in rows:
        if hasattr(r.get('created_at'),'isoformat'):r['created_at']=r['created_at'].isoformat(timespec='seconds')
        r['enabled']=bool(r['enabled'])
    return JSONResponse({'ok':True,'count':len(rows),'filters':rows})

@app.post('/api/admin/market-stop-filters')
async def admin_stop_filters_add(req: Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    b=await req.json()
    pattern=str(b.get('pattern') or '').strip().lower()
    category=str(b.get('category') or 'Отзыв').strip()[:64]
    if not 2<=len(pattern)<=128:return JSONResponse({'ok':False,'error':'pattern must be 2..128 chars'},400)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('INSERT INTO market_stop_filters(pattern,category) VALUES(%s,%s) ON DUPLICATE KEY UPDATE category=VALUES(category),enabled=1',(pattern,category))
        c.commit()
    finally:c.close()
    return JSONResponse({'ok':True,'pattern':pattern,'category':category})

@app.delete('/api/admin/market-stop-filters/{fid}')
async def admin_stop_filters_delete(fid: int, req: Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('DELETE FROM market_stop_filters WHERE id=%s',(fid,))
            deleted=cur.rowcount
        c.commit()
    finally:c.close()
    if not deleted:return JSONResponse({'ok':False,'error':'filter not found'},404)
    return JSONResponse({'ok':True,'deleted':deleted})

@app.patch('/api/admin/market-stop-filters/{fid}')
async def admin_stop_filters_toggle(fid: int, req: Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    b=await req.json()
    enabled=bool(b.get('enabled'))
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('UPDATE market_stop_filters SET enabled=%s WHERE id=%s',(1 if enabled else 0,fid))
            changed=cur.rowcount
        c.commit()
    finally:c.close()
    if not changed:return JSONResponse({'ok':False,'error':'filter not found'},404)
    return JSONResponse({'ok':True,'id':fid,'enabled':enabled})

@app.get('/api/admin/market-projects')
def admin_market_projects(req: Request, status: str='', source: str='', since: str='', limit: int=10000):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import datetime as _dt
    limit=max(1,min(10000,int(limit or 10000))); c=db()
    try:
        with c.cursor() as cur:
            where=[];args=[]
            if status:where.append('p.status=%s');args.append(status[:32])
            if source:where.append('p.source=%s');args.append(source[:64])
            if since:where.append('p.updated_at >= %s');args.append(since[:40])
            else:where.append('p.updated_at >= %s');args.append((_dt.datetime.now(_dt.timezone.utc)-_dt.timedelta(hours=24)).replace(tzinfo=None))
            q='SELECT p.*,o.status order_status FROM market_projects p LEFT JOIN orders o ON o.number COLLATE utf8mb4_unicode_ci=p.order_number COLLATE utf8mb4_unicode_ci'
            if where:q+=' WHERE '+' AND '.join(where)
            q+=' ORDER BY p.updated_at DESC LIMIT %s';args.append(limit);cur.execute(q,args)
            rows=[]
            for r in cur.fetchall():
                rows.append(_humanize_project(_project_public(
                    r, r.get('order_status'))))
    finally:c.close()
    # counts нужен доске для вкладок: без него renderTabs() получает пустое
    # и карточки не рисуются вовсе. Считаем по всей таблице, а не по
    # текущему фильтру — иначе счётчики прыгали бы при каждой смене периода.
    _counts = {}
    try:
        _cc = db()
        try:
            with _cc.cursor() as _cu:
                _cu.execute("SELECT status, COUNT(*) c FROM market_projects GROUP BY status")
                for _r in _cu.fetchall():
                    _counts[str(_r['status'])] = int(_r['c'])
        finally:
            _cc.close()
    except Exception:
        _counts = {}
    return JSONResponse({'ok':True,'count':len(rows),'counts':_counts,
                         'projects':rows})

@app.post('/api/admin/market-projects/{project_id}/decision')
async def admin_market_decision(project_id: int, req: Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    b=await req.json(); decision=str(b.get('decision') or '').strip(); assigned=str(b.get('agent_slug') or '').strip()[:96]; reason=str(b.get('reason') or '')[:1000]
    if decision not in {'accept','reject','need_info'}:return JSONResponse({'ok':False,'error':'decision must be accept, reject or need_info'},400)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT * FROM market_projects WHERE id=%s LIMIT 1',(project_id,));p=cur.fetchone()
            if not p:return JSONResponse({'ok':False,'error':'project not found'},404)
            if decision=='reject':
                cur.execute("UPDATE market_projects SET status='rejected',status_note=%s WHERE id=%s",(reason or 'Отклонено управляющим центром',project_id))
            elif decision=='need_info':
                cur.execute("UPDATE market_projects SET status='need_info',status_note=%s WHERE id=%s",(reason or 'Нужно уточнение',project_id))
            else:
                import ingest as ING
                if not assigned:assigned=str(p.get('agent_slug') or '')
                result=ING.ingest({'source':p['source'],'external_id':p['external_id'],'title':p.get('title') or '','description':p.get('description') or '','price':p.get('price'),'client':p.get('client') or '','slug':assigned})
                if not result.get('ok'):return JSONResponse({'ok':False,'error':result.get('error') or 'Failed to assign an agent','ingest':result},400)
                cur.execute("UPDATE market_projects SET status='accepted',status_note=%s,agent_slug=%s,order_number=%s WHERE id=%s",(reason or 'Принято Fabra',result.get('agent') or assigned,result.get('number') or '',project_id))
        c.commit()
    finally:c.close()
    return JSONResponse({'ok':True,'project_id':project_id,'decision':decision})



def _admin_project_row(project_id):
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT * FROM market_projects WHERE id=%s LIMIT 1',(project_id,)); row=cur.fetchone()
    finally:c.close()
    return row

def _admin_project_row(project_id):
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT * FROM market_projects WHERE id=%s LIMIT 1',(project_id,)); row=cur.fetchone()
    finally:c.close()
    return row

@app.post('/api/admin/market-projects/{project_id}/classify')
async def admin_market_classify(project_id: int, req: Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    row=_admin_project_row(project_id)
    if not row:return JSONResponse({'ok':False,'error':'project not found'},404)
    import re, json as _json
    try:body=await req.json()
    except Exception:body={}
    text=((row.get('title') or '')+' '+(row.get('description') or '')).lower()
    operator_prompt=str(body.get('prompt') or '').strip()[:3000]
    if operator_prompt:text+=' '+operator_prompt.lower()
    try:negative_words=[str(x).lower() for x in (body.get('negative_words') if isinstance(body.get('negative_words'),list) else _json.loads(row.get('negative_words') or '[]') or [])]
    except Exception:negative_words=[]
    try:negative_categories=[str(x).lower() for x in (body.get('negative_categories') if isinstance(body.get('negative_categories'),list) else _json.loads(row.get('negative_categories') or '[]') or [])]
    except Exception:negative_categories=[]
    catalog=_parser_catalog_payload().get('agents') or []
    scored=[]
    for a in catalog:
        hay=' '.join([a.get('title') or '',a.get('description') or '',' '.join(a.get('inputs') or []),a.get('category') or '']).lower()
        words=[w for w in re.split(r'[^a-zа-яё0-9-]+',hay) if len(w)>=4]
        hits=sorted(set(w for w in words if w in text))
        blocked=any(w in text for w in negative_words) or str(a.get('category') or '').lower() in negative_categories
        required=a.get('inputs') or []
        missing=[str(x) for x in required if not any(tok in text for tok in re.findall(r'[a-zа-яё]{5,}',str(x).lower()))]
        score=0 if blocked else min(99,round((len(hits)/max(3,len(set(words)))*100)+(25 if a['slug']==row.get('agent_slug') else 0)-min(25,len(missing)*8)))
        gaps=(['исключено стоп-словами/категорией'] if blocked else [])+missing
        explanation='Высокое соответствие: профиль и задача совпадают.' if score>=85 else ('Частичное соответствие: требуется проверить задачу вручную.' if score>=60 else 'Слабое соответствие: у задачи недостаточно совпадений с профилем агента.')
        scored.append({'agent_slug':a['slug'],'title':a['title'],'score':score,'confidence':('high' if score>=85 else 'medium' if score>=60 else 'low'),'blocked':blocked,'reasons':hits[:8],'gaps':gaps[:8],'explanation':explanation,'price_rub':a['price_rub'],'category':a['category']})
    scored.sort(key=lambda x:(-x['score'],x['title']))
    top=scored[:5]
    return JSONResponse({'ok':True,'prompt_used':operator_prompt,'project':_project_public(row),'options':{'reject':{'id':'reject','label':'Not suitable'},'assign':{'id':'assign','label':'Assign agent','candidates':top},'create_agent':{'id':'create_agent','label':'Create agent','brief':row.get('title') or ''},'refine':{'id':'refine','label':'Refine stop words and categories','negative_words':negative_words,'negative_categories':negative_categories}}})

@app.patch('/api/admin/market-projects/{project_id}/classification')
async def admin_market_classification_save(project_id: int, req: Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    b=await req.json(); words=b.get('negative_words') or []; cats=b.get('negative_categories') or []; suggested=str(b.get('suggested_agent_slug') or '')[:96]; score=b.get('match_score'); explanation=str(b.get('match_explanation') or '')[:1000]; gaps=b.get('match_gaps') or []
    if not isinstance(words,list) or not isinstance(cats,list) or not isinstance(gaps,list):return JSONResponse({'ok':False,'error':'lists required'},400)
    c=db()
    try:
        with c.cursor() as cur:cur.execute('UPDATE market_projects SET negative_words=%s,negative_categories=%s,suggested_agent_slug=%s,match_score=%s,match_explanation=%s,match_gaps=%s WHERE id=%s',(json.dumps([str(x)[:120] for x in words[:100]],ensure_ascii=False),json.dumps([str(x)[:120] for x in cats[:100]],ensure_ascii=False),suggested,score,explanation,json.dumps([str(x)[:300] for x in gaps[:30]],ensure_ascii=False),project_id)); changed=cur.rowcount
        c.commit()
    finally:c.close()
    return JSONResponse({'ok':True,'changed':changed})



@app.get('/api/admin/market-projects/{project_id}/pipeline')
def admin_market_pipeline(project_id: int, req: Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT * FROM market_projects WHERE id=%s LIMIT 1',(project_id,)); p=cur.fetchone()
            if not p:return JSONResponse({'ok':False,'error':'project not found'},404)
            order=None; events=[]; ledger={'revenue_rub':float(p.get('price') or 0),'provider_cost_rub':0.0,'margin_rub':float(p.get('price') or 0)}
            if p.get('order_number'):
                cur.execute('SELECT number,status,job,amount,created,paid_at,result,payload FROM orders WHERE number=%s LIMIT 1',(p['order_number'],)); order=cur.fetchone()
                cur.execute('SELECT event_type,label,data_json,visibility,source,created FROM job_events WHERE order_number=%s ORDER BY id ASC',(p['order_number'],)); events=cur.fetchall()
                cur.execute("SELECT COALESCE(SUM(CASE WHEN kind='provider_cost' THEN -amount_rub ELSE 0 END),0) provider_cost, COALESCE(SUM(CASE WHEN kind='payment' THEN amount_rub ELSE 0 END),0) revenue FROM financial_ledger WHERE order_number=%s",(p['order_number'],)); l=cur.fetchone() or {}
                ledger={'revenue_rub':float(l.get('revenue') or p.get('price') or 0),'provider_cost_rub':float(l.get('provider_cost') or 0),'margin_rub':float(l.get('revenue') or p.get('price') or 0)-float(l.get('provider_cost') or 0)}
    finally:c.close()
    for x in events:
        for k in ('created',):
            if hasattr(x.get(k),'isoformat'):x[k]=x[k].isoformat(timespec='seconds')
        try:x['data']=json.loads(x.pop('data_json') or '{}')
        except Exception:x['data']={}
    for x in (p,order or {}):
        if isinstance(x,dict):
            for k,v in list(x.items()):
                if hasattr(v,'isoformat'):x[k]=v.isoformat(timespec='seconds')
                elif hasattr(v,'as_tuple'):x[k]=float(v)
    status=(order or {}).get('status') or p.get('status') or 'received'
    order_stage={'new':'assigned','queued':'queued','starting':'running','running':'running','needinfo':'needinfo','blocked':'blocked','done':'done','completed':'done','failed':'failed','paid':'queued','awaiting_payment':'accepted','payment_failed':'failed'}.get(status,status)
    stages=['received','review','accepted','assigned','queued','running','done']
    pos={'received':0,'review':1,'accepted':2,'assigned':3,'queued':4,'running':5,'done':6}.get(order_stage,1)
    pipeline=[{'id':x,'state':'done' if i<pos else 'current' if i==pos else 'pending'} for i,x in enumerate(stages)]
    if status in {'failed','blocked','needinfo','payment_failed'}:
        pipeline[pos if pos<len(pipeline) else 1]['state']=status
    return JSONResponse({'ok':True,'project':_project_public(p),'order':order,'status':status,'pipeline':pipeline,'events':events,'economics':ledger})


def _fab_pick(s, depth=0):
    """Все самостоятельно закрывшиеся объекты с полем id, на любой глубине."""
    out = []
    if depth > 4:
        return out
    stack = []
    in_str = False
    esc = False
    for i, ch in enumerate(s):
        if in_str:
            if esc:
                esc = False
            elif ch == chr(92):
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in '[{':
            stack.append((ch, i))
        elif ch in ']}':
            if not stack:
                continue
            op, oi = stack.pop()
            if op != '{':
                continue
            chunk = s[oi:i + 1]
            try:
                o = json.loads(chunk)
            except Exception:
                out.extend(_fab_pick(chunk, depth + 1))
                continue
            if isinstance(o, dict) and o.get('id') is not None:
                out.append(o)
            elif isinstance(o, dict) and isinstance(o.get('projects'), list):
                out.extend([x for x in o['projects']
                            if isinstance(x, dict) and x.get('id') is not None])
            elif isinstance(o, list):
                out.extend([x for x in o
                            if isinstance(x, dict) and x.get('id') is not None])
    return out


def _fab_flat(s):
    """Собирает пары ключ-значение из обрезанного плоского объекта.

    Одиночный проект модель отдаёт без поля id и без обёртки projects, а
    ответ обрывает на середине. Разбор идёт через raw_decode: он корректно
    ест экранированные кавычки и вложенные списки и возвращает позицию,
    на которой остановился. Оборванное значение просто не попадает в итог.
    """
    i = s.find('{')
    if i < 0:
        return {}
    dec = json.JSONDecoder()
    pos = i + 1
    n = len(s)
    out = {}
    while pos < n:
        while pos < n and s[pos] in ' \t\r\n,':
            pos += 1
        if pos >= n:
            break
        try:
            key, p = dec.raw_decode(s, pos)
        except Exception:
            break
        if not isinstance(key, str):
            break
        while p < n and s[p] in ' \t\r\n':
            p += 1
        if p >= n or s[p] != ':':
            break
        p += 1
        while p < n and s[p] in ' \t\r\n':
            p += 1
        try:
            val, p = dec.raw_decode(s, p)
        except Exception:
            break
        out[key] = val
        pos = p
    return out


def _fab_salvage(s):
    """Модель обрывает JSON на середине строки. Раньше это роняло весь батч
    вместе с нормальными проектами внутри, а одиночный разбор отдавал 502.
    Схлопываем по id: внутренние объекты собираются и по отдельности, и через
    внешний."""
    if not isinstance(s, str) or not s.strip():
        return {}
    t = s.strip()
    if t.startswith('```'):
        t = t.split('\n', 1)[1] if '\n' in t else t
        t = t.rsplit('```', 1)[0].strip()
    if not t.startswith('{') and '{' in t:
        t = t[t.find('{'):]
    try:
        return json.loads(t)
    except Exception:
        pass
    if '[' in t and '"projects"' not in t:
        arr = _fab_pick('[' + t[t.find('['):])
        if arr:
            return arr
    got = _fab_pick(t)
    if got:
        return {'projects': got}
    # Одиночный проект: плоский объект без id. Собираем закрывшиеся поля.
    flat = _fab_flat(t)
    if flat:
        return flat
    return {}

@app.post('/api/admin/market-projects/{project_id}/analyze')
async def admin_market_analyze(project_id: int, req: Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    b=await req.json(); model=str(b.get('model') or C.DEFAULT_MODEL).strip()[:200]; auto=bool(b.get('automation_requested'))
    row=_admin_project_row(project_id)
    if not row:return JSONResponse({'ok':False,'error':'project not found'},404)
    import engine as E, httpx
    system='''Ты — руководитель Fabra по приёму биржевых проектов. Верни только JSON без markdown: {"score":0,"current_fit_score":0,"new_agent_need_score":0,"new_agent_closure_probability":0,"final_score":0,"execution_verdict":"yes|no|conditional","policy_verdict":"allowed|restricted|scam_risk|disallowed|unknown","policy_notes":"...","verdict":"yes|no|conditional","complexity":"low|medium|high|very_high","summary":"...","why":"...","gaps":["..."],"algorithm":["step 1"],"agent_chain":[{"agent":"slug","purpose":"..."}],"new_agent_brief":"...","new_agent_spec":{"slug":"...","title":"...","purpose":"...","capabilities":["..."],"reusable_operations":["..."]},"upgrade_path":["..."],"required_inputs":["..."],"infra_requirements":["OpenRouter|fal.ai|Hermes|Linux|Windows"],"risks":["..."],"automation_notes":"..."}. Оцени текущий fit и отдельно потенциал нового агента. final_score учитывает current_fit_score, new_agent_need_score и new_agent_closure_probability. Учитывай инфраструктуру Fabra: OpenRouter, fal.ai, Hermes, Linux и Windows workers. Не поддерживай мошенничество, спам, накрутку или обход правил. Новый агент должен быть универсальным доменным агентом, а не одноразовым исполнителем конкретного запроса: запрещены task-specific имена вроде pdf-splitter. Для PDF-задач предлагай общий pdf-editor с расширяемыми операциями разделения, объединения, извлечения, поворота, нумерации, конвертации, проверки и именования файлов. Заполняй new_agent_spec. Это аналитическая оценка алгоритма, а не инструкция к выполнению и не запуск действий. Этические, моральные и ценностные оценки запрещены. Не пиши в алгоритме проверку честности, реальности опыта или иные нормы. Алгоритм должен описывать только техническую выполнимость роботом: входы, инструменты, шаги, проверки, outputs и fallback. Policy/scam выноси только в policy_verdict и policy_notes; не подменяй ими execution_verdict. Даже при policy-флаге заполняй техническую оценку выполнения.'''
    catalog=_parser_catalog_payload().get('agents') or []
    prompt='Проект:\n'+json.dumps({k:row.get(k) for k in ('source','external_id','title','description','price','currency','source_status','agent_slug')},ensure_ascii=False,default=str)+'\nКаталог агентов:\n'+json.dumps(catalog,ensure_ascii=False)[:25000]+'\nАвтоматизация запрошена: '+str(auto)
    if model.endswith(':batch'):
        key=C.OPENROUTER_KEY
        if not key:return JSONResponse({'ok':False,'error':'OPENROUTER_API_KEY is not configured'},503)
        headers={'Authorization':'Bearer '+key,'Content-Type':'application/json','HTTP-Referer':C.OPENROUTER_SITE_URL,'X-Title':'Fabra automation analysis'}
        body={'endpoint':'/v1/chat/completions','model':model,'completion_window':'24h','requests':[{'custom_id':f'fabra-project-{project_id}','body':{'messages':[{'role':'system','content':system},{'role':'user','content':prompt}],'max_tokens':1800}}]}
        try:
            async with httpx.AsyncClient(timeout=45) as client:r=await client.post('https://openrouter.ai/api/v1/batches',headers=headers,json=body)
            if r.status_code>=400:return JSONResponse({'ok':False,'error':f'OpenRouter batch {r.status_code}: {r.text[:500]}'},502)
            batch=r.json();bid=str(batch.get('id') or '')
            if not bid:raise RuntimeError('OpenRouter batch id missing')
            data={'status':'queued','batch_id':bid,'model':model,'automation_requested':auto}
            c=db()
            try:
                with c.cursor() as cur:cur.execute('UPDATE market_projects SET analysis_json=%s,analysis_model=%s,analyzed_at=NOW(),automation_requested=%s WHERE id=%s',(json.dumps(data,ensure_ascii=False),model,int(auto),project_id))
                c.commit()
            finally:c.close()
            return JSONResponse({'ok':True,'queued':True,'batch_id':bid,'analysis':data},202)
        except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)[:700]},502)
    try:
        provider,real,_=E.route_model(model); raw=await __import__('asyncio').to_thread(E.complete,provider,real,[{'role':'system','content':system},{'role':'user','content':prompt}],1800)
        data=E._json(raw) if hasattr(E,'_json') else json.loads(raw)
    except Exception:
        data=_fab_salvage(raw)
        if not data:return JSONResponse({'ok':False,'error':'model returned an unreadable response'},502)
    data['model']=real if 'real' in locals() else model; data['automation_requested']=auto
    c=db()
    try:
        with c.cursor() as cur:cur.execute('UPDATE market_projects SET analysis_json=%s,analysis_model=%s,analyzed_at=NOW(),automation_requested=%s WHERE id=%s',(json.dumps(data,ensure_ascii=False),data['model'],int(auto),project_id))
        c.commit()
    finally:c.close()
    return JSONResponse({'ok':True,'analysis':data})

@app.get('/api/admin/market-projects/{project_id}/analysis-status')
async def admin_market_analysis_status(project_id: int, req: Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import httpx
    row=_admin_project_row(project_id)
    if not row:return JSONResponse({'ok':False,'error':'project not found'},404)
    try:state=json.loads(row.get('analysis_json') or '{}')
    except Exception:state={}
    bid=str(state.get('batch_id') or '')
    if not bid:return JSONResponse({'ok':True,'status':'none','analysis':state})
    key=C.OPENROUTER_KEY; headers={'Authorization':'Bearer '+key,'HTTP-Referer':C.OPENROUTER_SITE_URL,'X-Title':'Fabra automation analysis'}
    try:
        async with httpx.AsyncClient(timeout=45) as client:r=await client.get('https://openrouter.ai/api/v1/batches/'+bid,headers=headers)
        if r.status_code>=400:return JSONResponse({'ok':False,'error':f'OpenRouter batch {r.status_code}: {r.text[:500]}'},502)
        batch=r.json(); status=str(batch.get('status') or 'queued')
        if status=='completed':
            results=batch.get('results') or []; item=results[0] if results else {}; content=(((item.get('response') or {}).get('body') or {}).get('choices') or [{}])[0].get('message',{}).get('content','')
            data=json.loads(content);data['model']=state.get('model');data['automation_requested']=state.get('automation_requested',False)
            c=db()
            try:
                with c.cursor() as cur:cur.execute('UPDATE market_projects SET analysis_json=%s,analyzed_at=NOW() WHERE id=%s',(json.dumps(data,ensure_ascii=False),project_id));c.commit()
            finally:c.close()
            return JSONResponse({'ok':True,'status':'completed','analysis':data})
        return JSONResponse({'ok':True,'status':status,'batch_id':bid,'analysis':state})
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)[:700]},502)

@app.post('/api/admin/market-projects/{project_id}/screen')
async def admin_market_screen(project_id: int, req: Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    b=await req.json(); model=str(b.get('model') or C.DEFAULT_MODEL).strip()[:200]
    row=_admin_project_row(project_id)
    if not row:return JSONResponse({'ok':False,'error':'project not found'},404)
    import engine as E
    system='''Ты — preflight-контролёр Fabra. Верни только JSON без markdown: {"verdict":"apply|decline|manual","summary":"...","steps":[{"id":"brief","title":"Структурность ТЗ","status":"pass|warn|fail","score":0,"finding":"...","checks":["..."]},{"id":"scam","title":"Проверка на скам","status":"pass|warn|fail","score":0,"finding":"...","checks":["..."]},{"id":"mapping","title":"Маппинг агентов","status":"pass|warn|fail","score":0,"finding":"...","agent_chain":[{"agent":"slug","purpose":"..."}]},{"id":"roi","title":"Экономика ROI","status":"pass|warn|fail","score":0,"finding":"...","estimated_cost_rub":0,"revenue_rub":0}],"blocking_reasons":["..."],"reply_plan":"..."}. Проверяй: полноту ТЗ и файлов, попытки увести общение во внешние мессенджеры, подозрительные схемы/накрутку/фальшивые отзывы, соответствие текущим агентам и грубую экономику. Не выполняй заказ и не отправляй отклик. Вердикт apply только если безопасно, понятно, есть подходящий агент и ROI положительный.'''
    catalog=_parser_catalog_payload().get('agents') or []
    prompt='Входящий заказ:\n'+json.dumps({k:row.get(k) for k in ('source','external_id','title','description','project_url','price','currency','source_status')},ensure_ascii=False,default=str)+'\nКаталог:\n'+json.dumps(catalog,ensure_ascii=False)[:20000]
    try:
        provider,real,_=E.route_model(model); raw=await __import__('asyncio').to_thread(E.complete,provider,real,[{'role':'system','content':system},{'role':'user','content':prompt}],2200); data=json.loads(raw)
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)[:700]},502)
    data['model']=real; c=db()
    try:
        with c.cursor() as cur:cur.execute('UPDATE market_projects SET screening_json=%s WHERE id=%s',(json.dumps(data,ensure_ascii=False),project_id))
        c.commit()
    finally:c.close()
    return JSONResponse({'ok':True,'screening':data})

@app.post('/api/admin/market-projects/batch-analyze')
async def admin_market_batch_analyze(req: Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    b=await req.json(); model=str(b.get('model') or 'openai/gpt-6-luna:batch').strip()[:200]; size=max(1,min(100,int(b.get('batch_size') or 50))); ids=b.get('project_ids') or []
    c=db()
    try:
        with c.cursor() as cur:
            if ids:
                qs=','.join(['%s']*min(len(ids),10000));cur.execute('SELECT * FROM market_projects WHERE id IN ('+qs+') ORDER BY updated_at DESC',ids[:10000])
            else:
                cur.execute("SELECT * FROM market_projects WHERE updated_at>=UTC_TIMESTAMP()-INTERVAL 24 HOUR ORDER BY updated_at DESC LIMIT 10000")
            projects=cur.fetchall()
    finally:c.close()
    if not projects:return JSONResponse({'ok':True,'queued':0,'batches':[],'projects':0})
    import engine as E, agent_factory as AF
    catalog=[]
    for _a in E.list_agents(only_live=True):
        try:_pkg=_a.get('package') or AF.load_package(_a.get('slug')) or {}
        except Exception:_pkg=_a.get('package') or {}
        _io=_pkg.get('io') or {}; _prod=_pkg.get('product') or {}; _tools=(_pkg.get('tools') or {}).get('allow') or []
        catalog.append({'slug':_a.get('slug'),'title':_a.get('title') or _a.get('slug'),'category':_pkg.get('category') or _a.get('cat') or '','description':_prod.get('description') or '','inputs':_io.get('inputs') or [],'optional_inputs':_io.get('optional') or [],'capabilities':_tools,'workspace':_pkg.get('workspace') or {}})
    system='''Ты — руководитель Fabra по приёму биржевых проектов. Верни только JSON без markdown: {"score":0,"current_fit_score":0,"new_agent_need_score":0,"new_agent_closure_probability":0,"final_score":0,"execution_verdict":"yes|no|conditional","policy_verdict":"allowed|restricted|scam_risk|disallowed|unknown","policy_notes":"...","verdict":"yes|no|conditional","complexity":"low|medium|high|very_high","summary":"...","why":"...","gaps":["..."],"algorithm":["step 1"],"agent_chain":[{"agent":"slug","purpose":"..."}],"new_agent_brief":"...","new_agent_spec":{"slug":"...","title":"...","purpose":"...","capabilities":["..."],"reusable_operations":["..."]},"upgrade_path":["..."],"required_inputs":["..."],"infra_requirements":["OpenRouter|fal.ai|Hermes|Linux|Windows"],"risks":["..."],"automation_notes":"..."}. Оцени текущий fit и отдельно потенциал нового агента. final_score учитывает current_fit_score, new_agent_need_score и new_agent_closure_probability. Учитывай инфраструктуру Fabra: OpenRouter, fal.ai, Hermes, Linux и Windows workers. Не поддерживай мошенничество, спам, накрутку или обход правил. Новый агент должен быть универсальным доменным агентом, а не одноразовым исполнителем конкретного запроса: запрещены task-specific имена вроде pdf-splitter. Для PDF-задач предлагай общий pdf-editor с расширяемыми операциями разделения, объединения, извлечения, поворота, нумерации, конвертации, проверки и именования файлов. Заполняй new_agent_spec. Это аналитическая оценка алгоритма, а не инструкция к выполнению и не запуск действий. Этические, моральные и ценностные оценки запрещены. Не пиши в алгоритме проверку честности, реальности опыта или иные нормы. Алгоритм должен описывать только техническую выполнимость роботом: входы, инструменты, шаги, проверки, outputs и fallback. Policy/scam выноси только в policy_verdict и policy_notes; не подменяй ими execution_verdict. Даже при policy-флаге заполняй техническую оценку выполнения.'''
    key=C.OPENROUTER_KEY
    if not key:return JSONResponse({'ok':False,'error':'OPENROUTER_API_KEY is not configured'},503)
    headers={'Authorization':'Bearer '+key,'Content-Type':'application/json','HTTP-Referer':C.OPENROUTER_SITE_URL,'X-Title':'Fabra batch automation analysis'}; batches=[]
    import httpx,asyncio
    chunks=[projects[i:i+size] for i in range(0,len(projects),size)]
    async def submit(chunk):
        requests=[]
        for p in chunk:
            prompt='Проект:\n'+json.dumps({k:p.get(k) for k in ('source','external_id','title','description','price','currency','source_status','agent_slug')},ensure_ascii=False,default=str)+'\nКаталог агентов:\n'+json.dumps(catalog,ensure_ascii=False)[:18000]
            requests.append({'custom_id':f'project-{p["id"]}','body':{'messages':[{'role':'system','content':system},{'role':'user','content':prompt}],'max_tokens':1800}})
        body={'endpoint':'/v1/chat/completions','model':model,'completion_window':'24h','requests':requests}
        async with httpx.AsyncClient(timeout=90) as client:r=await client.post('https://openrouter.ai/api/v1/batches',headers=headers,json=body)
        if r.status_code>=400:raise RuntimeError(f'OpenRouter batch {r.status_code}: {r.text[:500]}')
        return str(r.json().get('id') or ''),chunk
    try:results=await asyncio.gather(*[submit(ch) for ch in chunks])
    except Exception as ex:return JSONResponse({'ok':False,'error':str(ex)},502)
    batches=[]
    for bid,chunk in results:
        batches.append(bid);c=db()
        try:
            with c.cursor() as cur:
                for p in chunk:cur.execute("UPDATE market_projects SET analysis_batch_id=%s,analysis_model=%s,analysis_status='queued',analysis_json=%s,automation_requested=1 WHERE id=%s",(bid,model,json.dumps({'status':'queued','batch_id':bid,'model':model},ensure_ascii=False),p['id']))
            c.commit()
        finally:c.close()
    return JSONResponse({'ok':True,'queued':len(projects),'batches':batches,'batch_size':size})

@app.get('/api/admin/market-projects/batch-status')
async def admin_market_batch_status(req: Request, batch_id: str):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    import httpx
    headers={'Authorization':'Bearer '+C.OPENROUTER_KEY,'HTTP-Referer':C.OPENROUTER_SITE_URL,'X-Title':'Fabra batch automation analysis'}
    async with httpx.AsyncClient(timeout=45) as client:r=await client.get('https://openrouter.ai/api/v1/batches/'+batch_id,headers=headers)
    if r.status_code>=400:return JSONResponse({'ok':False,'error':f'OpenRouter batch {r.status_code}: {r.text[:500]}'},502)
    batch=r.json();status=str(batch.get('status') or 'queued')
    if status!='completed':return JSONResponse({'ok':True,'status':status,'batch_id':batch_id,'updated':0})
    results=batch.get('results') or [];updated=0;c=db()
    try:
        with c.cursor() as cur:
            for item in results:
                cid=str(item.get('custom_id') or '');
                if not cid.startswith('project-'):continue
                try:pid=int(cid[8:])
                except Exception:continue
                content=(((item.get('response') or {}).get('body') or {}).get('choices') or [{}])[0].get('message',{}).get('content','')
                try:data=json.loads(content)
                except Exception:data={'verdict':'manual','summary':'Batch result was not valid JSON','raw':content[:2000]}
                data['model']=batch.get('model');data['automation_requested']=True
                cur.execute("UPDATE market_projects SET analysis_json=%s,analysis_status='completed',status='analyze',status_note='Batch-анализ завершён',analyzed_at=NOW() WHERE id=%s",(json.dumps(data,ensure_ascii=False),pid));updated+=cur.rowcount
        c.commit()
    finally:c.close()
    return JSONResponse({'ok':True,'status':'completed','batch_id':batch_id,'updated':updated})

@app.post('/api/admin/market-projects/reset-new')
async def admin_market_reset_new(req: Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    b=await req.json()
    ids=b.get('project_ids') or []
    c=db()
    try:
        with c.cursor() as cur:
            if ids:
                ids=ids[:10000];qs=','.join(['%s']*len(ids))
                cur.execute("UPDATE market_projects SET status='new' WHERE id IN ("+qs+")",ids)
            else:
                cur.execute("UPDATE market_projects SET status='new'")
            changed=cur.rowcount
        c.commit()
    finally:c.close()
    return JSONResponse({'ok':True,'status':'new','changed':changed,'scope':'selected' if ids else 'all'})

@app.post('/api/admin/market-projects/analyze-next')
async def admin_market_analyze_next(req: Request):
    if not _admin_ok(req):return JSONResponse({'ok':False,'error':'admin auth required'},401)
    b=await req.json();limit=max(1,min(30,int(b.get('limit') or 10)));fallback=bool(b.get('fallback'))
    allowed_models={'deepseek/deepseek-v4.1-flash','deepseek/deepseek-v4-flash-0731','openai/gpt-6-luna-pro'}
    model=str(b.get('model') or '')[:80]
    if model and model not in allowed_models:return JSONResponse({'ok':False,'error':'model not allowed'},400)
    if not model:model='deepseek/deepseek-v4.1-flash' if fallback else 'openai/gpt-6-luna-pro'
    c=db()
    try:
        with c.cursor() as cur:
            if fallback:cur.execute("SELECT * FROM market_projects WHERE status='analyze' AND (analysis_json IS NULL OR analysis_json NOT LIKE %s) ORDER BY updated_at DESC LIMIT %s",('%\"policy_verdict\":\"allowed\"%',limit))
            else:cur.execute("SELECT * FROM market_projects WHERE status='new' ORDER BY updated_at DESC LIMIT %s",(limit,))
            projects=cur.fetchall()
    finally:c.close()
    if not projects:return JSONResponse({'ok':True,'selected':0,'completed':0,'remaining_new':0,'results':[]})
    import httpx, asyncio
    # Deterministic stop-filter: the deferred class (reviews/accounts/referrals) is marked without a model call.
    c3=db()
    stop_filters=[]
    try:
        with c3.cursor() as cur:
            cur.execute('SELECT pattern,category FROM market_stop_filters WHERE enabled=1')
            stop_filters=[(str(r['pattern']).strip().lower(),str(r['category'] or 'Отзыв')) for r in cur.fetchall() if str(r.get('pattern') or '').strip()]
    finally:c3.close()
    def hit_stop_filter(p):
        haystack=((str(p.get('title') or '')+' '+str(p.get('description') or '')).lower())
        for pattern,category in stop_filters:
            if pattern in haystack:return pattern,category
        return None
    deferred_ids=set()
    for p in projects:
        m=hit_stop_filter(p)
        if not m:continue
        pattern,category=m
        data={'verdict':'deferred','category':category,'score':0,'human_required':True,'policy_verdict':'allowed',
            'policy_notes':'Отложенный класс заявок (отзывы/аккаунты/реферальные); берём позже, сейчас только помечаем.',
            'summary':'Стоп-фильтр: отложенный поток ('+category+'); совпадение: '+pattern,
            'blockers':['класс заявок отложен оператором'],'template_reply':'','model':'stop-filter',
            'automation_requested':True,'status':'completed','deferred':True}
        c2=db()
        try:
            with c2.cursor() as cur:cur.execute("UPDATE market_projects SET analysis_json=%s,analysis_model='stop-filter',analysis_status='completed',status='deferred',status_note='Стоп-фильтр: отложенный поток',analyzed_at=NOW(),response_category=%s WHERE id=%s",(json.dumps(data,ensure_ascii=False),category[:64],p['id']))
            c2.commit()
        finally:c2.close()
        deferred_ids.add(p['id'])
    if len(deferred_ids)==len(projects):return JSONResponse({'ok':True,'selected':len(projects),'completed':len(deferred_ids),'deferred':len(deferred_ids),'remaining_new':0,'results':[{'id':p['id'],'ok':True,'status':'deferred','category':'Отзыв','verdict':'deferred','deferred':True} for p in projects],'model':'stop-filter'})
    projects=[p for p in projects if p['id'] not in deferred_ids]
    system=('Ты — фильтр Fabra: может ли биржевой заказ быть выполнен полностью автоматом без человека, '
        'стек исполнения Hermes + OpenRouter + зарегистрированные инструменты (files, documents, pdf, media/video/audio/image, web extract, site build, ssh readonly). '
        'Цель — определить MLL-выполнимость. Правило: если нет явных блокеров для ИИ — бери (verdict yes или conditional при недостающих входах, которые заказчик может прислать файлом/текстом). '
        'Явные блокеры для ИИ — только: физическое действие/присутствие, обязательный звонок или переговоры, доступ к чужому личному аккаунту (2FA/антибот/симуляция человека), '
        'платные действия с денежными средствами покупателя, результат принципиально не проверяем. Если таких нет — verdict=yes (или conditional при missing inputs). '
        'Класс отзывов/аккаунтов уже отфильтрован до тебя — не оценивай политику площадок и не отклоняй за «серые схемы»; оценивай только техническую MLL-выполнимость. '
        'Тебе дан батч проектов под ключом "projects", каждый с полем "id". Оцени КАЖДЫЙ проект батча. '
        'Верни ТОЛЬКО один JSON без markdown вида {"projects":[{"id":<тот же id>,...оценка...}, ...]} — ровно по одному объекту на каждый id батча, без пропусков. '
        'Оценка-объект: {"id":<id>,"score":0,"verdict":"yes|conditional|no","category":"короткое доменное имя","policy_verdict":"allowed|restricted","policy_notes":"кратко",'
        '"summary":"1-2 предложения","blockers":["явный блокер для ИИ или отсутствующий вход"],"human_required":true|false,'
        '"template_reply":"шаблонный ответ заказчику 200-300 символов, если project проходит; для непроходящих — пустая строка"}. '
        'score 0-100 — вероятность полностью автоматического выполнения. human_required=true при любом обязательном участнике-человеке. '
        'template_reply: только для проходящих (verdict yes/conditional, policy allowed, human_required=false), начинается со слов «I have experience in this and can do it», '
        'затем 1-2 предложения, что конкретно сделаешь и что попросишь от заказчика (исходные файлы, текст, сроки). 200-300 characters, in English, with no promises outside the scope. '
        'Это аналитическая оценка, не запуск действий; в оценке нет поля algorithm и не предлагай реализацию. '
        'Write all text fields (summary, policy_notes, blockers, template_reply) strictly in English.')
    headers={'Authorization':'Bearer '+C.OPENROUTER_KEY,'Content-Type':'application/json','HTTP-Referer':C.OPENROUTER_SITE_URL,'X-Title':'Fabra sync automation analysis'}
    items=[{'id':p['id'],'source':p.get('source'),'external_id':p.get('external_id'),'title':p.get('title'),'description':str(p.get('description') or '')[:3000],'price':float(p.get('price') or 0),'currency':p.get('currency'),'source_status':p.get('source_status')} for p in projects]
    prompt='Батч проектов:\n'+json.dumps({'projects':items},ensure_ascii=False,default=str)
    results=[]
    def _save(p,data):
        data=dict(data);data.update({'model':model,'automation_requested':True,'status':'completed'})
        verdict=str(data.get('verdict') or '');policy=str(data.get('policy_verdict') or '');human=bool(data.get('human_required'))
        reply=str(data.get('template_reply') or '').strip()
        if human or verdict=='no' or policy in ('scam_risk','disallowed','restricted'):
            reply=''  # непроходящие шаблонный ответ не получают
        category=str(data.get('category') or '').strip()
        if not (verdict in ('yes','conditional') and policy=='allowed' and not human):
            category='Отзыв'  # аккаунты/отзывы/реферальные/любое участие человека — помечаем и не утверждаем
        score_val=data.get('final_score',data.get('score'))
        try:score_num=int(round(float(score_val))) if score_val is not None else 0
        except (TypeError,ValueError):score_num=0
        dispatch_error=''
        # РУЧНОЙ РЕЖИМ: автоматической передачи исполнителю больше нет.
        # Отбор моделью лишь предлагает, решение принимает человек. Флаг
        # оставлен, чтобы к прежнему поведению можно было вернуться одной
        # переменной, не переписывая код.
        if (score_num>=40 and not human and verdict in ('yes','conditional')
                and policy=='allowed' and p['status'] in ('new','analyze')):
            if os.environ.get('FABRA_AUTO_DISPATCH','0')!='1':
                from_status=p['status']
                if 'awaiting_customer' in PROJECT_TRANSITIONS.get(from_status,set()):
                        # своё соединение: курсор в этой функции живёт
                        # лишь внутри with-блока, отсюда он недоступен
                        _mc=db(); _ok=False; _why=''
                        try:
                            with _mc.cursor() as _cur:
                                _ok,_why=_set_project_status(_cur,p['id'],
                                    'awaiting_customer',
                                    'прошёл отбор модели, ждёт решения владельца')
                            _mc.commit()
                        finally:
                            _mc.close()
                        return {'id':p['id'],'ok':bool(_ok),'moved':bool(_ok),
                                'why':_why,'status':'awaiting_customer',
                                'score':score_num,'verdict':verdict,'category':category,
                                'auto_dispatched':False,'manual':True,
                                'template_reply':data.get('template_reply','')}
        if score_num>=40 and not human and verdict in ('yes','conditional') and policy=='allowed' and p['status'] in ('new','analyze'):
            import ingest as ING
            # ПЕСОЧНИЦА: единый Hermes-исполнитель ПЕРВЫМ. Владелец отверг каталог персон,
            # но раньше эта ветка была лишь запасной, и подбор персоны (например neuro-photo)
            # успешно перехватывал заказ. Теперь только при отказе оркестратора идём к персонам.
            if str(p.get('source') or '').lower()=='sandbox':
                try:
                    import hashlib as _hl2, orcrm_bridge as _ORC2
                    _num2=str(p['source'])[:2].upper()+'-'+_hl2.sha1(('%s:%s'%(p['source'],p['external_id'])).encode()).hexdigest()[:8]
                    _o2=_ORC2.intake(number=_num2,title=p.get('title') or ('Заказ песочницы '+str(p['external_id'] or '')),body=(p.get('description') or ''))
                    try:
                        _mats2=_ORC2.push_sandbox_materials(str(p.get('external_id') or ''),task_id=_o2.get('task_id'))
                        _ok2=sum(1 for m in _mats2 if m.get('ok'))
                        _merr2='' if _ok2 or not _mats2 else ' (материалы не отдались)'
                        if _mats2 and _ok2<len(_mats2):_merr2+=' [часть материалов не залилась]'
                    except Exception as _me2:
                        _mats2=[];_ok2=0;_merr2=' (ошибка заливки материалов: %s)'%str(_me2)[:100]
                    _note2='Единый Hermes-исполнитель через ORCRM, задача #%s, материалов: %d%s'%(_o2.get('task_id') or '?',_ok2,_merr2)
                    c0=db()
                    try:
                        with c0.cursor() as cur:cur.execute("UPDATE market_projects SET analysis_json=%s,analysis_model=%s,analysis_status='completed',status='accepted',status_note=%s,analyzed_at=NOW(),order_number=%s WHERE id=%s",(json.dumps(data,ensure_ascii=False),model,_note2,(_o2.get('number') or _num2),p['id']))
                        c0.commit()
                    finally:c0.close()
                    return {'id':p['id'],'ok':True,'status':'accepted','auto_dispatched':True,'executor':'hermes','orcrm_task_id':_o2.get('task_id'),'order_number':_o2.get('number') or _num2,'materials_pushed':_ok2,'score':score_num,'verdict':verdict,'category':category,'template_reply':bool(reply)}
                except Exception as _e2:
                    dispatch_error='оркестратор: %s'%str(_e2)[:160]
            dres=ING.ingest({'source':p['source'],'external_id':p['external_id'],'title':p.get('title') or '','description':p.get('description') or '','price':p.get('price'),'client':p.get('client') or '','slug':p.get('suggested_agent_slug') or ''})
            if dres.get('ok'):
                c2=db()
                try:
                    with c2.cursor() as cur:cur.execute("UPDATE market_projects SET analysis_json=%s,analysis_model=%s,analysis_status='completed',status='accepted',status_note='Авто-диспетч: score>=40',analyzed_at=NOW(),agent_slug=%s,order_number=%s WHERE id=%s",(json.dumps(data,ensure_ascii=False),model,dres.get('agent') or '',dres.get('number') or '',p['id']))
                    c2.commit()
                finally:c2.close()
                return {'id':p['id'],'ok':True,'status':'accepted','auto_dispatched':True,'order_number':dres.get('number'),'agent':dres.get('agent'),'score':score_num,'verdict':verdict,'category':category,'template_reply':bool(reply)}
            dispatch_error=str(dres.get('error') or '')[:200]
            # Каталог из 32 персон владелец отверг: для песочницы заказ уходит
            # единому Hermes-исполнителю через оркестратор, а не ищет персону.
            if str(p.get('source') or '').lower()=='sandbox':
                try:
                    import hashlib as _hl, orcrm_bridge as _ORC
                    _num=str(p['source'])[:2].upper()+'-'+_hl.sha1(('%s:%s'%(p['source'],p['external_id'])).encode()).hexdigest()[:8]
                    _o=_ORC.intake(
                        number=_num,
                        title=p.get('title') or ('Заказ песочницы '+str(p['external_id'] or '')),
                        body=(p.get('description') or ''),
                    )
                    # Материалы заказа: песочница -> ORCRM -> текст задания. Без этого
                    # исполнитель работает вслепую (в логе: «ищу logo_source.png»).
                    try:
                        _mats=_ORC.push_sandbox_materials(str(p.get('external_id') or ''),task_id=_o.get('task_id'))
                        _ok=sum(1 for m in _mats if m.get('ok'))
                        _merr='' if _ok or not _mats else ' (материалы не отдались)'
                        if _mats and _ok<len(_mats):_merr+=' [часть материалов не залилась]'
                    except Exception as _me:
                        _mats=[]; _ok=0; _merr=' (ошибка заливки материалов: %s)'%str(_me)[:100]
                    _note='Единый Hermes-исполнитель через ORCRM, задача #%s, материалов: %d%s'%(_o.get('task_id') or '?',_ok,_merr)
                    c3=db()
                    try:
                        with c3.cursor() as cur:cur.execute("UPDATE market_projects SET analysis_json=%s,analysis_model=%s,analysis_status='completed',status='accepted',status_note=%s,analyzed_at=NOW(),order_number=%s WHERE id=%s",(json.dumps(data,ensure_ascii=False),model,_note,(_o.get('number') or _num),p['id']))
                        c3.commit()
                    finally:c3.close()
                    return {'id':p['id'],'ok':True,'status':'accepted','auto_dispatched':True,'executor':'hermes','orcrm_task_id':_o.get('task_id'),'order_number':_o.get('number') or _num,'materials_pushed':_ok,'score':score_num,'verdict':verdict,'category':category,'template_reply':bool(reply)}
                except Exception as _e:
                    dispatch_error=((dispatch_error+'; ') if dispatch_error else '')+('оркестратор: %s'%str(_e)[:160])
        c2=db()
        try:
            with c2.cursor() as cur:cur.execute("UPDATE market_projects SET analysis_json=%s,analysis_model=%s,analysis_status='completed',status='analyze',status_note=%s,analyzed_at=NOW(),response_category=%s WHERE id=%s",(json.dumps(data,ensure_ascii=False),model,'Синхронный анализ завершён'+('; авто-диспетч не удался: '+dispatch_error if dispatch_error else ''),category[:64],p['id']))
            c2.commit()
        finally:c2.close()
        return {'id':p['id'],'ok':True,'status':'analyze','score':score_num,'verdict':verdict,'category':category,'template_reply':bool(reply),'auto_dispatch_failed':bool(dispatch_error),'dispatch_error':dispatch_error}
    async def eval_batch():
        async with httpx.AsyncClient(timeout=560) as client:r=await client.post('https://openrouter.ai/api/v1/chat/completions',headers=headers,json={'model':model,'messages':[{'role':'system','content':system},{'role':'user','content':prompt}],'temperature':0.1,'max_tokens':30000})
        if r.status_code>=400:raise RuntimeError(f'OpenRouter {r.status_code}: {r.text[:400]}')
        content=(r.json().get('choices') or [{}])[0].get('message',{}).get('content','') or ''
        cleaned=content.strip()
        if cleaned.startswith('```'):
            cleaned=cleaned.split('\n',1)[1] if '\n' in cleaned else cleaned
            cleaned=cleaned.rsplit('```',1)[0].strip()
        def _pick(s,depth=0):
            out=[]
            if depth>4:return out
            stack=[];in_str=False;esc=False
            for i,ch in enumerate(s):
                if in_str:
                    if esc:esc=False
                    elif ch==chr(92):esc=True
                    elif ch=='"':in_str=False
                    continue
                if ch=='"':in_str=True
                elif ch in '[{':stack.append((ch,i))
                elif ch in ']}':
                    if not stack:continue
                    op,oi=stack.pop()
                    if op!='{':continue
                    chunk=s[oi:i+1]
                    try:o=json.loads(chunk)
                    except Exception:
                        out.extend(_pick(chunk,depth+1));continue
                    if isinstance(o,dict) and o.get('id') is not None:out.append(o)
                    elif isinstance(o,dict) and isinstance(o.get('projects'),list):
                        out.extend([x for x in o['projects'] if isinstance(x,dict) and x.get('id') is not None])
                    elif isinstance(o,list):
                        out.extend([x for x in o if isinstance(x,dict) and x.get('id') is not None])
            return out
        def _salvage(s):
            if not s.startswith('{'):
                i=s.find('{')
                s=s[i:] if i>=0 else s
            try:
                return json.loads(s)
            except Exception:pass
            seen=set();uniq=[]
            for e in _pick(s):
                k=e.get('id')
                if k in seen:continue
                seen.add(k);uniq.append(e)
            return {'projects':uniq}
        data=_salvage(cleaned)
        entries=data.get('projects') if isinstance(data.get('projects'),list) else (data if isinstance(data,list) else [])
        by_id={}
        for e in entries:
            if isinstance(e,dict) and e.get('id') is not None:by_id[_int_id(e.get('id'))]=e
        return by_id
    import re as _re
    def _int_id(v):
        try:return int(str(v).strip())
        except Exception:return -1
    try:
        by_id=await eval_batch()
        for p in projects:
            e=by_id.get(p['id'])
            if not e:results.append({'id':p['id'],'ok':False,'status':'new','error':'no evaluation for id in batch response'})
            else:results.append(_save(p,e))
    except Exception as ex:
        # one repair attempt on the whole batch
        try:
            async with httpx.AsyncClient(timeout=560) as client:rr=await client.post('https://openrouter.ai/api/v1/chat/completions',headers=headers,json={'model':model,'messages':[{'role':'system','content':system},{'role':'user','content':prompt+'\nПредыдущий ответ не разобран: '+str(ex)[:200]+'. Верни только один валидный JSON {"projects":[...]} со всеми id.'}],'temperature':0.0,'max_tokens':30000})
            content=(rr.json().get('choices') or [{}])[0].get('message',{}).get('content','') or ''
            cleaned=content.strip()
            if cleaned.startswith('```'):
                cleaned=cleaned.split('\n',1)[1] if '\n' in cleaned else cleaned
                cleaned=cleaned.rsplit('```',1)[0].strip()
            if not cleaned.startswith('{') and '{' in cleaned: cleaned=cleaned[cleaned.find('{'):]
            def _pick(s,depth=0):
                out=[]
                if depth>4:return out
                stack=[];in_str=False;esc=False
                for i,ch in enumerate(s):
                    if in_str:
                        if esc:esc=False
                        elif ch==chr(92):esc=True
                        elif ch=='"':in_str=False
                        continue
                    if ch=='"':in_str=True
                    elif ch in '[{':stack.append((ch,i))
                    elif ch in ']}':
                        if not stack:continue
                        op,oi=stack.pop()
                        if op!='{':continue
                        chunk=s[oi:i+1]
                        try:o=json.loads(chunk)
                        except Exception:
                            out.extend(_pick(chunk,depth+1));continue
                        if isinstance(o,dict) and o.get('id') is not None:out.append(o)
                        elif isinstance(o,dict) and isinstance(o.get('projects'),list):
                            out.extend([x for x in o['projects'] if isinstance(x,dict) and x.get('id') is not None])
                        elif isinstance(o,list):
                            out.extend([x for x in o if isinstance(x,dict) and x.get('id') is not None])
                return out
            def _salvage(s):
                if not s.startswith('{'):
                    i=s.find('{')
                    s=s[i:] if i>=0 else s
                try:
                    return json.loads(s)
                except Exception:pass
                seen=set();uniq=[]
                for e in _pick(s):
                    k=e.get('id')
                    if k in seen:continue
                    seen.add(k);uniq.append(e)
                return {'projects':uniq}
            data=_salvage(cleaned)
            entries=data.get('projects') if isinstance(data.get('projects'),list) else (data if isinstance(data,list) else [])
            by_id={}
            for e in entries:
                if isinstance(e,dict) and e.get('id') is not None:by_id[_int_id(e.get('id'))]=e
            for p in projects:
                e=by_id.get(p['id'])
                if not e:results.append({'id':p['id'],'ok':False,'status':'new','error':'no evaluation for id after repair'})
                else:results.append(_save(p,e))
        except Exception as ex2:
            return JSONResponse({'ok':False,'error':'batch evaluation failed: '+str(ex2)[:400],'model':model},502)
    return JSONResponse({'ok':True,'selected':len(projects),'completed':sum(1 for x in results if x['ok']),'results':results,'model':model})


# Marketplace opportunity workflow is separate from orders and public agents.
import project_mvp as _project_mvp
_project_mvp.install(app, db, _admin_ok, _parser_catalog_payload)
import sandbox_backend as _sandbox_backend
_sandbox_backend.install(app, db, _admin_ok)
import project_simulator as _project_simulator
_project_simulator.install(app, db, _admin_ok)
import calibration as _calibration
_calibration.install(app, db, _admin_ok)
import dagi_admin as _dagi_admin
_dagi_admin.install(app, _admin_ok)
import dagi_debug as _dagi_debug
_dagi_debug.install(app, db, _admin_ok)
import fabra_catalogue as _fabra_catalogue
_fabra_catalogue.install(app, db, _admin_ok)
import fabra_chat as _fabra_chat
_fabra_chat.install(app, db, _admin_ok)
import fabra_events as _fabra_events
_fabra_events.install(app, db, _admin_ok)


# ─────────────────────────────────────────────────────────────────────────
# РАБОЧИЙ ПОТОК ПРОЕКТА
#
# Раньше статус менялся в трёх местах кода по-разному: батч затирал его на
# 'analyze' до проверки отбора, ingest писал 'accepted' мимо всех проверок,
# а решение заказчика вообще не было отдельным шагом. В итоге проект нельзя
# было ни отследить, ни вернуть в работу. Здесь один словарь статусов, одна
# таблица разрешённых переходов и одна функция смены статуса — чтобы нельзя
# было перевести проект из «Готово» обратно в «На анализе» мимо проверки.
# ─────────────────────────────────────────────────────────────────────────

PROJECT_STATUSES = {
    'new':              'Получен',
    'received':         'Получен',
    'analyze':          'На анализе',
    'deferred':         'Отсеян',
    'awaiting_customer':'Ждёт заказчика',
    'customer_declined':'Заказчик отказал',
    'approved':         'Одобрен',
    'dispatched':       'Передан Win',
    'in_work':          'В работе',
    'done':             'Готово',
    'failed':           'Провал',
}

# Откуда куда можно. Ключ — текущий статус, значение — куда разрешено.
# 'done' разрешено вернуть в 'failed': результат может оказаться мусором,
# и заказчик вправе потребовать переделки.
PROJECT_TRANSITIONS = {
    # 'new' — это как приходит проект из парсера, то же самое, что 'received'.
    'new':              {'analyze', 'awaiting_customer', 'deferred', 'failed'},
    'received':          {'analyze', 'awaiting_customer', 'deferred', 'failed'},
    'analyze':           {'awaiting_customer', 'approved', 'customer_declined', 'deferred', 'failed'},
    'awaiting_customer': {'approved', 'customer_declined', 'failed'},
    'approved':          {'dispatched', 'customer_declined', 'failed'},
    'dispatched':        {'in_work', 'failed'},
    'in_work':           {'done', 'failed'},
    'failed':            {'analyze', 'received', 'deferred'},
    'deferred':          {'received', 'analyze'},
    'customer_declined': {'received', 'analyze'},
    'done':              {'failed'},
}

# Статусы, из которых проект уже не вернуть назад без явного сброса.
PROJECT_TERMINAL = {'done', 'deferred', 'customer_declined'}

# Куда переводит модель, когда проект годен к работе. Раньше это решалось
# внутри батча одной строкой условия, и откатить решение было нельзя.
_STATUS_ON_PASS = 'awaiting_customer'

PROJECT_RESULT_DIR = os.getenv('FABRA_PROJECT_RESULTS', '/var/lib/fabra/project_results')


def _flow_ensure_columns():
    """Однократная миграция: колонки жизненного цикла. IF NOT EXISTS
    делает её безопасной при каждом старте, но дёшево не запускать её в
    каждом запросе — поэтому один раз на процесс."""
    want = {
        'dispatched_at':     'DATETIME NULL',
        'work_started_at':   'DATETIME NULL',
        'work_finished_at':  'DATETIME NULL',
        'executor':          'VARCHAR(96) NULL',
        'result_summary':    'TEXT NULL',
        'result_files':      'TEXT NULL',
        'customer_decision': 'VARCHAR(24) NULL',
        'customer_decision_at': 'DATETIME NULL',
    }
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute('SHOW COLUMNS FROM market_projects')
            have = {r['Field'] for r in cur.fetchall()}
            for col, ddl in want.items():
                if col not in have:
                    cur.execute('ALTER TABLE market_projects ADD COLUMN %s %s' % (col, ddl))
            cur.execute("UPDATE market_projects SET status='received' WHERE status IN ('new','queued')")
        c.commit()
    finally:
        c.close()


def _can_transition(cur_from, cur_to):
    """Разрешён ли переход. Отдельная функция, чтобы правило читалось
    как правило, а не пряталось внутри UPDATE."""
    if cur_from == cur_to:
        return True
    return cur_to in PROJECT_TRANSITIONS.get(cur_from, set())


def _transition_note(cur_from, cur_to, extra=''):
    lab_from = PROJECT_STATUSES.get(cur_from, cur_from)
    lab_to = PROJECT_STATUSES.get(cur_to, cur_to)
    base = '%s → %s' % (lab_from, lab_to)
    if extra:
        base += ': ' + str(extra)[:400]
    return base


def _set_project_status(cur, pid, to, extra='', allow_bypass=False, actor='flow'):
    """Единая точка смены статуса. Возвращает (True, причина) либо
    (False, причина отказа) — вызывающий сам решает, писать ли в skipped."""
    cur.execute('SELECT id,status,title FROM market_projects WHERE id=%s LIMIT 1', (pid,))
    row = cur.fetchone()
    if not row:
        return False, 'проект не найден'
    old = str(row.get('status') or 'received')
    if not allow_bypass and not _can_transition(old, to):
        allowed = ', '.join(sorted(PROJECT_STATUSES.get(a, a) for a in PROJECT_TRANSITIONS.get(old, set()))) or 'нет доступных переходов'
        return False, 'из «%s» нельзя в «%s». Доступно: %s' % (
            PROJECT_STATUSES.get(old, old), PROJECT_STATUSES.get(to, to), allowed)
    cur.execute('UPDATE market_projects SET status=%s,status_note=%s,parser_updated_at=NOW() WHERE id=%s',
                (to, _transition_note(old, to, extra), pid))
    # Живой лог: кто перевёл, откуда и куда. Логируем именно здесь,
    # потому что это единственная точка смены статуса — иначе события
    # расходятся по разным веткам кода.
    try:
        _tt = str(row.get('title') or '')[:200]
        log_event('status', actor=actor or 'flow', project_id=pid,
                  source=row.get('source'), external_id=row.get('external_id'),
                  title=_tt, from_status=old, to_status=to,
                  note=str(extra or '')[:400])
    except Exception:
        pass
    return True, ''


def _flow_ids(body):
    raw = body.get('ids')
    out = []
    if isinstance(raw, (list, tuple, set)):
        for v in raw:
            try:
                n = int(str(v).strip())
                if n > 0:
                    out.append(n)
            except Exception:
                continue
    elif raw not in (None, ''):
        try:
            n = int(str(raw).strip())
            if n > 0:
                out.append(n)
        except Exception:
            pass
    seen, uniq = set(), []
    for n in out:
        if n not in seen:
            seen.add(n)
            uniq.append(n)
    return uniq[:500]


# ── админские переходы ────────────────────────────────────────────────────

@app.post('/api/admin/market-projects/transition')
async def admin_market_transition(req: Request):
    """Смена статуса пачкой проектов. Проверяет каждый переход по таблице
    PROJECT_TRANSITIONS и честно возвращает список отказов, а молча
    меняет не всё."""
    if not _admin_ok(req):
        return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    b = await req.json()
    ids = _flow_ids(b)
    to = str(b.get('to') or '').strip()[:32]
    if not ids:
        return JSONResponse({'ok': False, 'error': 'ids are empty'}, 400)
    if to not in PROJECT_STATUSES:
        return JSONResponse({'ok': False, 'error': 'unknown status: ' + to}, 400)
    changed, skipped = 0, []
    c = db()
    try:
        with c.cursor() as cur:
            for pid in ids:
                ok, why = _set_project_status(cur, pid, to, b.get('note') or '')
                if ok:
                    changed += 1
                else:
                    skipped.append({'id': pid, 'reason': why})
        c.commit()
    finally:
        c.close()
    return JSONResponse({'ok': True, 'changed': changed, 'skipped': skipped,
                         'to': to, 'label': PROJECT_STATUSES[to]})


@app.post('/api/admin/market-projects/customer-decision')
async def admin_market_customer_decision(req: Request):
    """Решение заказчика по отклику. Только этот шаг открывает дорогу к
    работе: одобренный проект можно передать исполнителю, отказавшийся —
    закрывается. Пока этого шага не было, «принято» в базе означало лишь
    метку, а заказчик получал результат, никого не наняв."""
    if not _admin_ok(req):
        return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    b = await req.json()
    ids = _flow_ids(b)
    decision = str(b.get('decision') or '').strip().lower()
    if decision not in ('approved', 'declined'):
        return JSONResponse({'ok': False, 'error': "decision must be 'approved' or 'declined'"}, 400)
    if not ids:
        return JSONResponse({'ok': False, 'error': 'ids are empty'}, 400)
    target = 'approved' if decision == 'approved' else 'customer_declined'
    label = 'заказчик одобрил' if decision == 'approved' else 'заказчик отказал'
    changed, skipped = 0, []
    c = db()
    try:
        with c.cursor() as cur:
            for pid in ids:
                ok, why = _set_project_status(cur, pid, target, label, allow_bypass=False)
                if ok:
                    changed += 1
                    cur.execute('UPDATE market_projects SET customer_decision=%s,'
                                'customer_decision_at=NOW() WHERE id=%s', (decision, pid))
                else:
                    skipped.append({'id': pid, 'reason': why})
        c.commit()
    finally:
        c.close()
    return JSONResponse({'ok': True, 'changed': changed, 'skipped': skipped,
                         'decision': decision, 'label': PROJECT_STATUSES[target]})


@app.post('/api/admin/market-projects/dispatch')
async def admin_market_dispatch(req: Request):
    """Передача одобренных проектов исполнителю на Windows.

    Передавать можно только то, что заказчик одобрил: это и есть тот
    предохранитель, которого не хватало — раньше заказ уходил в работу
    сразу после отбора моделью."""
    if not _admin_ok(req):
        return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    b = await req.json()
    ids = _flow_ids(b)
    if not ids:
        return JSONResponse({'ok': False, 'error': 'ids are empty'}, 400)
    dispatched, skipped = 0, []
    c = db()
    try:
        with c.cursor() as cur:
            for pid in ids:
                cur.execute('SELECT id,status,title FROM market_projects WHERE id=%s LIMIT 1', (pid,))
                row = cur.fetchone()
                if not row:
                    skipped.append({'id': pid, 'reason': 'проект не найден'})
                    continue
                if str(row.get('status')) != 'approved':
                    skipped.append({'id': pid, 'reason': 'передавать можно только одобренное заказчиком, а это «%s»'
                                    % PROJECT_STATUSES.get(str(row.get('status')), row.get('status'))})
                    continue
                cur.execute("UPDATE market_projects SET status='dispatched',"
                            "status_note=%s,dispatched_at=NOW(),parser_updated_at=NOW() WHERE id=%s",
                            (_transition_note('approved', 'dispatched', 'передан исполнителю Win'), pid))
                # Заказ — единица общения с клиентом и денег. Без него
                # результат работы доставить некуда: очередь доставки
                # читает заказы, а не проекты.
                _pn=_ensure_order_for_project(pid, row)
                if _pn:
                    cur.execute("UPDATE market_projects SET order_number=%s WHERE id=%s",
                                (_pn, pid))
                    row['order_number']=_pn
                dispatched += 1
        c.commit()
    finally:
        c.close()
    return JSONResponse({'ok': True, 'dispatched': dispatched, 'skipped': skipped})


# ── сторона исполнителя (Windows) ────────────────────────────────────────

def _find_project(cur, source, external_id):
    cur.execute('SELECT * FROM market_projects WHERE source=%s AND external_id=%s LIMIT 1',
                (str(source)[:64], str(external_id)[:191]))
    return cur.fetchone()


def _win_task_view(r):
    return {
        'id': r.get('id'),
        'source': r.get('source'),
        'external_id': r.get('external_id'),
        'title': r.get('title') or '',
        'description': str(r.get('description') or '')[:4000],
        'price': float(r.get('price') or 0),
        'currency': r.get('currency') or 'RUB',
        'status': r.get('status'),
        'client': r.get('client') or '',
        'project_url': r.get('project_url') or '',
        'dispatched_at': str(r.get('dispatched_at') or ''),
    }


@app.get('/api/win/work')
def win_work(req: Request, limit: int = 5):
    """Очередь для исполнителя: проекты, переданные и ещё не взятые."""
    err = _parser_guard(req)
    if err:
        return err
    limit = max(1, min(20, int(limit or 5)))
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM market_projects WHERE status='dispatched' "
                        "ORDER BY dispatched_at ASC, id ASC LIMIT %s", (limit,))
            tasks = [_win_task_view(r) for r in cur.fetchall()]
        return JSONResponse({'ok': True, 'count': len(tasks), 'tasks': tasks})
    finally:
        c.close()


@app.post('/api/win/claim')
async def win_claim(req: Request):
    """Исполнитель берёт проект в работу."""
    err = _parser_guard(req)
    if err:
        return err
    b = await req.json()
    worker = str(b.get('worker') or '').strip()[:96] or 'win'
    c = db()
    try:
        with c.cursor() as cur:
            row = _find_project(cur, b.get('source'), b.get('external_id'))
            if not row:
                return JSONResponse({'ok': False, 'error': 'project not found'}, 404)
            st = str(row.get('status'))
            if st != 'dispatched':
                return JSONResponse({'ok': False,
                                     'error': 'project is in status «%s», not «Передан Win»'
                                              % PROJECT_STATUSES.get(st, st)}, 409)
            cur.execute("UPDATE market_projects SET status='in_work',executor=%s,"
                        "work_started_at=NOW(),status_note=%s,parser_updated_at=NOW() WHERE id=%s",
                        (worker, _transition_note('dispatched', 'in_work', 'взял ' + worker), row['id']))
        c.commit()
        try:
            log_event('claim', actor=str(worker or 'executor')[:40],
                      project_id=row['id'], source=row.get('source'),
                      external_id=row.get('external_id'),
                      title=str(row.get('title') or '')[:200],
                      from_status='dispatched', to_status='in_work',
                      note='исполнитель взял проект')
        except Exception:
            pass
        return JSONResponse({'ok': True, 'id': row['id'], 'status': 'in_work', 'worker': worker})
    finally:
        c.close()


@app.post('/api/win/result')
async def win_result(req: Request):
    """Исполнитель возвращает результат. Файлы принимаются в base64 и
    раскладываются на диск — без этого «готово» означало бы пустоту."""
    err = _parser_guard(req)
    if err:
        return err
    b = await req.json()
    summary = str(b.get('summary') or '').strip()[:4000]
    files = b.get('files') or []
    if not isinstance(files, list):
        files = []
    # Работа сдаётся файлом. Текст без файла — это не результат:
    # раньше такие проходили как «готово», и клиенту уходило нечего.
    # Возвращаем в работу с объяснением вместо тихой пустоты.
    if not files:
        try:
            c0 = db()
            with c0.cursor() as cur0:
                cur0.execute("SELECT id,status,order_number FROM market_projects "
                             "WHERE id=%s LIMIT 1", (int(b.get('project_id') or 0),))
                _r0 = cur0.fetchone()
                # UPDATE держим внутри with: раньше он уходил на закрытый
                # курсор, исключение глоталось, а статус не менялся
                if _r0:
                    cur0.execute(
                        "UPDATE market_projects SET status='in_work',status_note=%s,"
                        "parser_updated_at=NOW() WHERE id=%s",
                        ('результат без файла — работа не сдана, ждём файл',
                         _r0['id']))
            c0.commit()
            c0.close()
            try:
                log_event('fail', actor='executor', project_id=int(b.get('project_id') or 0),
                          order_number=(_r0 or {}).get('order_number'),
                          from_status=(str((_r0 or {}).get('status') or '')),
                          to_status='in_work',
                          note='пришёл результат без файла — вернули в работу')
            except Exception:
                pass
        except Exception:
            pass
        return JSONResponse({'ok': False,
                             'error': 'a result without a file is not accepted: '
                                      'attach the work file'},
                            status_code=409)
    saved, problems = [], []
    if files:
        import base64 as _b64
        import re as _re
        try:
            os.makedirs(PROJECT_RESULT_DIR, exist_ok=True)
        except Exception as e:
            problems.append('не создать папку результатов: %s' % e)
    c = db()
    try:
        with c.cursor() as cur:
            row = _find_project(cur, b.get('source'), b.get('external_id'))
            if not row:
                return JSONResponse({'ok': False, 'error': 'project not found'}, 404)
            st = str(row.get('status'))
            # Только после явного взятия в работу. Иначе «готово» мог
            # прилететь по проекту, который никто не начинал.
            if st != 'in_work':
                return JSONResponse({'ok': False,
                                     'error': 'not expecting a result: project is in status «%s»'
                                              % PROJECT_STATUSES.get(st, st)}, 409)
            sub = os.path.join(PROJECT_RESULT_DIR, str(row['id']))
            for f in files[:10]:
                if not isinstance(f, dict):
                    continue
                name = _re.sub(r'[^A-Za-z0-9._-]', '_', str(f.get('name') or 'result.bin'))[:120] or 'result.bin'
                blob = f.get('content_b64') or ''
                try:
                    raw = _b64.b64decode(str(blob), validate=False)
                except Exception as e:
                    problems.append('%s: не base64 (%s)' % (name, e))
                    continue
                if not raw:
                    problems.append('%s: пусто' % name)
                    continue
                if len(raw) > 40 * 1024 * 1024:
                    problems.append('%s: больше 40 МБ, не принят' % name)
                    continue
                try:
                    os.makedirs(sub, exist_ok=True)
                    path = os.path.join(sub, name)
                    with open(path, 'wb') as fh:
                        fh.write(raw)
                    saved.append({'name': name, 'size': len(raw), 'path': path})
                except Exception as e:
                    problems.append('%s: не записался (%s)' % (name, e))
            cur.execute("UPDATE market_projects SET status='done',result_summary=%s,result_files=%s,"
                        "work_finished_at=NOW(),status_note=%s,parser_updated_at=NOW() WHERE id=%s",
                        (summary, json.dumps(saved, ensure_ascii=False),
                         _transition_note(st, 'done', 'результат получен'), row['id']))

        # Результат нужен не только проекту: клиенту его доставляет
        # исполнитель через очередь доставок, а та читает заказы.
        _on=row.get('order_number') or ''
        if not _on:
            _on=_ensure_order_for_project(row['id'], row)
        if _on:
            _ost=dict(_q_read(_on))
            _ost['result_summary']=str(summary or '')[:4000]
            # берём saved, а не files: в files из запроса нет пути,
            # и доставщик искал файл по пустой строке — падал всегда.
            _ost['result_files']=[{'name':str(f.get('name') or 'file'),
                                   'path':str(f.get('path') or ''),
                                   'size':int(f.get('size') or 0)}
                                  for f in (saved or []) if isinstance(f, dict)][:5]
            _ost['result_ready_at']=now()
            _ost['title']=str(row.get('title') or '')[:200]
            _ost['delivered']=False
            _q_write(_on, _ost)
        c.commit()
        try:
            log_event('result', actor=str(row.get('executor') or 'executor')[:40],
                      project_id=row['id'], order_number=row.get('order_number'),
                      source=row.get('source'), external_id=row.get('external_id'),
                      title=str(row.get('title') or '')[:200],
                      from_status='in_work', to_status='done',
                      note=str(summary or '')[:300])
        except Exception:
            pass
        return JSONResponse({'ok': True, 'id': row['id'], 'status': 'done',
                             'files': saved, 'problems': problems})
    finally:
        c.close()


@app.post('/api/win/fail')
async def win_fail(req: Request):
    """Исполнитель честно сообщил, что не справился. Раньше был только
    один исход — «готово», поэтому неудачи выглядели как успех."""
    err = _parser_guard(req)
    if err:
        return err
    b = await req.json()
    reason = str(b.get('reason') or '').strip()[:600] or 'исполнитель не указал причину'
    c = db()
    try:
        with c.cursor() as cur:
            row = _find_project(cur, b.get('source'), b.get('external_id'))
            if not row:
                return JSONResponse({'ok': False, 'error': 'project not found'}, 404)
            st = str(row.get('status'))
            ok, why = _set_project_status(cur, row['id'], 'failed', reason)
            if not ok:
                return JSONResponse({'ok': False, 'error': why}, 409)
        c.commit()
        try:
            log_event('fail', actor='executor', project_id=row['id'],
                      source=row.get('source'), external_id=row.get('external_id'),
                      title=str(row.get('title') or '')[:200],
                      from_status=str(row.get('status') or ''), to_status='failed',
                      note=str(reason or '')[:300])
        except Exception:
            pass
        return JSONResponse({'ok': True, 'id': row['id'], 'status': 'failed', 'reason': reason})
    finally:
        c.close()


# Статусы и счётчики нужны админке для витрины плиток.
@app.get('/api/admin/market-projects/flow')
def admin_market_flow(req: Request):
    if not _admin_ok(req):
        return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT status,COUNT(*) n FROM market_projects GROUP BY status')
            counts = {str(r['status']): int(r['n']) for r in cur.fetchall()}
            cur.execute("SELECT status,COUNT(*) n FROM orders GROUP BY status")
            orders = {str(r['status']): int(r['n']) for r in cur.fetchall()}
        # 'new' и 'received' — одно и то же состояние из разных эпох.
        # Показываем одну плитку, иначе владелец видит два «Получен».
        merged = dict(counts)
        if 'new' in merged:
            merged['received'] = merged.get('received', 0) + merged.pop('new')
        statuses = [{'key': k, 'label': v, 'count': merged.get(k, 0)}
                    for k, v in PROJECT_STATUSES.items() if k != 'new']
        return JSONResponse({
            'ok': True,
            'statuses': statuses,
            'counts': counts,
            'transitions': {k: sorted(v) for k, v in PROJECT_TRANSITIONS.items()},
            'terminal': sorted(PROJECT_TERMINAL),
            'orders': orders,
            'win_queue': counts.get('dispatched', 0),
        })
    finally:
        c.close()


try:
    _flow_ensure_columns()
except Exception as _fe:
    import logging as _lg
    _lg.getLogger('fabra').warning('миграция потока проекта не прошла: %s', _fe)


# ─────────────────────────────────────────────────────────────────────────
# ДОСТАВКА ВОПРОСА ЗАКАЗЧИКУ
#
# Вопрос отправляется браузером на бирже, а браузер живёт на Windows.
# Значит отправка обязана жить на Windows, а сервер лишь держит очередь.
# Раньше здесь был вызов bun msg.ts прямо с Linux — он не мог сработать
# никогда: ни bun, ни msg.ts, ни браузера на этом хосте нет.
#
#   GET  /api/win/questions        ← Windows забирает неотправленные
#   POST /api/win/question-sent    ← Windows подтверждает отправку
#   POST /api/win/question-failed  ← не вышло, вопрос ждёт с паузой
# ─────────────────────────────────────────────────────────────────────────

_Q_RETRY_PAUSE_S = 600
_Q_GENERIC = {r'Пришлите исходное фото — без него генерацию запустить нельзя.'}



def _q_state_path(number):
    import re as _re
    safe = _re.sub(r"[^0-9A-Za-z\-_.]", "", number)
    return C.WORKS_DIR / safe / "state.json"


def _q_read(number):
    p = _q_state_path(number)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def _q_write(number, st):
    p = _q_state_path(number)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def _q_pending():
    """Заказы с заданным вопросом, который ещё не ушёл заказчику."""
    con = db()
    try:
        cur = con.cursor()
        try:
            cur.execute("SELECT number, payload, source, created FROM orders "
                        "WHERE status='needinfo'")
            rows = cur.fetchall()
        finally:
            cur.close()
    finally:
        con.close()

    import datetime as _dt
    out = []
    for r in rows:
        number = r['number']
        st = _q_read(number)
        q = str(st.get('clarify_question') or '').strip()
        if not q or st.get('clarify_sent'):
            continue
        # Заведомо штампованный вопрос клиенту отправлять нельзя:
        # 93 заказа несли одну и ту же фразу про фото, не глядя на
        # суть задания. Пропускаем и помечаем, чтобы человек решил.
        if q in _Q_GENERIC:
            st.setdefault('clarify_need_human', True)
            st['clarify_need_human_reason'] = 'вопрос не связан с заданием'
            _q_write(number, st)
            continue
        if st.get('clarify_stale'):
            # вопрос задан давно: слать вслепую нельзя, ждёт решения владельца
            continue
        # после неудачи даём паузу, чтобы таймер не долбил биржу
        last = str(st.get('clarify_failed_at') or '')
        if last:
            try:
                gap = (_dt.datetime.now(_dt.timezone.utc)
                       - _dt.datetime.fromisoformat(last)).total_seconds()
                if gap < _Q_RETRY_PAUSE_S:
                    continue
            except Exception:
                pass
        payload = r['payload']
        if isinstance(payload, (str, bytes)):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = {}
        ext = str((payload or {}).get('external_id') or '').strip()
        if not ext:
            # без внешнего номера писать некуда, биржа его не знает
            continue
        out.append({
            'order': number,
            'source': r['source'],
            'external_id': ext,
            'question': q[:1000],
            'title': str(st.get('title') or '')[:200],
        })
    return out


@app.get('/api/win/questions')
async def win_questions(req: Request, limit: int = 5):
    """Очередь вопросов для Windows-исполнителя. Только неотправленные."""
    err = _parser_guard(req)
    if err:
        return err
    try:
        items = _q_pending()[:max(1, min(int(limit or 5), 20))]
        return {'ok': True, 'count': len(items), 'questions': items}
    except Exception as e:
        return JSONResponse({'ok': False, 'error': str(e)[:300]}, status_code=500)


@app.post('/api/win/question-sent')
async def win_question_sent(req: Request):
    """Windows отправил вопрос — снимаем заказ с ожидания."""
    err = _parser_guard(req)
    if err:
        return err
    b = await req.json()
    number = str(b.get('order') or '').strip()
    if not number:
        return JSONResponse({'ok': False, 'error': 'order is required'}, status_code=400)
    st = dict(_q_read(number))
    st['clarify_sent'] = True
    st['clarify_sent_at'] = now()
    st['clarify_failed_at'] = ''
    st['clarify_channel'] = str(b.get('channel') or 'marketplace')[:40]
    st['clarify_reply'] = str(b.get('note') or '')[:500]
    st.pop('clarify_stale', None)
    _q_write(number, st)
    return {'ok': True, 'order': number, 'clarify_sent': True}


@app.post('/api/win/question-failed')
async def win_question_failed(req: Request):
    """Отправка не вышла. Вопрос остаётся в очереди с паузой на повтор."""
    err = _parser_guard(req)
    if err:
        return err
    b = await req.json()
    number = str(b.get('order') or '').strip()
    if not number:
        return JSONResponse({'ok': False, 'error': 'order is required'}, status_code=400)
    st = dict(_q_read(number))
    st['clarify_failed_at'] = now()
    st['clarify_error'] = str(b.get('error') or b.get('reason') or '')[:300]
    _q_write(number, st)
    return {'ok': True, 'order': number, 'clarify_failed': True}


# ─────────────────────────────────────────────────────────────────────────
# ДОСТАВКА РЕЗУЛЬТАТА КЛИЕНТУ
#
# Это последняя разорванная связка контура. Исполнитель отдавал файл,
# файл л��жал в /var/lib/fabra/project_results, и на этом всё заканчивалось:
# клиент результата не получал, заказ навсегда оставался «в работе».
# Два разных «готово» (проект и заказ) так и не встречались.
#
# Теперь доставка проходит тем же путём, что и вопрос: сообщение может
# уйти клиенту только из браузера на Windows, значит Windows забирает
# готовые к отправке и подтверждает доставку.
#
#   GET  /api/win/deliveries   ← что отправить клиенту (текст + файлы)
#   POST /api/win/delivered    ← подтверждение, что клиент получил
# ─────────────────────────────────────────────────────────────────────────

_DELIVERY_SKIP_REASONS = {
    'clarify_stale': 'вопрос задан давно, ждёт решения владельца',
    'clarify_need_human': 'вопрос не связан с заданием, ждёт человека',
}


def _order_payload(order_no):
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT payload FROM orders WHERE number=%s", (order_no,))
            r = cur.fetchone()
    finally:
        c.close()
    if not r:
        return {}
    p = r['payload']
    if isinstance(p, (str, bytes)):
        try:
            p = json.loads(p)
        except Exception:
            return {}
    return p or {}


def _order_source(order_no):
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT source,status FROM orders WHERE number=%s", (order_no,))
            r = cur.fetchone()
    finally:
        c.close()
    return (r['source'], r['status']) if r else ('', '')


def _deliveries():
    """Заказы, у которых есть что отправить клиенту."""
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT number,payload,source,status FROM orders "
                        "WHERE status IN ('needinfo','queued','in_progress','done')")
            rows = cur.fetchall()
    finally:
        c.close()

    out = []
    for r in rows:
        number = r['number']
        st = _q_read(number)
        if st.get('delivered'):
            continue
        if st.get('clarify_need_human') or st.get('clarify_stale'):
            continue
        # сначала вопрос, если он задан и ещё не ушёл
        if st.get('clarify_question') and not st.get('clarify_sent'):
            kind = 'question'
            text = st['clarify_question']
            files = []
        else:
            # затем результат: он появляется после работы исполнителя
            files = st.get('result_files') or []
            if not files:
                continue
            if not st.get('result_summary'):
                continue
            kind = 'result'
            text = st['result_summary']
        payload = r['payload']
        if isinstance(payload, (str, bytes)):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = {}
        ext = str((payload or {}).get('external_id') or '').strip()
        if not ext:
            continue
        out.append({
            'order': number,
            'source': r['source'],
            'external_id': ext,
            'kind': kind,
            'text': str(text)[:4000],
            'files': files[:5],
            'title': str(st.get('title') or (payload or {}).get('title') or '')[:200],
        })
    return out


@app.get('/api/win/deliveries')
async def win_deliveries(req: Request, limit: int = 5):
    """Очередь доставки клиенту: сначала вопросы, затем результаты."""
    err = _parser_guard(req)
    if err:
        return err
    try:
        items = _deliveries()[:max(1, min(int(limit or 5), 20))]
        return {'ok': True, 'count': len(items), 'deliveries': items}
    except Exception as e:
        return JSONResponse({'ok': False, 'error': str(e)[:300]}, status_code=500)


@app.post('/api/win/delivered')
async def win_delivered(req: Request):
    """Клиент получил сообщение — закрываем доставку и двигаем заказ."""
    b = await req.json()
    number = str(b.get('order') or '').strip()
    if not number:
        return JSONResponse({'ok': False, 'error': 'order is required'}, status_code=400)
    st = dict(_q_read(number))
    kind = str(b.get('kind') or 'question')
    st['delivered'] = True
    st['delivered_at'] = now()
    st['delivered_kind'] = kind
    st['delivered_note'] = str(b.get('note') or '')[:500]
    if kind == 'question':
        st['clarify_sent'] = True
        st['clarify_sent_at'] = now()
        st['clarify_failed_at'] = ''
    _q_write(number, st)

    # заказ из «нужен ответ» уходит в «доставлено»: клиент узнал
    moved = ''
    src, st_old = _order_source(number)
    # Вопрос уводит заказ из «ждём ответа», результат — из «в работе».
    # Оба случая заканчиваются одним состоянием: клиент получил.
    if kind == 'question' and st_old == 'needinfo':
        _to, _from = 'delivered', 'needinfo'
        _col, _val = 'question', (st['delivered_note'] or 'вопрос отправлен')
    elif kind == 'result' and st_old in ('queued', 'in_progress', 'needinfo'):
        _to, _from = 'delivered', st_old
        _col, _val = 'result', (st['delivered_note'] or 'результат отправлен')
    else:
        _to = _from = _col = _val = None
    if _to:
        c = db()
        try:
            with c.cursor() as cur:
                cur.execute("UPDATE orders SET status=%%s, %s=%%s "
                            "WHERE number=%%s AND status=%%s" % _col,
                            (_to, _val, number, _from))
            c.commit()
        finally:
            c.close()
        moved = '%s → %s' % (_from, _to)
    return {'ok': True, 'order': number, 'kind': kind, 'moved': moved,
            'order_status': _order_source(number)[1]}


# ─────────────────────────────────────────────────────────────────────────
# НАБЛЮДЕНИЕ ЗА ОТКЛИКОМ
#
# Отклик, отправленный руками, живёт на бирже, а система про него не знает:
# заказчик ответил — в базе тишина. Здесь Windows-наблюдатель приносит
# снятый со страницы статус, и он кладётся в живую логу воронки, а
# market_projects по тому же source+external_id получает свежую пометку.
#
# Это ЧТЕНИЕ страницы и запись результата. Ничего клиенту не отправляется.
# ─────────────────────────────────────────────────────────────────────────

@app.post('/api/win/bid-status')
async def win_bid_status(req: Request):
    """Статус ручного отклика, снятый с биржи. Запись, без отправки клиенту."""
    err = _parser_guard(req)
    if err:
        return err
    try:
        b = await req.json()
    except Exception:
        return JSONResponse({'ok': False, 'error': 'json body required'}, status_code=400)

    source = str(b.get('source') or '').strip()[:32]
    external_id = str(b.get('external_id') or '').strip()[:64]
    if not source or not external_id:
        return JSONResponse({'ok': False, 'error': 'source and external_id are required'},
                            status_code=400)

    status = str(b.get('status') or '').strip()[:32]
    title = str(b.get('title') or '').strip()[:300]
    note = str(b.get('note') or '').strip()[:600]
    checked_at = str(b.get('checked_at') or '').strip()[:32]
    try:
        messages = max(0, min(int(b.get('messages') or 0), 999))
    except Exception:
        messages = 0

    _log_init()
    project_id = None
    try:
        c = db()
        try:
            with c.cursor() as cur:
                cur.execute('SELECT id FROM market_projects '
                            'WHERE source=%s AND external_id=%s LIMIT 1',
                            (source, external_id))
                row = cur.fetchone()
                project_id = row['id'] if row else None
        finally:
            c.close()
    except Exception:
        project_id = None

    # Живая лога воронки: одна строка на проверку, чтобы по отклику
    # было видно движение во времени, а не только последнее состояние.
    log_event('bid', actor='win-watch', project_id=project_id,
              source=source, external_id=external_id, title=title,
              from_status=None, to_status=status or None,
              note=note or ('сообщений: %d; проверено: %s' % (messages, checked_at)),
              ms=None)

    updated = 0
    try:
        c = db()
        try:
            with c.cursor() as cur:
                cur.execute(
                    'UPDATE market_projects SET status_note=%s, parser_updated_at=NOW() '
                    'WHERE source=%s AND external_id=%s',
                    (note or (status and 'статус отклика: %s' % status) or '',
                     source, external_id))
                updated = cur.rowcount
            c.commit()
        finally:
            c.close()
    except Exception as e:
        return JSONResponse({'ok': False, 'error': str(e)[:300],
                             'logged': True, 'project_id': project_id},
                            status_code=500)

    return {'ok': True, 'source': source, 'external_id': external_id,
            'status': status, 'messages': messages, 'title': title,
            'project_id': project_id, 'updated': updated,
            'checked_at': checked_at or now()}


# ─────────────────────────────────────────────────────────────────────────
# ЖИВОЙ ЛОГ ВОРОНКИ
#
# Статусы говорят «где проект», но не говорят «кто отреагировал и за
# сколько». Всё, что двигается, пишется сюда одной строкой — с автором
# и временем. Из этих же строк считается скорость: не «кажется быстро»,
# а фактические минуты между этапами.
# ─────────────────────────────────────────────────────────────────────────

def _log_init():
    try:
        c = db()
        try:
            with c.cursor() as cur:
                cur.execute(
                    "CREATE TABLE IF NOT EXISTS fabra_pipeline_log ("
                    "id BIGINT AUTO_INCREMENT PRIMARY KEY,"
                    "at DATETIME DEFAULT CURRENT_TIMESTAMP,"
                    "kind VARCHAR(32), actor VARCHAR(40),"
                    "project_id INT, order_number VARCHAR(64),"
                    "source VARCHAR(32), external_id VARCHAR(64),"
                    "title VARCHAR(300), from_status VARCHAR(32),"
                    "to_status VARCHAR(32), note VARCHAR(600),"
                    "ms INT, INDEX ix_at (at), INDEX ix_proj (project_id))")
            c.commit()
        finally:
            c.close()
    except Exception:
        pass


def log_event(kind, actor='system', project_id=None, order_number=None,
              source=None, external_id=None, title=None, from_status=None,
              to_status=None, note='', ms=None):
    """Записать событие. Никогда не роняет основной поток из-за лога."""
    try:
        c = db()
        try:
            with c.cursor() as cur:
                cur.execute(
                    "INSERT INTO fabra_pipeline_log "
                    "(kind,actor,project_id,order_number,source,external_id,"
                    " title,from_status,to_status,note,ms) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (str(kind)[:32], str(actor)[:40], project_id, order_number,
                     str(source or '')[:32], str(external_id or '')[:64],
                     str(title or '')[:300], from_status, to_status,
                     str(note or '')[:600], ms))
            c.commit()
        finally:
            c.close()
    except Exception:
        pass


@app.get('/api/admin/events')
async def admin_events(req: Request, limit: int = 60):
    """Лента событий воронки: кто, что и за сколько."""
    if not _admin_ok(req):
        return JSONResponse({'ok': False, 'error': 'unauthorized'}, status_code=401)
    _log_init()
    lim = max(1, min(int(limit or 60), 300))
    rows = []
    try:
        c = db()
        try:
            with c.cursor() as cur:
                cur.execute("SELECT * FROM fabra_pipeline_log "
                            "ORDER BY id DESC LIMIT %s", (lim,))
                rows = cur.fetchall()
        finally:
            c.close()
    except Exception as e:
        return JSONResponse({'ok': False, 'error': str(e)[:200]}, status_code=500)

    # скорость: сколько ждали между соседними этапами одного проекта
    speeds = {'claim_delay_min': None, 'work_min': None, 'samples': 0}
    try:
        c = db()
        try:
            with c.cursor() as cur:
                cur.execute(
                    "SELECT p.id,"
                    " TIMESTAMPDIFF(SECOND, p.dispatched_at, p.work_started_at) take,"
                    " TIMESTAMPDIFF(SECOND, p.work_started_at, p.work_finished_at) work"
                    " FROM market_projects p"
                    " WHERE p.dispatched_at IS NOT NULL AND p.work_started_at IS NOT NULL"
                    " ORDER BY p.id DESC LIMIT 30")
                rs = cur.fetchall()
            takes = [r['take'] / 60.0 for r in rs if r['take'] is not None and r['take'] >= 0]
            works = [r['work'] / 60.0 for r in rs if r['work'] is not None and r['work'] >= 0]
            if takes:
                speeds['claim_delay_min'] = round(sum(takes) / len(takes), 1)
            if works:
                speeds['work_min'] = round(sum(works) / len(works), 1)
            speeds['samples'] = len(rs)
        finally:
            c.close()
    except Exception:
        pass

    live = {}
    try:
        c = db()
        try:
            with c.cursor() as cur:
                cur.execute("SELECT status, COUNT(*) n FROM market_projects "
                            "GROUP BY status")
                for r in cur.fetchall():
                    live[str(r['status'])] = int(r['n'])
        finally:
            c.close()
    except Exception:
        pass

    return {'ok': True, 'count': len(rows), 'events': rows,
            'speeds': speeds, 'live': live,
            'generated_at': now()}


try:
    _log_init()
except Exception:
    pass


# ─────────────────────────────────────────────────────────────────────────
# ВЫДАЧА ФАЙЛА РЕЗУЛЬТАТА ИСПОЛНИТЕЛЮ
#
# Очередь доставки отдаёт пути вида /var/lib/fabra/project_results/... —
# это Linux-диск, Windows их не видит. Исполнитель падал на каждом
# файле: could not find result.png. Либо учить его ходить по SSH, либо
# отдать файл по HTTP. Второе проще и не требует ключей на Windows.
#
# Отдаём только файлы из каталога результатов и только по токену:
# путь из запроса не принимаем, чтобы через это нельзя было вытащить
# что угодно с диска.
# ─────────────────────────────────────────────────────────────────────────

import re as _re
_FILE_SAFE = _re.compile(r'[^0-9A-Za-z._-]')

@app.get('/api/win/file')
async def win_file(req: Request, order: str = '', name: str = ''):
    err = _parser_guard(req)
    if err:
        return err
    if not order or not name:
        return JSONResponse({'ok': False, 'error': 'order and name required'},
                            status_code=400)

    order = _FILE_SAFE.sub('', str(order))[:64]
    name = _FILE_SAFE.sub('', str(name))[:120]
    if not order or not name or name in ('.', '..'):
        return JSONResponse({'ok': False, 'error': 'bad name'}, status_code=400)

    # ищем файл сначала в каталоге заказа, потом в общем по номеру
    from pathlib import Path as _P
    root = _P('/var/lib/fabra/project_results')
    cands = [root / order / name]
    try:
        st = _q_read(order)
        for f in (st.get('result_files') or []):
            if not isinstance(f, dict):
                continue
            if str(f.get('name') or '') == name:
                p = str(f.get('path') or '')
                if p:
                    cands.append(_P(p))
    except Exception:
        pass

    for p in cands:
        try:
            rp = p.resolve()
            # страховка от выхода за пределы каталога результатов
            if not str(rp).startswith(str(root.resolve())):
                continue
            if rp.is_file():
                return FileResponse(str(rp), filename=name, media_type=None)
        except Exception:
            continue
    return JSONResponse({'ok': False, 'error': 'file not found'}, status_code=404)


# ─────────────────────────────────────────────────────────────────────────
# АВТОПИЛОТ И СКОРОСТЬ РЕАКЦИИ
#
# Модель отбирает: из 769 проектов проходят единицы. Но прошедшие
# висели в analyze с записанным вердиктом — никто не двигал их дальше.
# Между «модель сказала да» и «проект поехал» не было шага, поэтому
# всё упиралось в ручной клик по 60-65 проектам, где решение всё равно
# очевидное: да — едем, нет — в отсеянные.
#
# Здесь три вещи:
#   1. autopilot() — сам разводит проекты по вердиктам;
#   2. скорость реакции — сколько ждал проект решения, по этапам;
#   3. разбор — что именно автономность чинит, а что нет.
#
# Порог по баллу и по деньгам — настраиваемый, но по умолчанию
# осторожный: лучше перестраховаться и взять меньше, чем взять
# неисполнимое и получить репутационный долг на бирже.
# ─────────────────────────────────────────────────────────────────────────

import json as _json
import re as _re2

# пороги автопилота. Правятся в одном месте.
AUTO_MIN_SCORE = int(os.environ.get('FABRA_AUTO_MIN_SCORE', '30'))
AUTO_MIN_PRICE = float(os.environ.get('FABRA_AUTO_MIN_PRICE', '500'))
AUTO_MAX_PRICE = float(os.environ.get('FABRA_AUTO_MAX_PRICE', '60000'))
AUTO_OFF = os.environ.get('FABRA_AUTOPILOT', '0') == '1'


def _verdict_of(aj):
    """Достаём вердикт и балл из analysis_json.

    Раньше разбор шёл через extract_value(...,"$.score") и молча
    возвращал ноль: в JSON после двоеточия стоит пробел, и такой путь
    не срабатывал. Поэтому баллы были видны в JSON, но не в
    колонке match_score, и пороги по ним не работали.
    """
    if not aj:
        return '', None
    try:
        d = _json.loads(aj)
    except Exception:
        return '', None
    if not isinstance(d, dict):
        return '', None
    v = str(d.get('verdict') or '').strip().lower()
    try:
        sc = int(float(d.get('score')))
    except Exception:
        sc = None
    return v, sc


def autopilot(limit=200, actor='autopilot'):
    """Разводит разобранные проекты по вердиктам.

    Возвращает, что именно сделано, — не молчит. Молчащий автопилот
    невозможно проверить, а именно он тут и нужен.
    """
    out = {'ran': 0, 'advanced': 0, 'rejected': 0, 'skipped': 0,
           'deferred': 0, 'filled_scores': 0, 'details': []}
    if not AUTO_OFF:
        out['note'] = 'автопилот выключен (FABRA_AUTOPILOT=0)'
        return out

    try:
        c = db()
        with c.cursor() as cur:
            # берём всё разобранное, что ещё не уехало из начальных
            # статусов. Закрывает и застрявшие, и свежие.
            cur.execute(
                "SELECT id, price, source, external_id, title, status,"
                " analysis_json, match_score "
                " FROM market_projects "
                " WHERE status IN ('analyze','received','new') "
                "   AND analysis_json IS NOT NULL AND length(analysis_json) > 20 "
                " ORDER BY id DESC LIMIT %s", (int(limit),))
            rows = cur.fetchall()
    except Exception as e:
        out['error'] = str(e)[:200]
        return out

    for r in rows:
        v, sc = _verdict_of(r.get('analysis_json'))
        if not v:
            out['skipped'] += 1
            continue
        pid = r['id']
        price = float(r.get('price') or 0)

        # балл из JSON досыпаем в колонку — на него смотрят пороги
        if sc is not None and r.get('match_score') is None:
            try:
                c2 = db()
                with c2.cursor() as cur2:
                    cur2.execute("UPDATE market_projects SET match_score=%s "
                                 "WHERE id=%s AND match_score IS NULL", (sc, pid))
                c2.commit()
                c2.close()
                out['filled_scores'] += 1
            except Exception:
                pass

        if v == 'deferred':
            out['deferred'] += 1
            continue
        if v != 'yes':
            # модель сказала нет — уводим из видушки, чтобы не мозолил
            out['rejected'] += 1
            _auto_move(pid, 'deferred', actor, 'модель отклонила')
            continue
        if v == 'yes':
            if sc is not None and sc < AUTO_MIN_SCORE:
                out['skipped'] += 1
                _auto_move(pid, 'deferred', actor,
                           'балл %d ниже порога %d' % (sc, AUTO_MIN_SCORE))
                continue
            if price < AUTO_MIN_PRICE:
                out['skipped'] += 1
                _auto_move(pid, 'deferred', actor,
                           'цена %.0f ниже порога %.0f' % (price, AUTO_MIN_PRICE))
                continue
            if price > AUTO_MAX_PRICE:
                # слишком дорого — не наша автоматика, это риск и сроки
                out['skipped'] += 1
                _auto_move(pid, 'awaiting_customer', actor,
                           'цена %.0f выше автоматического порога %.0f — нужно решение человека'
                           % (price, AUTO_MAX_PRICE))
                continue
            out['advanced'] += 1
            _auto_move(pid, 'awaiting_customer', actor,
                       'модель: да, балл %s, цена %.0f' % (sc, price))
            out['details'].append({'id': pid, 'price': price, 'score': sc,
                                  'title': str(r.get('title') or '')[:80]})
    out['ran'] = len(rows)
    return out


def _auto_move(pid, to, actor, note):
    """Двигает статус минуя ручной путь, с записью в живой лог."""
    try:
        c = db()
        with c.cursor() as cur:
            old = None
            cur.execute('SELECT id,status,title FROM market_projects '
                        'WHERE id=%s LIMIT 1', (pid,))
            row = cur.fetchone()
            if not row:
                return False
            old = str(row.get('status') or '')
            if old == to:
                return False
            cur.execute("UPDATE market_projects SET status=%s,status_note=%s,"
                        "parser_updated_at=NOW() WHERE id=%s", (to, note, pid))
        c.commit()
        c.close()
        try:
            log_event('status', actor=actor, project_id=pid,
                      to_status=to, from_status=old, note=note,
                      title=(row.get('title') or '')[:200])
        except Exception:
            pass
        return True
    except Exception:
        return False


def reaction_stats():
    """Скорость реакции по этапам: сколько проект ждал каждого шага.

    Считается по фактическим меткам времени, а не «на глаз». Это
    ответ на вопрос, за ради которого всё затевалось: на быстрых
    биржах выигрывает скорость, и её надо видеть в цифрах.
    """
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute(
                "SELECT "
                " TIMESTAMPDIFF(MINUTE, created_at, analyzed_at) as to_analyze,"
                " TIMESTAMPDIFF(MINUTE, created_at, parser_updated_at) as to_decide,"
                " TIMESTAMPDIFF(MINUTE, dispatched_at, work_started_at) as take,"
                " TIMESTAMPDIFF(MINUTE, work_started_at, work_finished_at) as work"
                " FROM market_projects"
                " WHERE created_at IS NOT NULL")
            rows = cur.fetchall()
    finally:
        c.close()

    def avg(key, floor=0.0):
        v = [float(r[key]) / 60.0 for r in rows
             if r.get(key) is not None and float(r[key]) >= 0]
        return round(sum(v) / len(v), 1) if v else None

    return {
        'to_analyze_min': avg('to_analyze'),
        'to_decide_min': avg('to_decide'),
        'executor_take_min': avg('take'),
        'executor_work_min': avg('work'),
        'samples': len(rows),
    }


@app.post('/api/admin/autopilot')
async def admin_autopilot(req: Request):
    if not _admin_ok(req):
        return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    try:
        b = await req.json()
    except Exception:
        b = {}
    res = autopilot(limit=int(b.get('limit') or 200))
    res['speeds'] = reaction_stats()
    res['ok'] = True
    return res


@app.get('/api/admin/autonomy')
async def admin_autonomy(req: Request):
    """Разбор: что автономность уже закрыла и где она кончается."""
    if not _admin_ok(req):
        return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT status, COUNT(*) n FROM market_projects GROUP BY status")
            live = {str(r['status']): int(r['n']) for r in cur.fetchall()}
    finally:
        c.close()
    return {
        'ok': True,
        'live': live,
        'speeds': reaction_stats(),
        'thresholds': {'min_score': AUTO_MIN_SCORE, 'min_price': AUTO_MIN_PRICE,
                       'max_price': AUTO_MAX_PRICE, 'enabled': AUTO_OFF},
        'blocked_by': [
            {'what': 'отклик клиенту',
             'why': 'нет принятого задания ни на одной бирже; kwork — покупательский аккаунт,'
                    ' на WorkZilla задание не принято. Писать некому.'},
            {'what': 'полезная работа',
             'why': 'исполнитель кладёт картинку-заглушку. Автопередача без настоящей работы'
                    ' означает отправку клиенту мусора.'},
            {'what': 'имя заказчика',
             'why': 'парсер его не собирает, в 865 проектах поле пустое.'},
        ],
    }


# ─────────────────────────────────────────────────────────────────────────
# ОТКЛИКИ: первый шаг, без которого дальше идти некуда
#
# Всё, что было построено раньше — вопрос клиенту, доставка
# результата, оценка проекта — висит в воздухе без одного шага:
# сказать бирже «я берусь». Откликов не было ни одного, не из-за
# ошибок, а потому что отправлять было некому: такого исполнителя
# просто не существовало.
#
# Здесь очередь и приём отчёта. Правило жёсткое: сервер не подтверждает
# отправку сам. Он записывает то, что исполнитель реально увидел на
# странице. Иначе получится ровно то, что было с доставкой — запись
# «доставлено» при нуле отправленных файлов.
# ─────────────────────────────────────────────────────────────────────────

# Режим отклика. off — не откликаемся вовсе, test — проходим всю
# цепочку, но форму не отправляем, live — настоящие отклики.
# Отлаживать контур можно в test: видно каждый шаг, заказчики не видят
# ничего, и репутация аккаунта не тратится на эксперимент.
BID_MODE = (os.environ.get('FABRA_BID_MODE') or 'test').strip().lower()
if BID_MODE not in ('off', 'test', 'live'):
    BID_MODE = 'test'


def _bid_init():
    try:
        c = db()
        with c.cursor() as cur:
            cur.execute(
                "CREATE TABLE IF NOT EXISTS fabra_bids ("
                " id BIGINT AUTO_INCREMENT PRIMARY KEY,"
                " project_id INT, source VARCHAR(32), external_id VARCHAR(64),"
                " order_number VARCHAR(64), price DECIMAL(14,2),"
                " title VARCHAR(300), state VARCHAR(24),"
                " reply TEXT, note VARCHAR(600),"
                " created_at DATETIME DEFAULT CURRENT_TIMESTAMP,"
                " sent_at DATETIME NULL, decided_at DATETIME NULL,"
                " updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,"
                " UNIQUE KEY uq_bid (source, external_id),"
                " INDEX ix_state (state))"
                " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
                " COLLATE=utf8mb4_0900_ai_ci")
        c.commit()
        c.close()
    except Exception:
        pass


@app.get('/api/win/bids')
async def win_bids(req: Request, limit: int = 5, min_price: int = 500):
    """Очередь откликов: что откликнуться. Только то, что модель одобрила."""
    err = _parser_guard(req)
    if err:
        return err
    _bid_init()
    lim = max(1, min(int(limit or 5), 30))
    floor = float(min_price or 0)

    rows = []
    try:
        c = db()
        with c.cursor() as cur:
            # берём проекты, прошедшие отбор, и не откликавшиеся ещё
            cur.execute(
                "SELECT p.id, p.source, p.external_id, p.price, p.title,"
                "       p.analysis_json AS aj "
                "  FROM market_projects p "
                " WHERE p.status IN ('awaiting_customer','received','new') "
                "   AND p.external_id IS NOT NULL AND p.external_id<>'' "
                "   AND p.price >= %s "
                "   AND (LOCATE(%s, p.analysis_json) > 0"
                "        OR %s = 'test') "
                "   AND NOT EXISTS ("
                "     SELECT 1 FROM fabra_bids b"
                "      WHERE b.source=p.source AND b.external_id=p.external_id)"
                " ORDER BY p.price DESC LIMIT %s", (floor, '"verdict": "yes"', BID_MODE, lim))
            rows = cur.fetchall()
    except Exception as e:
        return JSONResponse({'ok': False, 'error': str(e)[:200]}, status_code=500)

    out = []
    for r in rows:
        try:
            _aj = _json.loads(r.get('aj') or '{}')
            _sum = str(_aj.get('summary') or '')[:400]
        except Exception:
            _sum = ''
        out.append({
            'project_id': r['id'], 'source': r['source'],
            'external_id': r['external_id'], 'price': float(r['price'] or 0),
            'title': str(r['title'] or '')[:300],
            'summary': _sum,
            'url': ('https://client.work-zilla.com/freelancer/%s'
                    % r['external_id']) if r['source'] == 'workzilla'
                   else ('https://kwork.ru/%s' % r['external_id']),
        })
    return {'ok': True, 'count': len(out), 'bids': out,
            'mode': BID_MODE, 'now': now()}


@app.post('/api/win/bid-sent')
async def win_bid_sent(req: Request):
    """Исполнитель доложил: отклик отправлен. Только по факту."""
    err = _parser_guard(req)
    if err:
        return err
    _bid_init()
    b = await req.json()
    src_ = str(b.get('source') or '')[:32]
    ext = str(b.get('external_id') or '')[:64]
    pid = b.get('project_id')
    reply = str(b.get('reply') or '')[:2000]
    if not src_ or not ext:
        return JSONResponse({'ok': False, 'error': 'source and external_id are required'},
                            status_code=400)
    note = str(b.get('note') or '')[:600]
    if BID_MODE == 'test':
        # проверочный режим: цепочка пройдена, наружу ничего не ушло
        note = '[test] ' + note

    try:
        c = db()
        with c.cursor() as cur:
            cur.execute(
                "INSERT INTO fabra_bids "
                "(project_id,source,external_id,price,title,state,reply,note,sent_at,updated_at) "
                "VALUES (%s,%s,%s,%s,%s,'sent',%s,%s,NOW(),NOW()) "
                "ON DUPLICATE KEY UPDATE state='sent',reply=VALUES(reply),"
                " note=VALUES(note),sent_at=NOW(),updated_at=NOW()",
                (pid, src_, ext, float(b.get('price') or 0),
                 str(b.get('title') or '')[:300], reply, note))
            cur.execute(
                "UPDATE market_projects SET status='dispatched',"
                " status_note=%s, parser_updated_at=NOW() "
                " WHERE id=%s AND status IN ('awaiting_customer','received','new')",
                ('отклик отправлен на биржу, ждём решения заказчика', pid))
        c.commit()
        c.close()
    except Exception as e:
        return JSONResponse({'ok': False, 'error': str(e)[:200]}, status_code=500)

    try:
        log_event('bid', actor='win-sender', project_id=pid, source=src_,
                  external_id=ext, from_status='approved', to_status='dispatched',
                  note='отклик отправлен: %s' % (note or 'без комментария'))
    except Exception:
        pass
    return {'ok': True, 'state': 'sent'}


@app.post('/api/win/bid-failed')
async def win_bid_failed(req: Request):
    """Отклик не отправился. Это тоже результат, и он полезен."""
    err = _parser_guard(req)
    if err:
        return err
    _bid_init()
    b = await req.json()
    src_ = str(b.get('source') or '')[:32]
    ext = str(b.get('external_id') or '')[:64]
    pid = b.get('project_id')
    why = str(b.get('reason') or b.get('error') or '')[:400]
    if not src_ or not ext:
        return JSONResponse({'ok': False, 'error': 'source and external_id are required'},
                            status_code=400)
    try:
        c = db()
        with c.cursor() as cur:
            cur.execute(
                "INSERT INTO fabra_bids "
                "(project_id,source,external_id,price,title,state,note,updated_at) "
                "VALUES (%s,%s,%s,%s,%s,'failed',%s,NOW()) "
                "ON DUPLICATE KEY UPDATE state='failed',note=VALUES(note),updated_at=NOW()",
                (pid, src_, ext, float(b.get('price') or 0),
                 str(b.get('title') or '')[:300], why))
        c.commit()
        c.close()
    except Exception as e:
        return JSONResponse({'ok': False, 'error': str(e)[:200]}, status_code=500)
    return {'ok': True, 'state': 'failed', 'reason': why}


@app.get('/api/win/bids/state')
async def win_bids_state(req: Request):
    """Сводка по откликам: сколько ждут, сколько приняли."""
    err = _parser_guard(req)
    if err:
        return err
    _bid_init()
    by = {}
    try:
        c = db()
        with c.cursor() as cur:
            cur.execute("SELECT state, COUNT(*) n FROM fabra_bids GROUP BY state")
            for r in cur.fetchall():
                by[str(r['state'])] = int(r['n'])
            cur.execute("SELECT source, external_id, state, sent_at, decided_at,"
                        " note FROM fabra_bids ORDER BY id DESC LIMIT 20")
            recent = cur.fetchall()
    except Exception:
        recent = []
    return {'ok': True, 'by_state': by, 'recent': recent, 'now': now()}


try:
    _bid_init()
except Exception:
    pass
