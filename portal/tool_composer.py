"""Tool Composition Layer v1.
Builds a constrained JSON plan from an agent's allowlisted tools and can execute it.
The model never receives arbitrary code execution rights; every step is validated
against tool_registry and the agent package before execution.
"""
from __future__ import annotations
import json, re
import engine as E
import tool_registry as TR
import workspace_core as W


def _agent(number):
    od=E.load_json(E.order_dir(number)/"order.json",{})
    a=E.find_agent(od.get("slug") or "")
    if not a: raise ValueError("agent unavailable")
    return a


def allowed_tools(number):
    a=_agent(number); pkg=a.get("package") or {}; ids=((pkg.get("tools") or {}).get("allow") or [])
    TR.validate_tool_ids(ids)
    return ids


def plan(number: str, goal: str, context: dict|None=None):
    a=_agent(number); pkg=a.get("package") or {}; allowed=allowed_tools(number)
    if not allowed: raise ValueError("agent has no composer tools")
    specs=[x for x in TR.manifest() if x["id"] in allowed]
    brain=str(pkg.get("brain") or a.get("role") or "")
    system=("You are a constrained tool planner. Return ONLY a JSON array. "
            "Each item: {\"id\":\"step-1\",\"tool\":\"allowed.tool\",\"label\":\"public Russian status\",\"args\":{...}}. "
            "Use only tools listed below. Never invent files; reference workspace paths supplied in context. "
            "Prefer deterministic local tools before provider generation. Maximum 12 steps.\n\nAGENT:\n"+brain[:6000]+
            "\n\nTOOLS:\n"+json.dumps(specs,ensure_ascii=False))
    user="GOAL:\n"+str(goal)[:5000]+"\n\nCONTEXT:\n"+json.dumps(context or {},ensure_ascii=False)[:12000]
    model=a.get("model") or E.C.DEFAULT_MODEL
    prov,real,_=E.route_model(model)
    raw=E.complete(prov,real,[{"role":"system","content":system},{"role":"user","content":user}],max_tokens=2600)
    txt=raw.strip(); txt=re.sub(r"^```(?:json)?\s*|\s*```$","",txt,flags=re.S)
    rows=json.loads(txt)
    if not isinstance(rows,list) or not rows: raise ValueError("planner returned empty plan")
    clean=[]
    for i,row in enumerate(rows[:12],1):
        if not isinstance(row,dict): continue
        tool=str(row.get("tool") or "")
        if tool not in allowed: raise ValueError("planner requested forbidden tool: "+tool)
        clean.append({"id":str(row.get("id") or f"step-{i}"),"tool":tool,"label":str(row.get("label") or TR.REGISTRY[tool]["description"]),"args":row.get("args") if isinstance(row.get("args"),dict) else {}})
    W.emit(number,"composer.plan","План работы собран",{"steps":clean})
    return {"model":real,"steps":clean}


def execute_plan(number: str, steps: list):
    allowed=set(allowed_tools(number)); results=[]
    for i,row in enumerate(steps[:12],1):
        tool=str((row or {}).get("tool") or "")
        if tool not in allowed: raise PermissionError("forbidden tool: "+tool)
        label=str((row or {}).get("label") or TR.REGISTRY[tool]["description"])
        W.emit(number,"composer.step",label,{"index":i,"total":len(steps),"tool":tool})
        res=TR.execute(number,tool,(row or {}).get("args") or {})
        results.append({"tool":tool,"result":res})
        if res.get("approval"):
            W.emit(number,"composer.paused","Ожидаю подтверждение",{"tool":tool,"approval":res.get("approval")})
            return {"ok":False,"paused":True,"results":results}
        if res.get("adapter_required"):
            W.emit(number,"composer.adapter_required","Нужен подключённый провайдер",{"tool":tool,"adapter":res.get("adapter")})
            return {"ok":False,"adapter_required":True,"results":results}
        if not res.get("ok",False):
            return {"ok":False,"results":results}
    W.emit(number,"composer.completed","Композиция выполнена",{"steps":len(results)})
    return {"ok":True,"results":results}
