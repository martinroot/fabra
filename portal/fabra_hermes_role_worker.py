"""Narrow Unix-socket runner for the three isolated Fabra V4 Hermes profiles."""
from __future__ import annotations

import json
import os
import re
import signal
import shutil
import socketserver
import sqlite3
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit

import yaml

HOME = Path(os.getenv("HOME", "/home/main")).resolve()
PROFILE_ROOT = HOME / ".hermes" / "profiles"
HERMES_BIN = Path(os.getenv("HERMES_BIN", str(HOME / ".local/bin/hermes"))).resolve()
SOCKET_PATH = Path(os.getenv("FABRA_HERMES_SOCKET", "/run/fabra-hermes-role-worker/worker.sock"))
ACTIVE_ROLE = os.getenv("FABRA_HERMES_ROLE", "")
MAX_BODY = 60000
MAX_PROMPT = 50000
CALL_TIMEOUT = 300
ROLE_PROFILES = {
    "customer": "customer_v4",
    "executor": "executor_v4",
    "orchestrator": "orchestrator_v4",
}
SESSION_RE = re.compile(r"^[0-9]{8}_[0-9]{6}_[A-Za-z0-9]{6,12}$")
CALIBRATION_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
SECRET_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+|\b(sk-[A-Za-z0-9_-]{12,})\b|\b(sk-or-v1-[A-Za-z0-9_-]{12,})\b")
USAGE_FIELDS = (
    "api_call_count", "input_tokens", "output_tokens", "cache_read_tokens",
    "cache_write_tokens", "reasoning_tokens", "estimated_cost_usd", "actual_cost_usd",
)


def _profile(role: str) -> tuple[Path, dict]:
    profile_name = ROLE_PROFILES.get(role)
    if not profile_name or (ACTIVE_ROLE and ACTIVE_ROLE != role):
        raise ValueError("unknown Hermes role")
    home = (PROFILE_ROOT / profile_name).resolve()
    if home.parent != PROFILE_ROOT.resolve() or not home.is_dir():
        raise RuntimeError("Hermes profile directory is unavailable")
    cfg_path = home / "config.yaml"
    config = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    model_cfg = config.get("model") or {}
    if not isinstance(model_cfg, dict):
        model_cfg = {"default": model_cfg}
    model = model_cfg.get("default") or model_cfg.get("model") or ""
    if isinstance(model, dict):
        model = model.get("model") or model.get("id") or ""
    provider = str(model_cfg.get("provider") or "")
    platform_toolsets = config.get("platform_toolsets") or {}
    cli_toolsets = platform_toolsets.get("cli") or ["hermes-cli"]
    if isinstance(cli_toolsets, str):
        cli_toolsets = [cli_toolsets]
    return home, {"profile": profile_name, "provider": provider, "model": str(model),
                  "toolsets": ",".join(str(x) for x in cli_toolsets)}


def _session_exists(home: Path, session_id: str) -> bool:
    if not SESSION_RE.fullmatch(session_id):
        return False
    db_path = home / "state.db"
    if not db_path.is_file():
        return False
    try:
        uri = f"file:{db_path}?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=2.0) as con:
            return con.execute("SELECT 1 FROM sessions WHERE id=? LIMIT 1", (session_id,)).fetchone() is not None
    except (sqlite3.Error, OSError):
        return False


def _session_cwd(home: Path, session_id: str) -> Path:
    uri = f"file:{home / 'state.db'}?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=2.0) as con:
        row = con.execute("SELECT cwd FROM sessions WHERE id=? LIMIT 1", (session_id,)).fetchone()
    if not row or not row[0]:
        raise ValueError("Hermes session has no recorded working directory")
    cwd = Path(str(row[0])).resolve()
    role_workspace = (home / "workspace").resolve()
    if cwd != HOME.resolve() and role_workspace not in cwd.parents and cwd != role_workspace:
        raise ValueError("Hermes session working directory is outside its allowed workspace")
    return cwd


