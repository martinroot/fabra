"""Agent Factory: DSL, model routing, cost estimate, generation and publishing."""
from __future__ import annotations
import copy, hashlib, json, re, shutil, time
from pathlib import Path
import yaml
import httpx
import config as C

SCHEMA_VERSION = 2
MODEL_CACHE = C.DATA_DIR / "openrouter-models.json"
MODEL_CACHE_TTL = 3600
DEFAULT_CLASSES = {
    "economy": {"candidates": [C.DEFAULT_MODEL], "max_prompt_usd_per_m": 1.0},
    "standard": {"candidates": [C.DEFAULT_MODEL], "max_prompt_usd_per_m": 5.0},
    "premium": {"candidates": [C.DEFAULT_MODEL], "max_prompt_usd_per_m": 30.0},
}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")


def _atomic(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def get_models(refresh=False) -> list[dict]:
    """OpenRouter catalog, normalized to per-million-token prices."""
    if not refresh and MODEL_CACHE.exists() and time.time() - MODEL_CACHE.stat().st_mtime < MODEL_CACHE_TTL:
        try:
            return json.loads(MODEL_CACHE.read_text(encoding="utf-8"))
        except Exception:
            pass
    headers = {}
    if C.OPENROUTER_KEY:
        headers["Authorization"] = "Bearer " + C.OPENROUTER_KEY
    r = httpx.get("https://openrouter.ai/api/v1/models", headers=headers, timeout=30)
    r.raise_for_status()
    out = []
    for m in (r.json().get("data") or []):
        p = m.get("pricing") or {}
        try: pin = float(p.get("prompt") or 0) * 1_000_000
        except Exception: pin = 0.0
        try: pout = float(p.get("completion") or 0) * 1_000_000
        except Exception: pout = 0.0
        out.append({
            "id": m.get("id") or "", "name": m.get("name") or m.get("id") or "",
            "context": int(m.get("context_length") or 0),
            "prompt_per_m": pin, "completion_per_m": pout,
            "input_modalities": ((m.get("architecture") or {}).get("input_modalities") or []),
            "supported_parameters": m.get("supported_parameters") or [],
        })
    MODEL_CACHE.parent.mkdir(parents=True, exist_ok=True)
    _atomic(MODEL_CACHE, json.dumps(out, ensure_ascii=False, indent=2))
    return out


def model_map(refresh=False):
    try:
        return {m["id"]: m for m in get_models(refresh=refresh)}
    except Exception:
        return {}


def validate_package(pkg: dict) -> dict:
    if not isinstance(pkg, dict):
        raise ValueError("agent package must be an object")
    p = copy.deepcopy(pkg)
    p["schema_version"] = int(p.get("schema_version") or 1)
    if p["schema_version"] not in (1, 2):
        raise ValueError("unsupported schema_version")
    slug = str(p.get("slug") or "").strip().lower()
    if not SLUG_RE.match(slug):
        raise ValueError("slug: 3-64 chars, lowercase latin/digits/hyphens")
    p["slug"] = slug
    for key in ("title", "category"):
        if not str(p.get(key) or "").strip():
            raise ValueError(f"{key} is required")
    brain = str(p.get("brain") or "").strip()
    if len(brain) < 80:
        raise ValueError("brain is too short")
    p["brain"] = brain
    io = p.get("io") or {}
    if not isinstance(io, dict) or not isinstance(io.get("inputs"), list) or not io.get("inputs"):
        raise ValueError("io.inputs must be a non-empty list")
    p["io"] = io
    steps = p.get("pipeline") or []
    if not isinstance(steps, list) or not 1 <= len(steps) <= 12:
        raise ValueError("pipeline must contain 1..12 steps")
    ids = set()
    clean_steps = []
    for i, s in enumerate(steps, 1):
        if not isinstance(s, dict): raise ValueError(f"pipeline[{i}] must be object")
        sid = re.sub(r"[^a-z0-9_-]", "-", str(s.get("id") or f"step-{i}").lower()).strip("-")
        if not sid or sid in ids: raise ValueError(f"pipeline step id invalid/duplicate: {sid}")
        ids.add(sid)
        act = str(s.get("act") or "").strip()
        if len(act) < 8: raise ValueError(f"pipeline[{i}].act too short")
        mc = str(s.get("model_class") or "standard")
        if mc not in ("economy", "standard", "premium"): raise ValueError(f"bad model_class: {mc}")
        mt = int(s.get("max_tokens") or 1600)
        if mt < 128 or mt > 20000: raise ValueError(f"bad max_tokens in {sid}")
        row = {"id": sid, "act": act, "model_class": mc, "max_tokens": mt}
        if p["schema_version"] >= 2:
            stype = str(s.get("type") or "llm")
            if stype not in ("llm", "tool_agent", "approval_tool", "media", "artifact"):
                raise ValueError(f"bad step type: {stype}")
            row["type"] = stype
            if s.get("tool"):
                row["tool"] = str(s.get("tool"))
            if s.get("args") is not None:
                if not isinstance(s.get("args"), dict):
                    raise ValueError(f"pipeline[{i}].args must be object")
                row["args"] = {str(k): v for k, v in s["args"].items()}
        clean_steps.append(row)
    p["pipeline"] = clean_steps
    routing = p.get("routing") or {}
    classes = routing.get("classes") if isinstance(routing, dict) else None
    if not isinstance(classes, dict): classes = copy.deepcopy(DEFAULT_CLASSES)
    for cls in ("economy", "standard", "premium"):
        cfg = classes.get(cls) or copy.deepcopy(DEFAULT_CLASSES[cls])
        cand = cfg.get("candidates") or [C.DEFAULT_MODEL]
        if not isinstance(cand, list) or not all(isinstance(x, str) and "/" in x for x in cand):
            raise ValueError(f"routing.classes.{cls}.candidates invalid")
        cfg["candidates"] = cand[:8]
        classes[cls] = cfg
    p["routing"] = {"classes": classes}
    product = p.get("product") or {}
    p["product"] = {
        "description": str(product.get("description") or "").strip(),
        "price_rub": float(product.get("price_rub") or 0),
        "unit": str(product.get("unit") or "job").strip() or "job",
        "margin": float(product.get("margin") or 3.0),
        "landing": product.get("landing") if isinstance(product.get("landing"), dict) else {},
        "acquisition": product.get("acquisition") if isinstance(product.get("acquisition"), dict) else {},
        "portfolio": product.get("portfolio") if isinstance(product.get("portfolio"), list) else [],
    }
    p["status"] = str(p.get("status") or "draft")
    if p["status"] not in ("draft", "live", "paused"): p["status"] = "draft"
    if p["schema_version"] >= 2:
        ws = p.get("workspace") or {}
        if not isinstance(ws, dict): raise ValueError("workspace must be object")
        p["workspace"] = {"environment": str(ws.get("environment") or "text-basic"), "persistent": bool(ws.get("persistent", False))}
        ui = p.get("ui") or {}
        if not isinstance(ui, dict): raise ValueError("ui must be object")
        template = str(ui.get("template") or "chat")
        if template not in ("chat", "workspace", "document", "media", "data", "presentation"):
            raise ValueError("unsupported ui.template")
        panels = ui.get("panels") or ["chat", "telemetry"]
        if not isinstance(panels, list): raise ValueError("ui.panels must be list")
        input_cfg = ui.get("input") if isinstance(ui.get("input"), dict) else {}
        master_cfg = ui.get("master") if isinstance(ui.get("master"), dict) else {}
        master_fields = []
        seen_master_ids = set()
        for field in (master_cfg.get("fields") or [])[:16]:
            if not isinstance(field, dict):
                continue
            fid = re.sub(r"[^a-z0-9_-]", "-", str(field.get("id") or "").lower()).strip("-")[:48]
            kind = str(field.get("type") or "text")
            if not fid or fid in seen_master_ids or kind not in ("text", "textarea", "url", "number", "select"):
                continue
            seen_master_ids.add(fid)
            row = {"id": fid, "label": str(field.get("label") or fid)[:120], "type": kind,
                   "required": bool(field.get("required")), "placeholder": str(field.get("placeholder") or "")[:240]}
            if kind == "select":
                row["options"] = [str(x)[:120] for x in (field.get("options") or [])[:24]]
            master_fields.append(row)
        controls = ui.get("controls") if isinstance(ui.get("controls"), list) else []
        actions = ui.get("actions") if isinstance(ui.get("actions"), list) else []
        preset_panel = ui.get("preset_panel") if isinstance(ui.get("preset_panel"), dict) else {}
        p["ui"] = {
            "template": template,
            "panels": [str(x) for x in panels][:12],
            "input": input_cfg,
            "master": {"title": str(master_cfg.get("title") or "Мастер работы")[:120],
                       "description": str(master_cfg.get("description") or "")[:600],
                       "submit_label": str(master_cfg.get("submit_label") or "Продолжить в чате")[:80],
                       "fields": master_fields},
            "controls": controls[:16],
            "actions": actions[:16],
            "preset_panel": preset_panel,
            "flow": ui.get("flow") if isinstance(ui.get("flow"), dict) else {},
            "presentation": ui.get("presentation") if isinstance(ui.get("presentation"), dict) else {},
            "document": ui.get("document") if isinstance(ui.get("document"), dict) else {},
            "connection": ui.get("connection") if isinstance(ui.get("connection"), dict) else {},
        }
        tools = p.get("tools") or {}
        if not isinstance(tools, dict): raise ValueError("tools must be object")
        allowed = tools.get("allow") or []
        try:
            import tool_registry as TR
            allowed = TR.validate_tool_ids(allowed, allow_sandbox=p.get("status") == "draft")
        except ImportError:
            allowed = [str(x) for x in allowed]
        approvals = tools.get("approvals") or {}
        if not isinstance(approvals, dict): raise ValueError("tools.approvals must be object")
        p["tools"] = {"allow": allowed, "approvals": approvals}
        interaction = p.get("interaction") or {}
        p["interaction"] = {"clarification": str(interaction.get("clarification") or "only_when_blocked"), "max_questions": int(interaction.get("max_questions") or 1)}
    return p


def choose_model(pkg: dict, model_class: str, catalog=None) -> str:
    p = validate_package(pkg)
    if C.FORCE_DEFAULT_MODEL:
        return C.DEFAULT_MODEL
    candidates = p["routing"]["classes"].get(model_class, {}).get("candidates") or [C.DEFAULT_MODEL]
    cat = catalog if isinstance(catalog, dict) else model_map()
    available = [x for x in candidates if x in cat] if cat else candidates
    if not available: available = candidates
    # cheapest expected text cost among explicit candidates; ordering is tie-breaker
    def score(mid):
        m = cat.get(mid, {}) if cat else {}
        return float(m.get("prompt_per_m") or 9999) * .35 + float(m.get("completion_per_m") or 9999) * .65
    return min(available, key=score) if cat else available[0]


def estimate(pkg: dict, input_tokens=2000, catalog=None) -> dict:
    p = validate_package(pkg)
    cat = catalog if isinstance(catalog, dict) else model_map()
    rows, total = [], 0.0
    carried = int(input_tokens)
    for s in p["pipeline"]:
        mid = choose_model(p, s["model_class"], cat)
        m = cat.get(mid, {}) if cat else {}
        out_t = int(s["max_tokens"] * .55)
        in_t = carried
        usd = (in_t / 1_000_000 * float(m.get("prompt_per_m") or 0) +
               out_t / 1_000_000 * float(m.get("completion_per_m") or 0))
        total += usd; carried += out_t
        rows.append({"step": s["id"], "class": s["model_class"], "model": mid,
                     "est_input_tokens": in_t, "est_output_tokens": out_t, "est_usd": round(usd, 6)})
    cost_rub = total * C.RUB_PER_USD
    margin = p["product"]["margin"]
    suggested = max(p["product"]["price_rub"], cost_rub * margin)
    return {"steps": rows, "cost_usd": round(total, 6), "cost_rub": round(cost_rub, 2),
            "suggested_price_rub": round(suggested, 2), "margin": margin}


def package_files(pkg: dict) -> dict[str, str]:
    p = validate_package(pkg)
    pipe = {
        "schema_version": p["schema_version"],
        "model": choose_model(p, "standard", {}),
        "routing": p["routing"],
        "steps": p["pipeline"],
    }
    return {
        "agent.yaml": yaml.safe_dump(p, allow_unicode=True, sort_keys=False),
        "AGENT.md": p["brain"].rstrip() + "\n",
        "pipeline.yaml": yaml.safe_dump(pipe, allow_unicode=True, sort_keys=False),
        "io.yaml": yaml.safe_dump(p["io"], allow_unicode=True, sort_keys=False),
        "ui.yaml": yaml.safe_dump(p.get("ui") or {"template":"chat","panels":["chat","telemetry"]}, allow_unicode=True, sort_keys=False),
        "tools.yaml": yaml.safe_dump(p.get("tools") or {"allow":[]}, allow_unicode=True, sort_keys=False),
    }


def generate(brief: str, model: str | None = None) -> dict:
    """Use the same OpenRouter runtime to design a new agent package."""
    import engine as E
    brief = (brief or "").strip()
    if len(brief) < 20: raise ValueError("Describe the agent task in more detail")
    model = model or C.FACTORY_MODEL or C.DEFAULT_MODEL
    system = """You are JobLock Agent Architect. Design a narrow production agent for ONE repeatable paid task.
Return ONLY valid JSON, no markdown. Required object:
{"schema_version":2,"slug":"...","title":"...","category":"...","status":"draft",
 "product":{"description":"...","price_rub":0,"unit":"job","margin":3.0},
 "brain":"detailed standing instructions, rules, quality bar, no internal chain of thought",
 "io":{"inputs":["..."],"optional":["..."],"questions":["..."]},
 "routing":{"classes":{"economy":{"candidates":["MODEL"]},"standard":{"candidates":["MODEL"]},"premium":{"candidates":["MODEL"]}}},
 "workspace":{"environment":"text-basic","persistent":false},"ui":{"template":"chat","panels":["chat","telemetry","artifacts"]},"tools":{"allow":[],"approvals":{}},"interaction":{"clarification":"only_when_blocked","max_questions":1},"pipeline":[{"id":"analyze","type":"llm","act":"...","model_class":"economy|standard|premium","max_tokens":1200}]}
Rules: 2-7 pipeline steps. Each step must produce a useful artifact for the next step. Prefer cheap classes for analysis/checking and standard/premium only where quality matters. Do not invent tools the brief does not require. Use the provided candidate model IDs only."""
    try:
        models = get_models()
        # Mix OpenRouter's default catalog ordering with low-cost choices; do not
        # reduce the architect's palette to the absolute cheapest models only.
        cheap = sorted(models, key=lambda x: (x["prompt_per_m"] + x["completion_per_m"], -x["context"]))[:12]
        palette = []
        for m in list(models[:18]) + cheap:
            mid = m.get("id")
            if mid and mid not in palette:
                palette.append(mid)
        palette = palette[:26]
    except Exception:
        palette = [C.DEFAULT_MODEL]
    try:
        import tool_registry as TR
        tool_ids = [x["id"] for x in TR.manifest()]
    except Exception:
        tool_ids = []
    user = ("Agent brief:\n" + brief[:12000] +
            "\n\nCandidate OpenRouter model IDs:\n" + "\n".join(palette) +
            "\n\nAvailable system tool IDs (use only when needed):\n" + "\n".join(tool_ids))
    prov, real, _ = E.route_model(model)
    raw = E.complete(prov, real, [{"role":"system","content":system},{"role":"user","content":user}], max_tokens=5000)
    txt = raw.strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.S)
    if not txt.startswith('{') and '{' in txt: txt=txt[txt.find('{'):]
    try: data=json.loads(txt)
    except json.JSONDecodeError:
        start=txt.find('{');
        if start<0: raise
        data,_=json.JSONDecoder().raw_decode(txt[start:])
    pkg = validate_package(data)
    return {"package": pkg, "estimate": estimate(pkg), "factory_model": real}


