from __future__ import annotations
import re, hmac, hashlib, secrets, datetime
import pymysql
import config as C

DB=dict(C.DB,cursorclass=pymysql.cursors.DictCursor)
SESSION_COOKIE='joblock_session'
SESSION_DAYS=30
PBKDF2_ITERS=240_000

def db():
    c=pymysql.connect(**DB); c.autocommit(True); return c

def _norm_email(v:str)->str:return (v or '').strip().lower()[:191]
def _valid_email(v:str)->bool:return bool(re.match(r'^[^\s@]+@[^\s@]+\.[^\s@]+$',v or ''))

def hash_password(password:str)->str:
    salt=secrets.token_bytes(16)
    dk=hashlib.pbkdf2_hmac('sha256',password.encode('utf-8'),salt,PBKDF2_ITERS)
    return f'pbkdf2_sha256${PBKDF2_ITERS}${salt.hex()}${dk.hex()}'

def verify_password(password:str, encoded:str)->bool:
    try:
        algo,iters,salt_hex,digest_hex=(encoded or '').split('$',3)
        if algo!='pbkdf2_sha256': return False
        dk=hashlib.pbkdf2_hmac('sha256',password.encode('utf-8'),bytes.fromhex(salt_hex),int(iters))
        return hmac.compare_digest(dk.hex(),digest_hex)
    except Exception:return False

def register(email:str,password:str,display_name:str='',accept_offer=False,accept_privacy=False)->dict:
    email=_norm_email(email); display_name=(display_name or '').strip()[:120]
    if not _valid_email(email): raise ValueError('Укажите корректный email')
    if len(password or '')<8: raise ValueError('Пароль должен быть не короче 8 символов')
    if not accept_offer or not accept_privacy: raise ValueError('Нужно принять оферту и политику конфиденциальности')
    uid='USR-'+secrets.token_hex(8); c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT user_id FROM users WHERE email=%s',(email,))
            if cur.fetchone(): raise ValueError('Пользователь с таким email уже существует')
            cur.execute('INSERT INTO users(user_id,email,password_hash,display_name,accepted_offer_at,accepted_privacy_at) VALUES(%s,%s,%s,%s,NOW(),NOW())',(uid,email,hash_password(password),display_name))
    finally:c.close()
    return {'user_id':uid,'email':email,'display_name':display_name}

def authenticate(email:str,password:str)->dict|None:
    email=_norm_email(email); c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT user_id,email,password_hash,display_name,status FROM users WHERE email=%s LIMIT 1',(email,)); u=cur.fetchone()
            if not u or u.get('status')!='active' or not verify_password(password,u.get('password_hash') or ''): return None
            cur.execute('UPDATE users SET last_login_at=NOW() WHERE user_id=%s',(u['user_id'],))
    finally:c.close()
    return {k:u[k] for k in ('user_id','email','display_name')}

def create_session(user_id:str)->str:
    sid=secrets.token_urlsafe(32); exp=datetime.datetime.now()+datetime.timedelta(days=SESSION_DAYS); c=db()
    try:
        with c.cursor() as cur:
            cur.execute('DELETE FROM user_sessions WHERE expires_at<NOW()')
            cur.execute('INSERT INTO user_sessions(session_id,user_id,expires_at) VALUES(%s,%s,%s)',(sid,user_id,exp))
    finally:c.close()
    return sid

def logout(sid:str):
    if not sid:return
    c=db()
    try:
        with c.cursor() as cur:cur.execute('DELETE FROM user_sessions WHERE session_id=%s',(sid,))
    finally:c.close()

def current_user_from_sid(sid:str)->dict|None:
    if not sid:return None
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT u.user_id,u.email,u.display_name,u.status FROM user_sessions s JOIN users u ON u.user_id=s.user_id WHERE s.session_id=%s AND s.expires_at>NOW() LIMIT 1',(sid,)); u=cur.fetchone()
    finally:c.close()
    if not u or u.get('status')!='active':return None
    return u

def orders_for(user_id:str)->list[dict]:
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT o.number,o.job,o.amount,o.status,o.result,o.payload,o.created,o.paid_at,a.title,(SELECT p.status FROM payments p WHERE p.order_number=o.number ORDER BY p.id DESC LIMIT 1) payment_status FROM orders o LEFT JOIN agents a ON a.slug=o.job WHERE o.user_id=%s ORDER BY o.id DESC LIMIT 100',(user_id,)); rows=cur.fetchall()
    finally:c.close()
    for r in rows:
        r['amount']=float(r.get('amount') or 0)
        try:
            payload=json.loads(r.pop('payload') or '{}')
            r['task']=str(payload.get('text') or '')
        except Exception:
            r['task']=''
        if r.get('created'):r['created']=r['created'].isoformat()
        if r.get('paid_at'):r['paid_at']=r['paid_at'].isoformat()
    return rows
