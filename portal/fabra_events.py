"""Stream the Dagi run events to the Fabra sandbox clone.

The clone polls the transcript today. The Dagi core already streams the run
events as server sent events, so the clone subscribes to that stream through
the portal and renders the events as they arrive: text deltas, tool calls and
the terminal status.
"""

from __future__ import annotations

import json
import urllib.request
from typing import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from dagi_debug import DAGI_BASE, DAGI_TOKEN, _require_session

router = APIRouter()


@router.get('/dagi/api/fabra/events', dependencies=[Depends(_require_session)])
async def fabra_events(run_id: str, after: int = 0):
    """Proxy the server sent event stream of one run."""
    if not run_id:
        raise HTTPException(status_code=400, detail='run_id is required')

    url = f'{DAGI_BASE}/api/runs/{run_id}/events?after={int(after)}'
    request = urllib.request.Request(url, headers={'Authorization': f'Bearer {DAGI_TOKEN}'})

    def _headers() -> dict:
        return {'Authorization': f'Bearer {DAGI_TOKEN}'}

    async def stream() -> AsyncIterator[bytes]:
        try:
            with urllib.request.urlopen(
                urllib.request.Request(url, headers=_headers()), timeout=3600
            ) as response:
                while True:
                    chunk = response.read(4096)
                    if not chunk:
                        break
                    yield chunk
        except Exception as exc:  # pragma: no cover - network failure path
            payload = json.dumps({'kind': 'error', 'error': str(exc)}, ensure_ascii=False)
            yield f'data: {payload}\n\n'.encode('utf-8')

    return StreamingResponse(
        stream(),
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-cache, no-transform', 'X-Accel-Buffering': 'no'},
    )


def install(app, db=None, guard=None):
    """Register the Fabra event stream route on the portal app."""
    app.include_router(router)