def publish(pkg: dict, overwrite=False) -> dict:
    import engine as E
    p = validate_package(pkg)
    d = C.AGENTS_DIR / p["slug"]
    exists = d.exists()
    if exists and not overwrite:
        raise FileExistsError("agent already exists; set overwrite=true")
    if exists:
        ver = d / "versions" / time.strftime("%Y%m%d-%H%M%S")
        ver.mkdir(parents=True, exist_ok=True)
        for name in ("agent.yaml", "AGENT.md", "pipeline.yaml", "io.yaml", "ui.yaml", "tools.yaml"):
            if (d / name).exists(): shutil.copy2(d / name, ver / name)
    d.mkdir(parents=True, exist_ok=True)
    for name, text in package_files(p).items(): _atomic(d / name, text)
    code = "A" + hashlib.sha1(p["slug"].encode()).hexdigest()[:7].upper()
    c = E.db()
    with c.cursor() as cur:
        cur.execute("""INSERT INTO agents(code,slug,cat,title,role,pipeline,pipeline_v,inputs,tokens,price,unit,status,version,kind,host,endpoint,questions,io,contract_version)
          VALUES(%s,%s,%s,%s,%s,'[]',1,'[]',0,%s,%s,%s,'1','text','joblock-dev',%s,'[]','{}','3')
          ON DUPLICATE KEY UPDATE cat=VALUES(cat),title=VALUES(title),role=VALUES(role),price=VALUES(price),unit=VALUES(unit),status=VALUES(status),endpoint=VALUES(endpoint),version=CAST(CAST(version AS UNSIGNED)+1 AS CHAR)""",
          (code,p["slug"],p["category"],p["title"],"Brains in agent package",p["product"]["price_rub"],p["product"]["unit"],p["status"],"/portal/ws/dc/"+p["slug"]))
        c.commit()
    c.close()
    return {"slug": p["slug"], "code": code, "status": p["status"], "files": list(package_files(p))}


def load_package(slug: str) -> dict:
    p = C.AGENTS_DIR / slug / "agent.yaml"
    if not p.exists(): raise FileNotFoundError(slug)
    return validate_package(yaml.safe_load(p.read_text(encoding="utf-8")))
