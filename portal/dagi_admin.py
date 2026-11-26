"""Admin API for the Dagi agent service (chat templates and sessions).

Fabra admin talks to the Dagi web service over loopback. The Dagi bearer token
lives only on the server: the browser never receives it, and every route here
is guarded by the regular Fabra admin check.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(prefix='/api/admin/dagi')
_guard = None

DEFAULT_BASE_URL = 'http://127.0.0.1:8791'
UPSTREAM_TIMEOUT = 30
MESSAGE_TIMEOUT = 120


def install(app, guard):
    global _guard
    _guard = guard
    app.include_router(router)


def base_url() -> str:
    return (os.getenv('DAGI_ADMIN_BASE_URL') or DEFAULT_BASE_URL).rstrip('/')


def service_token() -> str:
    return (os.getenv('DAGI_WEB_TOKEN') or '').strip()


def _request(method: str, path: str, payload: Optional[dict[str, Any]] = None,
             timeout: int = UPSTREAM_TIMEOUT) -> tuple[int, dict[str, Any]]:
    """Call the Dagi web API. Returns (status, decoded body)."""
    url = base_url() + path
    data = None
    headers: dict[str, str] = {'Accept': 'application/json'}
    token = service_token()
    if token:
        headers['Authorization'] = 'Bearer ' + token
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode('utf-8', 'replace')
            return response.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as error:
        raw = error.read().decode('utf-8', 'replace')
        try:
            body = json.loads(raw)
        except Exception:
            body = {'error': raw[:300]}
        return error.code, body if isinstance(body, dict) else {'error': str(body)[:300]}
    except Exception as error:
        return 502, {'error': 'dagi service unavailable: ' + str(error)[:200]}


def _authorized(req: Request) -> bool:
    return bool(_guard and _guard(req))


def _proxy(req: Request, method: str, path: str,
           payload: Optional[dict[str, Any]] = None,
           timeout: int = UPSTREAM_TIMEOUT) -> JSONResponse:
    if not _authorized(req):
        return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    status, body = _request(method, path, payload, timeout=timeout)
    if status >= 400:
        error = body.get('error') if isinstance(body, dict) else None
        return JSONResponse({'ok': False, 'error': str(error or 'dagi request failed')[:300]}, status)
    if not isinstance(body, dict):
        body = {'result': body}
    body.setdefault('ok', True)
    return JSONResponse(body)


async def _body(req: Request) -> dict[str, Any]:
    try:
        raw = await req.body()
    except Exception:
        return {}
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _session_id(value: Any) -> Optional[int]:
    try:
        session_id = int(str(value))
    except (TypeError, ValueError):
        return None
    return session_id if session_id > 0 else None


@router.get('/overview')
def overview(req: Request):
    if not _authorized(req):
        return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    health_status, health = _request('GET', '/api/health')
    template_status, templates = _request('GET', '/api/templates')
    session_status, sessions = _request('GET', '/api/sessions')
    return JSONResponse({
        'ok': health_status == 200,
        'service': {
            'reachable': health_status == 200,
            'healthy': bool(health.get('healthy')),
            'active_runs': int(health.get('active_runs') or 0),
            'active_goals': int(health.get('active_goals') or 0),
            'error': health.get('error') if health_status != 200 else None,
        },
        'templates': (templates.get('templates') or []) if template_status == 200 else [],
        'sessions': (sessions.get('sessions') or []) if session_status == 200 else [],
        'base_url': base_url(),
    })


@router.get('/templates')
def list_templates(req: Request):
    return _proxy(req, 'GET', '/api/templates')


@router.post('/templates')
async def create_template(req: Request):
    if not _authorized(req):
        return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    body = await _body(req)
    payload = {
        'name': str(body.get('name') or '').strip(),
        'brief': str(body.get('brief') or ''),
    }
    task = body.get('task')
    if isinstance(task, str) and task.strip():
        payload['task'] = task.strip()
    source_session_id = body.get('source_session_id')
    if source_session_id is not None:
        resolved = _session_id(source_session_id)
        if resolved is None:
            return JSONResponse({'ok': False, 'error': 'source_session_id must be a positive integer'}, 400)
        payload['source_session_id'] = resolved
    if not payload['name']:
        return JSONResponse({'ok': False, 'error': 'name is required'}, 422)
    return _proxy(req, 'POST', '/api/templates', payload)


@router.post('/templates/{template_id}/clone')
def clone_template(template_id: str, req: Request):
    quoted = urllib.parse.quote(str(template_id), safe='')
    return _proxy(req, 'POST', f'/api/templates/{quoted}/clone')


@router.delete('/templates/{template_id}')
def delete_template(template_id: str, req: Request):
    quoted = urllib.parse.quote(str(template_id), safe='')
    return _proxy(req, 'DELETE', f'/api/templates/{quoted}')


@router.get('/sessions')
def list_sessions(req: Request):
    return _proxy(req, 'GET', '/api/sessions')


@router.get('/sessions/{session_id}')
def session_detail(session_id: str, req: Request):
    resolved = _session_id(session_id)
    if resolved is None:
        return JSONResponse({'ok': False, 'error': 'session id must be a positive integer'}, 400)
    return _proxy(req, 'GET', f'/api/sessions/{resolved}')


@router.post('/sessions')
async def create_session(req: Request):
    if not _authorized(req):
        return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    body = await _body(req)
    title = body.get('title')
    payload = {'title': str(title).strip()} if isinstance(title, str) and title.strip() else {}
    return _proxy(req, 'POST', '/api/sessions', payload)


@router.post('/sessions/{session_id}/message')
async def send_message(session_id: str, req: Request):
    if not _authorized(req):
        return JSONResponse({'ok': False, 'error': 'admin auth required'}, 401)
    resolved = _session_id(session_id)
    if resolved is None:
        return JSONResponse({'ok': False, 'error': 'session id must be a positive integer'}, 400)
    body = await _body(req)
    message = str(body.get('message') or '').strip()
    if not message:
        return JSONResponse({'ok': False, 'error': 'message is required'}, 422)
    return _proxy(req, 'POST', f'/api/sessions/{resolved}/runs', {'message': message}, timeout=MESSAGE_TIMEOUT)


@router.delete('/sessions/{session_id}')
def delete_session(session_id: str, req: Request):
    resolved = _session_id(session_id)
    if resolved is None:
        return JSONResponse({'ok': False, 'error': 'session id must be a positive integer'}, 400)
    return _proxy(req, 'DELETE', f'/api/sessions/{resolved}')


@router.get('/runs/{run_id}')
def run_detail(run_id: str, req: Request):
    quoted = urllib.parse.quote(str(run_id), safe='')
    return _proxy(req, 'GET', f'/api/runs/{quoted}')
