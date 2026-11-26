"""JobLock Workspace Core v2.

Backward-compatible platform primitives layered on top of the existing orders table.
Every specialized agent can use the same workspace, event, artifact and approval model.
"""
from __future__ import annotations
import json, os, re, shutil, uuid, datetime
from pathlib import Path
import pymysql
import config as C

DB = dict(C.DB, cursorclass=pymysql.cursors.DictCursor, autocommit=True)


def db():
    return pymysql.connect(**DB)


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def safe_id(value: str) -> str:
    value = re.sub(r"[^0-9A-Za-z_.-]", "", value or "")
    if not value:
        raise ValueError("invalid id")
    return value


def workspace_dir(workspace_id: str) -> Path:
    wid = safe_id(workspace_id)
    root = C.DATA_DIR / "workspaces" / wid
    for sub in ("repo", "uploads", "downloads", "artifacts", "state"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def ensure_workspace(order_number: str, agent_slug: str, environment: str = "text-basic", persistent: bool = False) -> dict:
    number = safe_id(order_number)
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM workspaces WHERE order_number=%s LIMIT 1", (number,))
            row = cur.fetchone()
            if row:
                workspace_dir(row["workspace_id"])
                return row
            wid = "WS-" + uuid.uuid4().hex[:12]
            cur.execute(
                "INSERT INTO workspaces(workspace_id,order_number,agent_slug,environment,persistent,status,meta_json) "
                "VALUES(%s,%s,%s,%s,%s,'active','{}')",
                (wid, number, agent_slug, environment or "text-basic", 1 if persistent else 0),
            )
            cur.execute("SELECT * FROM workspaces WHERE workspace_id=%s", (wid,))
            row = cur.fetchone()
            workspace_dir(wid)
            return row
    finally:
        c.close()


def get_workspace(order_number: str) -> dict | None:
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM workspaces WHERE order_number=%s LIMIT 1", (order_number,))
            return cur.fetchone()
    finally:
        c.close()


def emit(order_number: str, event_type: str, label: str = "", data: dict | None = None,
         visibility: str = "public", source: str = "runtime") -> int:
    data = data or {}
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute(
                "INSERT INTO job_events(order_number,event_type,label,data_json,visibility,source) "
                "VALUES(%s,%s,%s,%s,%s,%s)",
                (order_number, event_type, label, json.dumps(data, ensure_ascii=False), visibility, source),
            )
            return int(cur.lastrowid)
    finally:
        c.close()


def events(order_number: str, after_id: int = 0, limit: int = 200, public_only: bool = True) -> list[dict]:
    c = db()
    try:
        with c.cursor() as cur:
            sql = "SELECT * FROM job_events WHERE order_number=%s AND id>%s"
            args = [order_number, int(after_id)]
            if public_only:
                sql += " AND visibility='public'"
            sql += " ORDER BY id ASC LIMIT %s"
            args.append(max(1, min(int(limit), 500)))
            cur.execute(sql, args)
            rows = cur.fetchall()
        for r in rows:
            try:
                r["data"] = json.loads(r.get("data_json") or "{}")
            except Exception:
                r["data"] = {}
            r.pop("data_json", None)
            if hasattr(r.get("created"), "isoformat"):
                r["created"] = r["created"].isoformat(timespec="seconds")
        return rows
    finally:
        c.close()


def create_artifact(order_number: str, src: str | Path, artifact_type: str = "file",
                    filename: str | None = None, mime: str = "application/octet-stream",
                    meta: dict | None = None) -> dict:
    ws = get_workspace(order_number)
    if not ws:
        raise ValueError("workspace not found")
    src = Path(src)
    if not src.exists() or not src.is_file():
        raise FileNotFoundError(str(src))
    aid = "ART-" + uuid.uuid4().hex[:12]
    name = filename or src.name
    name = re.sub(r"[^0-9A-Za-zА-Яа-яЁё_.() -]", "_", name)[:180] or "result.bin"
    dst = workspace_dir(ws["workspace_id"]) / "artifacts" / (aid + "-" + name)
    shutil.copy2(src, dst)
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute(
                "INSERT INTO artifacts(artifact_id,order_number,workspace_id,type,mime,filename,path,size_bytes,meta_json) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (aid, order_number, ws["workspace_id"], artifact_type, mime, name, str(dst), dst.stat().st_size,
                 json.dumps(meta or {}, ensure_ascii=False)),
            )
    finally:
        c.close()
    emit(order_number, "artifact.created", f"Создан файл: {name}", {"artifact_id": aid, "filename": name, "type": artifact_type})
    return {"artifact_id": aid, "filename": name, "mime": mime, "size_bytes": dst.stat().st_size, "type": artifact_type}


def list_artifacts(order_number: str) -> list[dict]:
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT artifact_id,type,mime,filename,size_bytes,meta_json,created FROM artifacts WHERE order_number=%s ORDER BY id", (order_number,))
            rows = cur.fetchall()
        for r in rows:
            try: r["meta"] = json.loads(r.pop("meta_json") or "{}")
            except Exception: r["meta"] = {}
            if hasattr(r.get("created"), "isoformat"): r["created"] = r["created"].isoformat(timespec="seconds")
        return rows
    finally:
        c.close()


def request_approval(order_number: str, action: str, reason: str, risk: str = "medium", payload: dict | None = None) -> dict:
    aid = "APR-" + uuid.uuid4().hex[:12]
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute(
                "INSERT INTO approvals(approval_id,order_number,action,reason,risk,payload_json,status) "
                "VALUES(%s,%s,%s,%s,%s,%s,'pending')",
                (aid, order_number, action, reason, risk, json.dumps(payload or {}, ensure_ascii=False)),
            )
    finally:
        c.close()
    emit(order_number, "approval.requested", reason, {"approval_id": aid, "action": action, "risk": risk})
    return {"approval_id": aid, "status": "pending", "action": action, "reason": reason, "risk": risk}


def decide_approval(order_number: str, approval_id: str, decision: str, actor: str = "user") -> dict:
    if decision not in ("approved", "rejected"):
        raise ValueError("decision must be approved or rejected")
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("UPDATE approvals SET status=%s,decided_by=%s,decided_at=NOW() WHERE order_number=%s AND approval_id=%s AND status='pending'",
                        (decision, actor, order_number, approval_id))
            if cur.rowcount != 1:
                raise ValueError("approval not found or already decided")
    finally:
        c.close()
    emit(order_number, "approval." + decision, f"Действие {decision}", {"approval_id": approval_id}, source="user")
    return {"approval_id": approval_id, "status": decision}


def pending_approvals(order_number: str) -> list[dict]:
    c = db()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT approval_id,action,reason,risk,payload_json,status,created FROM approvals WHERE order_number=%s AND status='pending' ORDER BY id", (order_number,))
            rows = cur.fetchall()
        for r in rows:
            try: r["payload"] = json.loads(r.pop("payload_json") or "{}")
            except Exception: r["payload"] = {}
            if hasattr(r.get("created"), "isoformat"): r["created"] = r["created"].isoformat(timespec="seconds")
        return rows
    finally:
        c.close()