def _usage_snapshot(home: Path, session_id: str) -> dict:
    db_path = home / "state.db"
    if not session_id or not db_path.is_file():
        return {}
    try:
        uri = f"file:{db_path}?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=4.0) as con:
            con.row_factory = sqlite3.Row
            rows = con.execute(
                "SELECT model,billing_provider,task,api_call_count,input_tokens,output_tokens,"
                "cache_read_tokens,cache_write_tokens,reasoning_tokens,estimated_cost_usd,"
                "actual_cost_usd,cost_status,cost_source FROM session_model_usage WHERE session_id=?",
                (session_id,),
            ).fetchall()
        return {
            (str(r["model"] or ""), str(r["billing_provider"] or ""), str(r["task"] or "")): {
                **{key: float(r[key] or 0) for key in USAGE_FIELDS},
                "cost_status": r["cost_status"], "cost_source": r["cost_source"],
            }
            for r in rows
        }
    except (sqlite3.Error, OSError):
        return {}


def _usage_delta(before: dict, after: dict, stream_tokens: dict) -> dict:
    totals = {key: 0.0 for key in USAGE_FIELDS}
    models = []
    statuses, sources = set(), set()
    unpriced_calls = 0
    for key, row in after.items():
        old = before.get(key, {})
        delta = {field: max(0.0, row[field] - float(old.get(field) or 0)) for field in USAGE_FIELDS}
        if not any(delta[field] for field in USAGE_FIELDS):
            continue
        for field in USAGE_FIELDS:
            totals[field] += delta[field]
        row_status = str(row.get("cost_status") or "")
        row_source = row.get("cost_source")
        if row_status:
            statuses.add(row_status)
        if row_source:
            sources.add(str(row_source))
        if delta["api_call_count"] and not row_source and "actual" not in row_status.lower():
            # Hermes can store a priced, single auxiliary call (notably title_generation)
            # with a non-zero estimate but omit cost_status/cost_source. Trust only that
            # explicit one-call estimate; a multi-call bucket may hide unpriced calls.
            if int(delta["api_call_count"]) == 1 and delta["estimated_cost_usd"] > 0:
                row_source = "hermes_session_estimate"
                row_status = row_status or "estimated"
                sources.add(row_source)
                statuses.add(row_status)
            else:
                unpriced_calls += int(delta["api_call_count"])
        models.append({
            "model": key[0], "provider": key[1], "task": key[2],
            "api_calls": int(delta["api_call_count"]),
            "input_tokens": int(delta["input_tokens"]),
            "output_tokens": int(delta["output_tokens"]),
            "cache_read_tokens": int(delta["cache_read_tokens"]),
            "cache_write_tokens": int(delta["cache_write_tokens"]),
            "reasoning_tokens": int(delta["reasoning_tokens"]),
            "estimated_cost_usd": delta["estimated_cost_usd"] if row_source else None,
            "actual_cost_usd": delta["actual_cost_usd"] if "actual" in row_status.lower() else None,
            "cost_status": row_status or None, "cost_source": row_source,
        })
    # The terminal stream is authoritative for token counts when an older session DB schema omits a
    # counter, but it does not contain provider cost; never invent a cost from token volume.
    for field, stream_key in (("input_tokens", "input"), ("output_tokens", "output"),
                              ("cache_read_tokens", "cache_read"), ("cache_write_tokens", "cache_write")):
        totals[field] = max(totals[field], float(stream_tokens.get(stream_key) or 0))
    totals = {key: int(value) if key.endswith("tokens") or key == "api_call_count" else value for key, value in totals.items()}
    cost_known = bool(sources) or "actual" in statuses
    complete_cost = cost_known and unpriced_calls == 0
    return {
        "api_calls": int(totals["api_call_count"]),
        "input_tokens": int(totals["input_tokens"]),
        "uncached_input_tokens": int(totals["input_tokens"]),
        "output_tokens": int(totals["output_tokens"]),
        "cache_read_tokens": int(totals["cache_read_tokens"]),
        "cache_write_tokens": int(totals["cache_write_tokens"]),
        "reasoning_tokens": int(totals["reasoning_tokens"]),
        "estimated_cost_usd": totals["estimated_cost_usd"] if sources and complete_cost else None,
        "actual_cost_usd": totals["actual_cost_usd"] if "actual" in statuses else None,
        "cost_status": "partial" if unpriced_calls else ("actual" if "actual" in statuses else ("estimated" if sources else "unknown")),
        "cost_source": ",".join(sorted(sources)) or None,
        "unpriced_api_calls": unpriced_calls,
        "models": models,
    }


