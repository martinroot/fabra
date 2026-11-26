"""Dagi debug console for Fabra (mounted at /dagi/, outside the admin UI).

Read-only inspection of the Dagi SQLite state (sessions, transcripts, runs,
templates, tokens, money) plus a thin write path that forwards test actions to
the Dagi web service over loopback using the server-side bearer token.

Access control is application level, not nginx: the console has its own login
form and a signed session cookie. The Dagi sandbox keeps the login screen of
the upstream application.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

DEBUG_KEY = (os.getenv('DAGI_DEBUG_KEY') or '').strip()
DEBUG_USER = (os.getenv('DAGI_DEBUG_USERNAME') or 'admin').strip()
DEBUG_PASSWORD_HASH = (os.getenv('DAGI_DEBUG_PASSWORD_HASH') or '').strip()
SESSION_SECRET = (os.getenv('JOBLOCK_ADMIN_TOKEN') or '').strip()
SESSION_COOKIE = 'dagi_debug'
SESSION_TTL = 12 * 3600
DB_PATH = Path(os.getenv('DAGI_DB_PATH') or '/var/www/fabra/data/dagi/state.sqlite3')
DAGI_BASE = (os.getenv('DAGI_ADMIN_BASE_URL') or 'http://127.0.0.1:8791').rstrip('/')
DAGI_TOKEN = (os.getenv('DAGI_WEB_TOKEN') or '').strip()
RUB_PER_USD = float(os.getenv('JOBLOCK_RUB_PER_USD') or 100)
_LOGIN_ATTEMPTS: dict[str, list[float]] = {}


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))


def _sign_session(username: str, expires: int) -> str:
    payload = f'{username}|{expires}'
    signature = hmac.new(
        SESSION_SECRET.encode('utf-8'), payload.encode('utf-8'), hashlib.sha256).hexdigest()
    return _b64(f'{payload}|{signature}'.encode('utf-8'))


def _session_valid(value: str) -> bool:
    if not value or not SESSION_SECRET:
        return False
    try:
        decoded = _unb64(value).decode('utf-8')
        username, expires, signature = decoded.split('|', 2)
        expected = hmac.new(
            SESSION_SECRET.encode('utf-8'),
            f'{username}|{expires}'.encode('utf-8'), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return False
        return int(expires) > int(time.time())
    except Exception:
        return False


def _verify_password(password: str) -> bool:
    if not password or not DEBUG_PASSWORD_HASH:
        return False
    try:
        name, raw_iterations, raw_salt, raw_digest = DEBUG_PASSWORD_HASH.split('$', 3)
        iterations = int(raw_iterations)
        salt = bytes.fromhex(raw_salt)
        expected = bytes.fromhex(raw_digest)
        if name != 'pbkdf2_sha256' or not 1000 <= iterations <= 2_000_000 or len(salt) < 16:
            return False
        actual = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, iterations)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def _require_session(request: Request) -> None:
    provided_key = request.headers.get('x-dagi-debug-key', '').strip()
    if DEBUG_KEY and provided_key and hmac.compare_digest(provided_key, DEBUG_KEY):
        return
    if _session_valid(request.cookies.get(SESSION_COOKIE, '')):
        return
    raise HTTPException(status_code=401, detail='требуется вход')


router = APIRouter()


def _db():
    conn = sqlite3.connect(f'file:{DB_PATH}?mode=ro', uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _rows(sql, params=()):
    with _db() as conn:
        return [dict(row) for row in conn.execute(sql, params)]


def _scalar(sql, params=()):
    with _db() as conn:
        row = conn.execute(sql, params).fetchone()
        return row[0] if row else None


def _money(usd):
    return round(float(usd or 0) * RUB_PER_USD, 4)


def _dagi_request(method, path, payload=None, timeout=180):
    url = f'{DAGI_BASE}{path}'
    data = None if payload is None else json.dumps(payload).encode('utf-8')
    headers = {'Authorization': f'Bearer {DAGI_TOKEN}'}
    if data is not None:
        headers['Content-Type'] = 'application/json'
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode('utf-8', 'replace')
            return response.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode('utf-8', 'replace')
        try:
            body = json.loads(raw)
        except Exception:
            body = {'error': raw[:400]}
        return exc.code, body
    except Exception as exc:  # pragma: no cover - network failure path
        return 502, {'error': str(exc)}


@router.post('/dagi/api/login')
async def login(request: Request):
    payload = await request.json() or {}
    username = (payload.get('username') or '').strip()
    password = payload.get('password') or ''
    client = request.client.host if request.client else 'unknown'
    now = time.time()
    attempts = [stamp for stamp in _LOGIN_ATTEMPTS.get(client, []) if now - stamp < 300]
    if len(attempts) >= 10:
        raise HTTPException(status_code=429, detail='слишком много попыток, подождите 5 минут')
    if username != DEBUG_USER or not _verify_password(password):
        attempts.append(now)
        _LOGIN_ATTEMPTS[client] = attempts
        raise HTTPException(status_code=401, detail='неверный логин или пароль')
    _LOGIN_ATTEMPTS.pop(client, None)
    expires = int(now) + SESSION_TTL
    response = JSONResponse({'ok': True, 'username': username})
    response.set_cookie(
        SESSION_COOKIE, _sign_session(username, expires), max_age=SESSION_TTL,
        httponly=True, secure=True, samesite='lax', path='/')
    return response


@router.post('/dagi/api/logout')
def logout():
    response = JSONResponse({'ok': True})
    response.delete_cookie(SESSION_COOKIE, path='/')
    return response


@router.get('/dagi/api/session')
def session_state(request: Request):
    authenticated = _session_valid(request.cookies.get(SESSION_COOKIE, ''))
    return {'authenticated': authenticated, 'username': DEBUG_USER if authenticated else None}


@router.get('/dagi/api/overview', dependencies=[Depends(_require_session)])
def overview():
    sessions = _scalar('SELECT COUNT(*) FROM sessions') or 0
    messages = _scalar('SELECT COUNT(*) FROM messages') or 0
    templates = _scalar('SELECT COUNT(*) FROM session_templates') or 0
    runs = _scalar('SELECT COUNT(*) FROM runs') or 0
    calls = _scalar('SELECT COUNT(*) FROM provider_calls') or 0
    tool_calls = _scalar('SELECT COUNT(*) FROM tool_executions') or 0
    goals = _scalar('SELECT COUNT(*) FROM goals') or 0
    tokens_in = _scalar('SELECT COALESCE(SUM(input_tokens), 0) FROM provider_calls') or 0
    tokens_out = _scalar('SELECT COALESCE(SUM(output_tokens), 0) FROM provider_calls') or 0
    usd = float(_scalar('SELECT COALESCE(SUM(cost_usd), 0) FROM provider_calls') or 0)

    by_model = []
    for row in _rows(
        'SELECT model, COUNT(*) AS calls, COALESCE(SUM(input_tokens), 0) AS tokens_in,'
        ' COALESCE(SUM(output_tokens), 0) AS tokens_out, COALESCE(SUM(cost_usd), 0) AS cost_usd'
        ' FROM provider_calls GROUP BY model ORDER BY cost_usd DESC'):
        row['cost_rub'] = _money(row.get('cost_usd'))
        row['input_tokens'] = row.get('tokens_in')
        row['output_tokens'] = row.get('tokens_out')
        by_model.append(row)

    by_day = []
    for row in _rows(
        "SELECT substr(COALESCE(r.started_at, ''), 1, 10) AS day, COUNT(*) AS runs,"
        ' COALESCE(SUM(pc.cost_usd), 0) AS cost_usd'
        ' FROM runs r LEFT JOIN provider_calls pc ON pc.run_id = r.run_id'
        " WHERE COALESCE(r.started_at, '') != '' GROUP BY day ORDER BY day DESC LIMIT 30"):
        row['cost_rub'] = _money(row.get('cost_usd'))
        by_day.append(row)

    by_status = _rows('SELECT status, COUNT(*) AS count FROM runs GROUP BY status')
    latest = _rows(
        'SELECT run_id, session_id, agent_name, status, started_at, finished_at FROM runs'
        ' ORDER BY COALESCE(started_at, 0) DESC LIMIT 10')

    return {
        'service': {'base': DAGI_BASE, 'db': str(DB_PATH)},
        'totals': {
            'sessions': sessions, 'messages': messages, 'templates': templates,
            'runs': runs, 'provider_calls': calls,
            'tool_calls': tool_calls, 'goals': goals,
        },
        'usage': {
            'input_tokens': tokens_in, 'output_tokens': tokens_out,
            'cost_usd': round(usd, 6), 'cost_rub': _money(usd),
            'calls': calls, 'rub_per_usd': RUB_PER_USD,
        },
        'by_model': by_model,
        'by_day': by_day,
        'by_status': by_status,
        'latest_runs': latest,
    }


@router.get('/dagi/api/sessions', dependencies=[Depends(_require_session)])
def sessions():
    rows = _rows(
        'SELECT s.id, s.title, s.created_at, s.workspace, s.brief,'
        ' (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS messages,'
        ' (SELECT COUNT(*) FROM runs r WHERE r.session_id = s.id) AS runs,'
        ' (SELECT COALESCE(SUM(pc.cost_usd), 0) FROM provider_calls pc'
        '   JOIN runs r2 ON r2.run_id = pc.run_id WHERE r2.session_id = s.id) AS cost_usd'
        ' FROM sessions s ORDER BY s.id DESC')
    for row in rows:
        row['cost_rub'] = _money(row.get('cost_usd'))
    return {'sessions': rows}


@router.get('/dagi/api/sessions/{session_id}', dependencies=[Depends(_require_session)])
def session_detail(session_id: int):
    with _db() as conn:
        row = conn.execute('SELECT * FROM sessions WHERE id = ?', (session_id,)).fetchone()
        session = dict(row) if row else None
    if session is None:
        raise HTTPException(status_code=404, detail='session not found')
    messages = _rows(
        'SELECT id, role, content, name, tool_call_id, created_at FROM messages'
        ' WHERE session_id = ? ORDER BY id', (session_id,))
    runs = _rows(
        'SELECT run_id, agent_name, status, started_at, finished_at, error FROM runs'
        ' WHERE session_id = ? ORDER BY COALESCE(started_at, 0)', (session_id,))
    calls = _rows(
        'SELECT pc.id, pc.run_id, pc.model, pc.purpose, pc.usage_source, pc.input_tokens,'
        ' pc.output_tokens, pc.cost_usd, pc.started_at FROM provider_calls pc'
        ' JOIN runs r ON r.run_id = pc.run_id WHERE r.session_id = ?'
        ' ORDER BY pc.id', (session_id,))
    tools = _rows(
        'SELECT tool_call_id, run_id, name, status, error, created_at FROM tool_executions'
        ' WHERE session_id = ? ORDER BY created_at', (session_id,))
    total = sum(float(row.get('cost_usd') or 0) for row in calls)
    return {
        'session': session,
        'messages': messages,
        'runs': runs,
        'provider_calls': calls,
        'tool_calls': tools,
        'cost_usd': round(total, 6),
        'cost_rub': _money(total),
    }


@router.get('/dagi/api/templates', dependencies=[Depends(_require_session)])
def templates():
    rows = _rows(
        'SELECT id, name, task, brief, tools_json, skills_json, source_session_id, created_at'
        ' FROM session_templates ORDER BY created_at DESC, id DESC')
    for row in rows:
        for source, target in (('tools_json', 'tools'), ('skills_json', 'skills')):
            try:
                row[target] = json.loads(row.get(source) or '[]')
            except Exception:
                row[target] = []
            row.pop(source, None)
    return {'templates': rows}


@router.get('/dagi/api/runs', dependencies=[Depends(_require_session)])
def runs(limit: int = 50):
    rows = _rows(
        'SELECT r.run_id, r.session_id, r.agent_name, r.status, r.started_at, r.finished_at, r.error,'
        ' (SELECT COUNT(*) FROM provider_calls pc WHERE pc.run_id = r.run_id) AS calls,'
        ' (SELECT COALESCE(SUM(pc.cost_usd), 0) FROM provider_calls pc WHERE pc.run_id = r.run_id) AS cost_usd'
        ' FROM runs r ORDER BY COALESCE(r.started_at, 0) DESC LIMIT ?',
        (max(1, min(limit, 200)),))
    for row in rows:
        row['cost_rub'] = _money(row.get('cost_usd'))
    return {'runs': rows}


@router.post('/dagi/api/test/session', dependencies=[Depends(_require_session)])
async def create_test_session(request: Request):
    payload = await request.json()
    title = (payload or {}).get('title') or 'Отладочная сессия'
    status, body = _dagi_request('POST', '/api/sessions', {'title': title})
    if status >= 400:
        raise HTTPException(status_code=status, detail=body.get('error', 'request failed'))
    return {'ok': True, 'session': body}


@router.post('/dagi/api/test/message', dependencies=[Depends(_require_session)])
async def send_test_message(request: Request):
    payload = await request.json() or {}
    session_id = payload.get('session_id')
    message = (payload.get('message') or '').strip()
    if not session_id or not message:
        raise HTTPException(status_code=400, detail='session_id and message are required')
    status, body = _dagi_request(
        'POST', f'/api/sessions/{int(session_id)}/runs', {'message': message})
    if status >= 400:
        raise HTTPException(status_code=status, detail=body.get('error', 'request failed'))
    return {'ok': True, 'run': body}


@router.delete('/dagi/api/sessions/{session_id}', dependencies=[Depends(_require_session)])
def delete_session(session_id: int):
    status, body = _dagi_request('DELETE', f'/api/sessions/{session_id}')
    if status >= 400:
        raise HTTPException(status_code=status, detail=body.get('error', 'delete failed'))
    return {'ok': True, 'deleted': body}


def install(app, db=None, guard=None):
    """Register the console routes on the portal app."""
    app.include_router(router)
