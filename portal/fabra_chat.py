"""Fabra agent chat over the Dagi core.

The Fabra agent page is a card with a master form, a chat and a live panel.
This module is the clone of that page: the same three parts, but the model,
the tools and the transcript come from the Dagi core instead of the Fabra
portal. It is the place where one agent is tested at a time before it is
shipped to the site.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from dagi_debug import DAGI_BASE, DAGI_TOKEN, _require_session

router = APIRouter()

STATIC_DIR = Path(__file__).resolve().parent / 'dagi_fabra_static'
AGENTS_DIR = Path(os.getenv('FABRA_AGENTS_DIR') or '/var/www/fabra/data/agents')


def _dagi(method: str, path: str, payload=None, timeout: int = 120):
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
    except Exception as exc:
        return 502, {'error': str(exc)}


@router.get('/dagi/fabra/')
def fabra_index():
    return FileResponse(STATIC_DIR / 'index.html', media_type='text/html')


@router.get('/dagi/fabra/app.js')
def fabra_app():
    return FileResponse(STATIC_DIR / 'app.js', media_type='application/javascript')


@router.get('/dagi/fabra/style.css')
def fabra_css():
    return FileResponse(STATIC_DIR / 'style.css', media_type='text/css')


@router.get('/dagi/api/fabra/session', dependencies=[Depends(_require_session)])
def fabra_session(slug: str):
    """Create a Dagi session that runs the Fabra agent of the given slug.

    The agent must be installed in the Dagi core first: the Fabra package is
    exported as a Dagi template, and the template is what carries the brain
    and the tool allow list.
    """
    status, templates = _dagi('GET', '/api/templates')
    if status >= 400:
        raise HTTPException(status_code=status, detail=templates.get('error', 'dagi unreachable'))
    template = next(
        (item for item in (templates.get('templates') or []) if item.get('name') == slug), None)
    if template is None:
        raise HTTPException(status_code=404, detail=f'агент {slug} не импортирован в Dagi')
    status, clone = _dagi('POST', f'/api/templates/{template["id"]}/clone', {})
    if status >= 400:
        raise HTTPException(status_code=status, detail=clone.get('error', 'clone failed'))
    clone = clone.get('clone') or clone
    return {
        'ok': True,
        'slug': slug,
        'session_id': clone.get('session_id'),
        'task': clone.get('task') or '',
        'brief': clone.get('brief') or '',
        'tools': clone.get('tools') or [],
    }


@router.post('/dagi/api/fabra/message', dependencies=[Depends(_require_session)])
async def fabra_message(request: Request):
    payload = await request.json() or {}
    session_id = payload.get('session_id')
    message = (payload.get('message') or '').strip()
    if not session_id or not message:
        raise HTTPException(status_code=400, detail='session_id and message are required')
    status, body = _dagi('POST', f'/api/sessions/{int(session_id)}/runs', {'message': message})
    if status >= 400:
        raise HTTPException(status_code=status, detail=body.get('error', 'run failed'))
    return {'ok': True, 'run': body}


@router.get('/dagi/api/fabra/transcript', dependencies=[Depends(_require_session)])
def fabra_transcript(session_id: int):
    status, body = _dagi('GET', f'/api/sessions/{int(session_id)}')
    if status >= 400:
        raise HTTPException(status_code=status, detail=body.get('error', 'session not found'))
    return body


def install(app, db=None, guard=None):
    """Register the Fabra agent chat routes on the portal app."""
    app.include_router(router)
