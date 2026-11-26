"""Fabra-side clients for three isolated, role-scoped Hermes V4 runners."""
from __future__ import annotations

import json
import os

import httpx

ROLES = ("customer", "executor", "orchestrator")
SOCKETS = {
    role: os.getenv(f"FABRA_HERMES_SOCKET_{role.upper()}", f"/run/fabra-hermes-{role}/worker.sock")
    for role in ROLES
}


def health() -> dict:
    profiles, errors = {}, {}
    for role, socket_path in SOCKETS.items():
        try:
            transport = httpx.HTTPTransport(uds=socket_path)
            with httpx.Client(transport=transport, timeout=httpx.Timeout(5.0, connect=2.0)) as client:
                response = client.get("http://localhost/health")
                response.raise_for_status()
                payload = response.json()
            if not payload.get("ok") or role not in (payload.get("profiles") or {}):
                raise RuntimeError(str(payload.get("error") or "role runtime is not ready"))
            profiles[role] = payload["profiles"][role]
        except Exception as exc:
            errors[role] = str(exc)[:250]
    return {"ok": not errors and len(profiles) == len(ROLES), "runtime": "hermes-cli",
            "protocol": 1, "profiles": profiles, "errors": errors}


def turn(role: str, prompt: str, session_id: str = "", calibration_id: str = "", on_event=None) -> dict:
    if role not in SOCKETS:
        raise ValueError("unknown Hermes V4 role")
    body = {"role": str(role), "prompt": str(prompt), "session_id": str(session_id or ""),
            "calibration_id": str(calibration_id or "")}
    transport = httpx.HTTPTransport(uds=SOCKETS[role])
    timeout = httpx.Timeout(360.0, connect=5.0, read=360.0, write=15.0, pool=5.0)
    with httpx.Client(transport=transport, timeout=timeout) as client:
        with client.stream("POST", "http://localhost/v1/turn", json=body) as response:
            if response.status_code != 200:
                detail = response.read().decode("utf-8", "replace")[:800]
                raise RuntimeError(f"Hermes role runner HTTP {response.status_code}: {detail}")
            result = None
            for line in response.iter_lines():
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except (TypeError, ValueError):
                    continue
                kind = item.get("type")
                if kind == "bridge_event":
                    if on_event:
                        on_event(item.get("event") or {})
                elif kind == "bridge_error":
                    raise RuntimeError(str(item.get("message") or "Hermes role runner failed")[:800])
                elif kind == "bridge_result":
                    result = item.get("result")
            if not isinstance(result, dict) or not result.get("text"):
                raise RuntimeError("Hermes role runner returned no final response")
            return result
