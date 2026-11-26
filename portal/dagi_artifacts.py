"""Register the files the Dagi run produced as Fabra artifacts.

The Fabra chat shows the files of a chat through the artifacts table: the
front end renders them from the ``artifact.created`` event. The Dagi run
writes its files into the session workspace, so the bridge copies them into
the order workspace and registers each one, so the user sees the result in
the chat exactly like with the old runtime.

The answer of the Dagi agent links the file with the ``sandbox:`` scheme,
which only means something inside the Dagi sandbox. The bridge rewrites those
links to the Fabra artifact link.
"""

from __future__ import annotations

import mimetypes
import re
from pathlib import Path
from typing import Any

import workspace_core as W

SANDBOX_LINK = re.compile(r'\[([^\]]*)\]\(sandbox:([^)]+)\)')


def guess_mime(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or 'application/octet-stream'


def register(order_number: str, files: list[Path]) -> list[dict[str, Any]]:
    """Copy every file into the Fabra workspace and register it."""
    registered: list[dict[str, Any]] = []
    for path in files:
        try:
            artifact = W.create_artifact(
                order_number,
                path,
                artifact_type=path.suffix.lstrip('.').lower() or 'file',
                filename=path.name,
                mime=guess_mime(path),
            )
        except Exception:
            continue
        registered.append(artifact)
    return registered


def artifact_link(order_number: str, artifact: dict[str, Any]) -> str:
    return (f'/portal/api/jobs/{order_number}/artifacts/'
            f'{artifact.get("artifact_id")}')


def rewrite_links(text: str, order_number: str, artifacts: list[dict[str, Any]]) -> str:
    """Replace the sandbox links of the answer with the Fabra artifact links."""
    if not text or not artifacts:
        return text
    by_name = {str(item.get('filename') or ''): item for item in artifacts}

    def replace(match: re.Match[str]) -> str:
        label = match.group(1)
        target = match.group(2)
        name = Path(target).name
        artifact = by_name.get(name)
        if artifact is None:
            for item in artifacts:
                if name and name in str(item.get('filename') or ''):
                    artifact = item
                    break
        if artifact is None:
            return label
        return f'[{label}]({artifact_link(order_number, artifact)})'

    return SANDBOX_LINK.sub(replace, text)
