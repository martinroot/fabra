from __future__ import annotations
import uuid
from decimal import Decimal
import pymysql
import config as C
DB=dict(C.DB,cursorclass=pymysql.cursors.DictCursor)
def db():
    c=pymysql.connect(**DB); c.autocommit(False); return c
def balance(user_id:str)->float:
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("INSERT IGNORE INTO user_wallets(user_id,balance_rub) VALUES(%s,0)",(user_id,))
            cur.execute("SELECT balance_rub FROM user_wallets WHERE user_id=%s",(user_id,)); r=cur.fetchone() or {}
        c.commit(); return float(r.get('balance_rub') or 0)
    finally:c.close()
def entries(user_id:str,limit=100):
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT kind,amount_rub,balance_after_rub,order_number,payment_id,note,created FROM wallet_entries WHERE user_id=%s ORDER BY id DESC LIMIT %s",(user_id,int(limit))); rows=cur.fetchall()
        c.commit()
    finally:c.close()
    for r in rows:
        for k in ('amount_rub','balance_after_rub'):
            if isinstance(r.get(k),Decimal): r[k]=float(r[k])
        if hasattr(r.get('created'),'isoformat'): r['created']=r['created'].isoformat(timespec='seconds')
    return rows
def adjust(user_id:str,amount:float,kind='adjustment',entry_key='',order_number='',payment_id='',note=''):
    amount=round(float(amount),2); entry_key=entry_key or ('WAL-'+uuid.uuid4().hex)
    c=db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT id FROM wallet_entries WHERE entry_key=%s",(entry_key,))
            if cur.fetchone():
                c.rollback(); return {'ok':True,'duplicate':True,'balance_rub':balance(user_id)}
            cur.execute("INSERT IGNORE INTO user_wallets(user_id,balance_rub) VALUES(%s,0)",(user_id,))
            cur.execute("SELECT balance_rub FROM user_wallets WHERE user_id=%s FOR UPDATE",(user_id,)); old=float((cur.fetchone() or {}).get('balance_rub') or 0)
            new=round(old+amount,2)
            if new < -0.001: raise ValueError('Недостаточно средств')
            cur.execute("UPDATE user_wallets SET balance_rub=%s WHERE user_id=%s",(new,user_id))
            cur.execute("INSERT INTO wallet_entries(entry_key,user_id,kind,amount_rub,balance_after_rub,order_number,payment_id,note) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",(entry_key,user_id,kind,amount,new,order_number,payment_id,note[:500]))
        c.commit(); return {'ok':True,'balance_rub':new}
    except Exception:
        c.rollback(); raise
    finally:c.close()
def spend(user_id:str,amount:float,order_number:str):
    return adjust(user_id,-abs(float(amount)),'order_charge',f'{order_number}:wallet_charge',order_number=order_number,note='Оплата заказа с баланса Fabra')