def _clean_error(text: str) -> str:
    text = SECRET_RE.sub(lambda m: (m.group(1) + "[redacted]") if m.group(1) else "[redacted]", text or "")
    return text[-700:].strip() or "Hermes process failed; see the role profile error log"


class RoleServer(socketserver.UnixStreamServer):
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FabraHermesRole/1"

    def log_message(self, fmt, *args):
        # Request payloads and model text are intentionally never written to the service log.
        return

    def _json_response(self, status: int, payload: dict):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _chunk(self, payload: dict):
        data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
        self.wfile.flush()

    def do_GET(self):
        if urlsplit(self.path).path != "/health":
            self._json_response(404, {"ok": False, "error": "not found"})
            return
        profiles = {}
        try:
            if not HERMES_BIN.is_file() or not os.access(HERMES_BIN, os.X_OK):
                raise RuntimeError("Hermes CLI is unavailable")
            for role in (ACTIVE_ROLE,) if ACTIVE_ROLE else ROLE_PROFILES:
                _, meta = _profile(role)
                profiles[role] = {key: meta[key] for key in ("profile", "provider", "model", "toolsets")}
            self._json_response(200, {"ok": True, "runtime": "hermes-cli", "protocol": 1, "profiles": profiles})
        except Exception as exc:
            self._json_response(503, {"ok": False, "runtime": "hermes-cli", "error": _clean_error(str(exc))})

    def do_POST(self):
        if urlsplit(self.path).path != "/v1/turn":
            self._json_response(404, {"ok": False, "error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 2 or length > MAX_BODY:
                raise ValueError("request size is invalid")
            request = json.loads(self.rfile.read(length))
            role = str(request.get("role") or "")
            prompt = str(request.get("prompt") or "")
            session_id = str(request.get("session_id") or "")
            calibration_id = str(request.get("calibration_id") or "")
            if role not in ROLE_PROFILES or (ACTIVE_ROLE and role != ACTIVE_ROLE):
                raise ValueError("unknown Hermes role")
            if not prompt or len(prompt) > MAX_PROMPT:
                raise ValueError("prompt size is invalid")
            if not CALIBRATION_RE.fullmatch(calibration_id):
                raise ValueError("calibration id is invalid")
            home, meta = _profile(role)
            if session_id and not _session_exists(home, session_id):
                raise ValueError("session does not belong to the selected Hermes profile")
            if not HERMES_BIN.is_file() or not os.access(HERMES_BIN, os.X_OK):
                raise RuntimeError("Hermes CLI is unavailable")
        except Exception as exc:
            self._json_response(400, {"ok": False, "error": _clean_error(str(exc))})
            return

        workspace = (home / "workspace" / "fabra-calibration" / calibration_id).resolve()
        if home not in workspace.parents:
            self._json_response(400, {"ok": False, "error": "workspace path rejected"})
            return
        workspace.mkdir(parents=True, exist_ok=True)
        before = _usage_snapshot(home, session_id)
        cmd = [
            str(HERMES_BIN), "chat", "--query-file", "-", "--format", "stream-json",
            "--max-turns", "8",
            "--run-budget", "240",
        ]
        if session_id:
            cmd += ["--resume", session_id]
            command_cwd = _session_cwd(home, session_id)
        else:
            cmd += ["--in", str(workspace), "--no-restore-cwd"]
            command_cwd = workspace
        prompt = ("Private Hermes role workspace (use this exact directory for native file/terminal tools; "
                  "do not write outside it): " + str(workspace) + "\n\n" + prompt)
        env = {
            "HOME": str(HOME), "HERMES_HOME": str(home),
            "PATH": f"{HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "NO_COLOR": "1",
        }
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        began = time.monotonic()
        try:
            with tempfile.TemporaryFile(mode="w+b") as err_file:
                proc = subprocess.Popen(
                    cmd, cwd=str(command_cwd), env=env, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=err_file, text=True,
                    encoding="utf-8", errors="replace", bufsize=1, close_fds=True,
                    start_new_session=True,
                )
                timer = threading.Timer(CALL_TIMEOUT, lambda: os.killpg(proc.pid, signal.SIGKILL) if proc.poll() is None else None)
                timer.daemon = True
                timer.start()
                try:
                    proc.stdin.write(prompt)
                    proc.stdin.close()
                    final = None
                    actual_session = session_id
                    text_parts = []
                    for line in proc.stdout:
                        try:
                            event = json.loads(line)
                        except (TypeError, ValueError):
                            continue
                        kind = event.get("type")
                        if kind == "system" and event.get("subtype") == "init":
                            actual_session = str(event.get("session_id") or actual_session)
                            self._chunk({"type": "bridge_event", "event": {
                                "type": "session", "session_id": actual_session,
                                "model": str(event.get("model") or meta["model"]),
                            }})
                        elif kind == "tool_use":
                            self._chunk({"type": "bridge_event", "event": {
                                "type": "tool_use", "name": str(event.get("name") or "unknown")[:100],
                            }})
                        elif kind == "tool_result":
                            self._chunk({"type": "bridge_event", "event": {
                                "type": "tool_result", "name": str(event.get("name") or "unknown")[:100],
                                "duration_ms": max(0, int(event.get("duration_ms") or 0)),
                                "is_error": bool(event.get("is_error")),
                            }})
                        elif kind == "result":
                            final = event
                            actual_session = str(event.get("session_id") or actual_session)
                    return_code = proc.wait(timeout=CALL_TIMEOUT)
                    if return_code != 0 or not isinstance(final, dict) or int(final.get("exit_code") or 0) != 0:
                        err_file.seek(0)
                        detail = err_file.read(8000).decode("utf-8", "replace")
                        raise RuntimeError(_clean_error(detail) or "Hermes command ended without a successful result")
                    text = str(final.get("text") or "").strip()
                    if not text:
                        raise RuntimeError("Hermes returned an empty final response")
                    if not SESSION_RE.fullmatch(actual_session) or not _session_exists(home, actual_session):
                        raise RuntimeError("Hermes stream did not resolve to a session in this role profile")
                    tokens = final.get("tokens") if isinstance(final.get("tokens"), dict) else {}
                    after = _usage_snapshot(home, actual_session)
                    usage = _usage_delta(before, after, tokens)
                    if usage["api_calls"] < 1:
                        raise RuntimeError("Hermes did not persist per-turn API usage; refusing unmetered calibration")
                    if usage.get("unpriced_api_calls"):
                        raise RuntimeError("Hermes provider cost is incomplete; refusing unmetered calibration")
                    if usage["estimated_cost_usd"] is None and usage["actual_cost_usd"] is None:
                        raise RuntimeError("Hermes cost is unknown; refusing to charge or budget this turn")
                    primary = next((item for item in reversed(usage["models"]) if item.get("api_calls")), {})
                    self._chunk({"type": "bridge_result", "result": {
                        "text": text, "session_id": actual_session,
                        "profile": meta["profile"], "provider": primary.get("provider") or meta["provider"],
                        "model": primary.get("model") or meta["model"],
                        "workspace": "workspace/fabra-calibration/" + calibration_id,
                        "transcript_path": "state.db#sessions/" + actual_session,
                        "duration_ms": int((time.monotonic() - began) * 1000), "usage": usage,
                    }})
                finally:
                    timer.cancel()
                    if proc.poll() is None:
                        try:
                            os.killpg(proc.pid, signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                        try:
                            proc.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            try:
                                os.killpg(proc.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            proc.wait(timeout=3)
        except Exception as exc:
            try:
                self._chunk({"type": "bridge_error", "message": _clean_error(str(exc))})
            except (BrokenPipeError, OSError):
                pass
        finally:
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, OSError):
                pass
            self.close_connection = True


def main():
    if ACTIVE_ROLE not in ROLE_PROFILES:
        raise SystemExit("FABRA_HERMES_ROLE must select one Hermes role")
    if not HERMES_BIN.is_file():
        raise SystemExit("Hermes CLI is not installed")
    SOCKET_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        SOCKET_PATH.unlink()
    except FileNotFoundError:
        pass
    with RoleServer(str(SOCKET_PATH), Handler) as server:
        os.chmod(SOCKET_PATH, 0o660)
        server.serve_forever(poll_interval=0.5)


if __name__ == "__main__":
    main()
