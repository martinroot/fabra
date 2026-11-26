"""Fabra catalogue bridge for the Dagi debug console.

Reads the Fabra agent packages (data/agents/<slug>/agent.yaml) and exposes
them to the console so an agent can be reviewed, imported into the Dagi core
and tested there before it is shipped to the site.
"""

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from dagi_debug import DAGI_BASE, DAGI_TOKEN, _require_session

router = APIRouter()

AGENTS_DIR = Path(os.getenv('FABRA_AGENTS_DIR') or '/var/www/fabra/data/agents')
EXPORT_SCRIPT = Path(os.getenv('FABRA_EXPORT_SCRIPT') or
                     '/home/main/dagi-deploy/export_fabra_agents_to_dagi.py')
DAGI_SOURCE = Path(os.getenv('DAGI_SOURCE_DIR') or '/home/main/dagi')
DAGI_HOME = Path(os.getenv('DAGI_HOME') or '/var/www/fabra/data/dagi')
PORTAL_PYTHON = Path(os.getenv('FABRA_PYTHON') or '/var/www/fabra/.venv/bin/python')

# Fabra tool name -> Dagi tool name.
TOOL_MAP = {
    'files.list': 'list_dir',
    'files.read': 'read_file',
    'files.write': 'write_file',
    'document.template': 'document_template',
    'document.read_input': 'document_read',
    'document.latest': 'document_latest',
    'document.create_docx': 'document_create',
    'document.edit': 'document_edit',
    'document.verify': 'document_verify',
    'artifact.publish': 'artifact_publish',
    'image.generate': 'image_generate',
    'image.edit': 'image_edit',
    'image.edit_batch': 'image_edit_batch',
    'music.generate': 'music_generate',
    'audio.transcribe': 'audio_transcribe',
    'audio.synthesize': 'audio_synthesize',
    'video.export': 'video_export',
    'video.generate': 'video_generate',
    'image.merge_prompt': 'image_merge_prompt',
    'ssh.inspect': 'ssh_inspect',
    'ssh.exec_write': 'ssh_exec_write',
    'shell.readonly': 'shell_readonly',
    'search_memory': 'search_memory',
}

# Fabra tools that the Dagi core does not implement yet. They are reported as
# a gap instead of being dropped silently. The gap is computed against the
# mapping, so a tool that is neither mapped nor listed here is a gap too.
UNSUPPORTED = {
    'image.merge_prompt', 'music.generate', 'video.generate', 'video.export',
    'audio.transcribe', 'audio.synthesize', 'ssh.inspect', 'ssh.exec_write',
    'ssh.install', 'shell.readonly', 'shell.exec',
}


def _yaml() -> object:
    import yaml  # noqa: PLC0415
    return yaml


def _packages() -> list[dict]:
    yaml = _yaml()
    packages = []
    if not AGENTS_DIR.is_dir():
        return packages
    for entry in sorted(AGENTS_DIR.iterdir()):
        manifest = entry / 'agent.yaml'
        if not manifest.is_file():
            continue
        try:
            data = yaml.safe_load(manifest.read_text(encoding='utf-8')) or {}
        except Exception as exc:
            packages.append({'slug': entry.name, 'error': f'unreadable package: {exc}'})
            continue
        if not isinstance(data, dict):
            continue
        data.setdefault('slug', entry.name)
        packages.append(data)
    return packages


def _dagi_templates() -> dict[str, dict]:
    """Templates that are already installed in the Dagi core."""
    request = urllib.request.Request(f'{DAGI_BASE}/api/templates',
                                     headers={'Authorization': f'Bearer {DAGI_TOKEN}'})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read().decode('utf-8', 'replace')
    except Exception:
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    return {str(item.get('name')): item for item in (data.get('templates') or [])}


def _catalogue() -> list[dict]:
    installed = _dagi_templates()
    cards = []
    for package in _packages():
        slug = str(package.get('slug') or '')
        io = package.get('io') or {}
        product = package.get('product') or {}
        allow = [str(name) for name in ((package.get('tools') or {}).get('allow') or [])]
        mapped = [TOOL_MAP[name] for name in allow if name in TOOL_MAP]
        gap = sorted(name for name in allow if name not in TOOL_MAP)
        template = installed.get(slug)
        cards.append({
            'slug': slug,
            'title': str(package.get('title') or slug),
            'category': str(package.get('category') or ''),
            'status': str(package.get('status') or ''),
            'price_rub': product.get('price_rub'),
            'unit': str(product.get('unit') or ''),
            'description': str(product.get('description') or ''),
            'brain': str(package.get('brain') or ''),
            'inputs': [str(item) for item in (io.get('inputs') or [])],
            'optional': [str(item) for item in (io.get('optional') or [])],
            'questions': [str(item) for item in (io.get('questions') or [])],
            'fabra_tools': allow,
            'dagi_tools': mapped,
            'missing_tools': gap,
            'ui_template': str((package.get('ui') or {}).get('template') or ''),
            'in_dagi': bool(template),
            'dagi_template_id': (template or {}).get('id'),
        })
    return cards


@router.get('/dagi/api/fabra/catalogue', dependencies=[Depends(_require_session)])
def catalogue():
    cards = _catalogue()
    return {
        'cards': cards,
        'totals': {
            'cards': len(cards),
            'in_dagi': sum(1 for card in cards if card['in_dagi']),
            'with_gaps': sum(1 for card in cards if card['missing_tools']),
        },
        'source': str(AGENTS_DIR),
    }


@router.post('/dagi/api/fabra/import', dependencies=[Depends(_require_session)])
async def import_agents(request: Request):
    payload = await request.json() or {}
    only = payload.get('slugs') or None
    command = [
        str(PORTAL_PYTHON), str(EXPORT_SCRIPT),
        '--agents-dir', str(AGENTS_DIR),
        '--database', str(DAGI_HOME / 'state.sqlite3'),
    ]
    if only:
        command.extend(['--only', *[str(slug) for slug in only]])
    env = dict(os.environ, PYTHONPATH=str(DAGI_SOURCE))
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                timeout=300, env=env, cwd=str(DAGI_SOURCE))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f'export failed: {exc}')
    if result.returncode != 0:
        raise HTTPException(status_code=502, detail=(result.stderr or 'export failed')[-500:])
    try:
        report = json.loads(result.stdout or '{}')
    except Exception:
        report = {'raw': result.stdout[-500:]}
    return {'ok': True, 'report': report}


@router.get('/dagi/api/fabra/status', dependencies=[Depends(_require_session)])
def status():
    request = urllib.request.Request(f'{DAGI_BASE}/api/health',
                                     headers={'Authorization': f'Bearer {DAGI_TOKEN}'})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            health = json.loads(response.read().decode('utf-8', 'replace'))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f'dagi service unreachable: {exc}')
    return {'dagi': health, 'agents_dir': str(AGENTS_DIR)}


def install(app, db=None, guard=None):
    """Register the Fabra catalogue routes on the portal app."""
    app.include_router(router)
