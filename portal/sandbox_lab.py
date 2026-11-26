"""Generic sandbox-native self-authoring tool and scenario operations.

Candidate modules are authored in an iteration pack, executed only by
sandbox_code_runner, tested against public/hidden JSON scenarios, and copied into a
new draft candidate only after the suite passes. This module does not dispatch host
shell commands or touch production packages.
"""
from __future__ import annotations

import ast
import base64
import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path

import yaml
import sandbox_code_runner as RUNNER

META_TOOLS = {
    "sandbox.code.read", "sandbox.code.write", "sandbox.code.test", "sandbox.scenario.write",
    "sandbox.scenario.run", "sandbox.candidate.commit",
}
ROLE_CAPABILITIES = {
    "sandbox.read", "sandbox.write", "sandbox.code.execute", "sandbox.scenario.author",
    "sandbox.scenario.execute", "sandbox.candidate.commit", "sandbox.task.tools",
    "sandbox.permissions.manage",
}
TOOL_CAPABILITY = {
    "sandbox.code.read": "sandbox.read",
    "sandbox.code.write": "sandbox.write",
    "sandbox.code.test": "sandbox.code.execute",
    "sandbox.scenario.write": "sandbox.scenario.author",
    "sandbox.scenario.run": "sandbox.scenario.execute",
    "sandbox.candidate.commit": "sandbox.candidate.commit",
    "sandbox.custom.invoke": "sandbox.task.tools",
}
SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
MAX_CODE = 256_000
MAX_SCENARIOS = 24


def _tool_dir(root: Path) -> Path:
    return Path(root) / "pack" / "custom_tools"


def _scenario_dir(root: Path) -> Path:
    return Path(root) / "pack" / "tests" / "scenarios"


def _slug(value):
    text = str(value or "")
    if not SLUG_RE.fullmatch(text):
        raise ValueError("tool/scenario slug must be 2..64 lowercase letters, digits, '_' or '-'")
    return text


def read_code(root: Path, args: dict) -> dict:
    slug = _slug(args.get("slug"))
    path = _tool_dir(Path(root)) / (slug + ".py")
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_CODE:
        raise ValueError("candidate code file unavailable")
    return {"ok": True, "candidate_only": True, "path": f"custom_tools/{slug}.py",
            "code": path.read_text(encoding="utf-8")}


def write_code(root: Path, args: dict) -> dict:
    slug = _slug(args.get("slug"))
    code = args.get("code")
    if not isinstance(code, str) or not 20 <= len(code.encode("utf-8")) <= MAX_CODE:
        raise ValueError("candidate code must be 20..256KB")
    # Models sometimes wrap Python in markdown fences; strip them before validation.
    stripped = code.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:python)?\s*\n?", "", stripped)
        stripped = re.sub(r"\n?```\s*$", "", stripped)
        if stripped and 20 <= len(stripped.encode("utf-8")) <= MAX_CODE:
            code = stripped
    ast.parse(code, filename=slug + ".py")
    folder = _tool_dir(Path(root))
    folder.mkdir(parents=True, exist_ok=True)
    if folder.is_symlink():
        raise ValueError("custom_tools directory cannot be a symlink")
    target = folder / (slug + ".py")
    if target.is_symlink():
        raise ValueError("candidate code symlinks are forbidden")
    target.write_text(code, encoding="utf-8")
    return {"ok": True, "candidate_only": True, "path": f"custom_tools/{slug}.py",
            "size": target.stat().st_size, "sha256": hashlib.sha256(target.read_bytes()).hexdigest()}


def _normalize_cases(cases):
    if isinstance(cases, dict):cases=cases.get("cases") or cases.get("scenarios")
    if not isinstance(cases, list) or not 1 <= len(cases) <= MAX_SCENARIOS:
        raise ValueError(f"scenarios require 1..{MAX_SCENARIOS} cases")
    out = []
    for index, case in enumerate(cases, 1):
        if not isinstance(case, dict):raise ValueError("scenario case must be an object")
        input_data=next((case.get(k) for k in ("input","args","payload","test_input","input_data") if isinstance(case.get(k),dict)),None)
        if input_data is None:
            reserved={"name","id","scenario_id","tool","tool_name","tool_slug","visibility","expect","expected","expected_output","expected_result","assertions","description"}
            input_data={k:v for k,v in case.items() if k not in reserved and not k.startswith("expect_")}
        expected=next((case.get(k) for k in ("expected","expect","expected_output","expected_result","assertions") if case.get(k) is not None),None)
        if isinstance(expected,list):
            mapped={}
            for assertion in expected:
                if not isinstance(assertion,dict):continue
                key=str(assertion.get("path") or assertion.get("field") or "").strip()
                if key and "." not in key:
                    if "equals" in assertion:mapped[key]=assertion["equals"]
                    elif "expected" in assertion:mapped[key]=assertion["expected"]
                    elif "value" in assertion:mapped[key]=assertion["value"]
            expected=mapped
        if not isinstance(expected,dict) or not expected:
            expected={k[len("expect_"):]:v for k,v in case.items() if k.startswith("expect_")}
        if not isinstance(input_data,dict) or not expected:
            raise ValueError("each scenario case needs object input and expected/assertions")
        item = {"name": str(case.get("name") or case.get("id") or f"case-{index}")[:100],
                "input": input_data, "expected": expected}
        if len(json.dumps(item, ensure_ascii=False).encode()) > 12_000:
            raise ValueError("each scenario case must be <=12KB")
        out.append(item)
    return out


def _normalized_args(tool, args, root):
    args=dict(args or {})
    slug=args.get("slug")
    if not slug:
        for key in ("tool_slug","module_slug","module_name","custom_tool_slug","tool_name","module","scenario_tool","name","scenario_id","filename","path"):
            if args.get(key):
                slug=Path(str(args[key])).stem
                break
    if not slug and tool in ("sandbox.code.test","sandbox.scenario.run","sandbox.candidate.commit","sandbox.custom.invoke"):
        modules=sorted(p.stem for p in _tool_dir(Path(root)).glob("*.py")) if _tool_dir(Path(root)).is_dir() else []
        if len(modules)==1:slug=modules[0]
    slug=str(slug or "")
    if tool=="sandbox.scenario.write" and not args.get("tool_slug"):
        for suffix in ("_scenarios","_public","_tests","-scenarios","-public","-tests"):
            if slug.endswith(suffix):slug=slug[:-len(suffix)];break
    if tool=="sandbox.scenario.run" and slug:
        modules=sorted(p.stem for p in _tool_dir(Path(root)).glob("*.py")) if _tool_dir(Path(root)).is_dir() else []
        if slug not in modules:
            slug=next((m for m in modules if slug.startswith(m+"_") or slug.startswith(m+"-")),slug)
    if slug:args["slug"]=slug
    if tool=="sandbox.code.write" and not args.get("code"):
        for key in ("source_code","python_code","source","implementation","content","body"):
            if isinstance(args.get(key),str):args["code"]=args[key];break
    if tool=="sandbox.scenario.write":
        if args.get("tool_slug"):args["slug"]=str(args["tool_slug"])
        if not args.get("cases"):
            for key in ("test_cases","scenarios","tests","examples"):
                if args.get(key) is not None:args["cases"]=args[key];break
    if tool in ("sandbox.code.test","sandbox.custom.invoke") and not isinstance(args.get("input"),dict):
        for key in ("payload","input_data","tool_input","sample","arguments"):
            if isinstance(args.get(key),dict):args["input"]=args[key];break
    return args


def write_scenarios(root: Path, args: dict) -> dict:
    slug = _slug(args.get("slug"))
    cases = _normalize_cases(args.get("cases"))
    folder = _scenario_dir(Path(root))
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / (slug + ".json")
    if target.is_symlink():
        raise ValueError("scenario symlinks are forbidden")
    body = {"version": 1, "tool": slug, "cases": cases}
    raw = json.dumps(body, ensure_ascii=False, indent=2)
    if len(raw.encode("utf-8")) > 128_000:
        raise ValueError("scenario file exceeds 128KB")
    target.write_text(raw, encoding="utf-8")
    return {"ok": True, "candidate_only": True, "path": f"tests/scenarios/{slug}.json", "cases": len(cases)}


def _subset(expected, actual):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and _subset(v, actual[k]) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) >= len(expected) and all(_subset(v, actual[i]) for i, v in enumerate(expected))
    return expected == actual


def _load_public_cases(root: Path, slug: str):
    root=Path(root)
    target = _scenario_dir(root) / (slug + ".json")
    if target.is_file() and not target.is_symlink():
        if target.stat().st_size > 128_000:
            raise ValueError("scenario file exceeds 128KB")
        value = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("tool") != slug:
            raise ValueError("scenario manifest mismatch")
        return _normalize_cases(value.get("cases"))
    legacy=root/"pack"/"SCENARIOS.yaml"
    if legacy.is_symlink() or not legacy.is_file() or legacy.stat().st_size>128_000:return []
    value=yaml.safe_load(legacy.read_text(encoding="utf-8")) or {}
    rows=value.get("scenarios") or value.get("cases") or [] if isinstance(value,dict) else []
    selected=[]
    for item in rows if isinstance(rows,list) else []:
        if not isinstance(item,dict):continue
        data=item.get("input") or item.get("args") or item.get("payload") or {}
        if not isinstance(data,dict):data={}
        module=(item.get("tool_slug") or item.get("module_slug") or item.get("module") or item.get("tool_name") or data.get("tool_slug") or data.get("module") or data.get("slug"))
        if module in (None,"sandbox.custom.invoke") and item.get("tool")=="sandbox.custom.invoke":
            module=data.get("tool_name") or data.get("custom_tool") or data.get("module_name")
        if not module and item.get("tool") not in (None,"sandbox.custom.invoke"):
            module=item.get("tool")
        if module and str(module)!=slug:continue
        if not module and (Path(root)/"pack"/"custom_tools"/f"{slug}.py").is_file():continue
        converted=dict(item)
        converted["input"]=data
        if "expected" not in converted:
            for key in ("expect","expected_output","expected_result","assertions"):
                if key in item:converted["expected"]=item[key];break
        selected.append(converted)
    return _normalize_cases(selected) if selected else []


def run_scenarios(root: Path, slug: str, hidden: list | None = None, include_public_details=True) -> dict:
    slug = _slug(slug)
    source_dir = _tool_dir(Path(root))
    public_cases = _load_public_cases(Path(root), slug)
    hidden_cases = []
    for item in (hidden or []):
        if isinstance(item, dict) and item.get("tool") == slug:
            hidden_cases.extend(_normalize_cases([{"name": item.get("name"), "input": item.get("input"), "expected": item.get("expected")}]))
    if not public_cases and not hidden_cases:
        raise ValueError("at least one public or orchestrator scenario is required")
    results = []
    for case in public_cases:
        run = RUNNER.run_tool(source_dir, slug, case["input"], timeout=10)
        output = run["result"]
        passed = _subset(case["expected"], output)
        results.append({"name": case["name"], "visibility": "public", "passed": passed,
                        "expected": case["expected"] if include_public_details else None,
                        "actual": output if include_public_details else None})
    for case in hidden_cases:
        run = RUNNER.run_tool(source_dir, slug, case["input"], timeout=10)
        passed = _subset(case["expected"], run["result"])
        results.append({"name": case["name"], "visibility": "orchestrator_hidden", "passed": passed})
    return {"ok": all(x["passed"] for x in results), "tool": slug,
            "passed": sum(x["passed"] for x in results), "failed": sum(not x["passed"] for x in results),
            "public_cases": len(public_cases), "hidden_cases": len(hidden_cases), "cases": results}


def validate_candidate_tools(root: Path, hidden: list | None = None) -> dict:
    root = Path(root)
    try:
        files = _candidate_sources(root)
        tool_slugs = {p.stem for p in files}
        scenario_dir = _scenario_dir(root)
        scenario_slugs = {p.stem for p in scenario_dir.glob("*.json") if p.is_file() and not p.is_symlink()} if scenario_dir.exists() else set()
        if scenario_slugs - tool_slugs:
            return {"ok": False, "error": "scenario file references a missing custom tool"}
        suites = []
        for source in files:
            slug = source.stem
            public = _load_public_cases(root, slug)
            secret = [x for x in (hidden or []) if isinstance(x, dict) and x.get("tool") == slug]
            if not public and not secret:
                return {"ok": False, "error": f"custom tool {slug} has no verified scenario"}
            suite = run_scenarios(root, slug, hidden or [], include_public_details=False)
            suites.append(suite)
        return {"ok": bool(suites) and all(x["ok"] for x in suites), "suites": suites}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:1000]}


def test_code(root: Path, args: dict) -> dict:
    slug = _slug(args.get("slug"))
    payload = args.get("input") or {}
    run = RUNNER.run_tool(_tool_dir(Path(root)), slug, payload, timeout=int(args.get("timeout") or 10))
    return {"ok": True, "tool": slug, "result": run["result"], "isolation": run["isolation"],
            "stdout": run["stdout"], "stderr": run["stderr"]}


def _candidate_sources(root: Path):
    folder = _tool_dir(root)
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("candidate custom tool source directory required")
    files = sorted(folder.glob("*.py"))
    if not files or len(files) > RUNNER.MAX_SOURCE_FILES:
        raise ValueError("candidate requires 1..32 custom Python modules")
    for path in files:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_CODE:
            raise ValueError("custom tool must be a regular .py file <=256KB")
        _slug(path.stem)
    return files


def commit_candidate(root: Path, args: dict, meter: dict) -> dict:
    slug = _slug(args.get("slug"))
    agent_slug = str(meter.get("agent_slug") or "")
    base_pack = str(meter.get("candidate_base_pack_id") or "")
    if not agent_slug or not base_pack:
        raise ValueError("candidate context is missing")
    source_files = _candidate_sources(Path(root))
    tools_dir = _tool_dir(Path(root))
    scenario_dir = _scenario_dir(Path(root))
    if not (tools_dir / (slug + ".py")).is_file():
        raise ValueError("requested tool source is missing")
    suites = validate_candidate_tools(Path(root), meter.get("hidden_scenarios") or [])
    if not suites["ok"]:
        raise ValueError("custom tool scenario suite failed; candidate was not committed: " + json.dumps(suites, ensure_ascii=False)[:3000])
    suite = next(x for x in suites["suites"] if x["tool"] == slug)

    import agent_pack as AP
    base = AP.candidate_root(agent_slug, base_pack)
    with tempfile.TemporaryDirectory(prefix="fabra-candidate-preflight-") as tmp:
        draft = Path(tmp) / agent_slug
        shutil.copytree(base, draft, symlinks=False)
        pack_files = [(f"custom_tools/{p.name}", p.read_text(encoding="utf-8")) for p in source_files]
        scenario_files = []
        if scenario_dir.exists():
            for p in sorted(scenario_dir.glob("*.json")):
                if p.is_symlink() or not p.is_file():
                    raise ValueError("scenario symlink or non-file rejected")
                scenario_files.append((f"tests/scenarios/{p.name}", p.read_text(encoding="utf-8")))
        tools_path = draft / "TOOLS.yaml"
        tools_spec = yaml.safe_load(tools_path.read_text(encoding="utf-8")) if tools_path.is_file() else {}
        if not isinstance(tools_spec, dict):
            raise ValueError("candidate TOOLS.yaml must be an object")
        allow = tools_spec.get("allow") or []
        if not isinstance(allow, list) or any(not isinstance(x, str) for x in allow):
            raise ValueError("candidate allowlist must be an array")
        if "sandbox.custom.invoke" not in allow:
            allow.append("sandbox.custom.invoke")
        tools_spec["allow"] = allow
        tools_text = yaml.safe_dump(tools_spec, allow_unicode=True, sort_keys=False)
        for rel, text in pack_files + scenario_files:
            AP.write_file(agent_slug, rel, text, draft)
        AP.write_file(agent_slug, "TOOLS.yaml", tools_text, draft)
        validation = AP.validate_root(agent_slug, draft)
        if not validation.get("ok"):
            raise ValueError("candidate package validation failed: " + str(validation.get("errors") or validation.get("smoke"))[:1800])

    fork = AP.fork_candidate(agent_slug, base_pack, "sandbox-authored tool " + slug + " after scenario pass")
    candidate_id = str(fork.get("pack_id") or "")
    target = AP.candidate_root(agent_slug, candidate_id)
    for rel, text in pack_files + scenario_files:
        AP.write_file(agent_slug, rel, text, target)
    AP.write_file(agent_slug, "TOOLS.yaml", tools_text, target)
    final = AP.validate_root(agent_slug, target)
    if not final.get("ok"):
        raise ValueError("forked candidate failed final validation: " + str(final.get("errors") or final.get("smoke"))[:1800])
    return {"ok": True, "candidate_pack_id": candidate_id, "source_tools": [p.name for p in source_files],
            "scenario_suite": suite, "candidate_only": True, "production_touched": False}


def _materialize_artifacts(root: Path, slug: str, result: dict) -> list[dict]:
    entries = result.get("sandbox_artifacts")
    if entries is None:
        return []
    if not isinstance(entries, list) or not 1 <= len(entries) <= 5:
        raise ValueError("sandbox_artifacts must contain 1..5 files")
    decoded = []; total = 0; seen = set()
    allowed_mimes = {"image/png", "image/jpeg", "image/webp", "application/pdf", "application/zip", "text/plain", "application/octet-stream"}
    for entry in entries:
        if not isinstance(entry, dict): raise ValueError("sandbox artifact entry must be an object")
        filename = str(entry.get("filename") or "")
        if (not filename or Path(filename).name != filename or filename in (".", "..") or
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. ()-]{0,119}", filename) or filename in seen):
            raise ValueError("sandbox artifact filename is unsafe or duplicated")
        seen.add(filename)
        mime = str(entry.get("mime") or "application/octet-stream")
        if mime not in allowed_mimes: raise ValueError("sandbox artifact MIME type is not allowed")
        encoded = entry.get("content_base64")
        if not isinstance(encoded, str): raise ValueError("sandbox artifact requires content_base64")
        raw = base64.b64decode(encoded, validate=True)
        if not raw or len(raw) > 5_000_000: raise ValueError("sandbox artifact size must be 1..5MB")
        total += len(raw)
        if total > 10_000_000: raise ValueError("sandbox artifacts exceed 10MB total")
        decoded.append((filename, mime, raw))
    base = (Path(root) / "artifacts" / "generated" / "custom-tools" / _slug(slug)).resolve()
    sandbox_root = Path(root).resolve()
    if sandbox_root not in base.parents: raise ValueError("sandbox artifact path escaped iteration")
    base.mkdir(parents=True, exist_ok=True)
    published = []
    for filename, mime, raw in decoded:
        target = base / filename
        if target.is_symlink(): raise ValueError("sandbox artifact target cannot be a symlink")
        target.write_bytes(raw)
        published.append({"path":str(target.relative_to(sandbox_root)),"filename":filename,"mime":mime,
                           "size":len(raw),"sha256":hashlib.sha256(raw).hexdigest()})
    result.pop("sandbox_artifacts", None)
    prior = result.get("artifacts") if isinstance(result.get("artifacts"), list) else []
    result["artifacts"] = prior + published
    return published


def execute(root: Path, tool: str, args: dict, meter: dict) -> dict:
    root = Path(root)
    args = _normalized_args(tool, args if isinstance(args, dict) else {}, root)
    if tool == "sandbox.code.read":
        return read_code(Path(root), args)
    if tool == "sandbox.code.write":
        return write_code(Path(root), args)
    if tool == "sandbox.code.test":
        output = test_code(Path(root), args)
        output["artifacts"] = _materialize_artifacts(Path(root), _slug(args.get("slug")), output["result"])
        return output
    if tool == "sandbox.scenario.write":
        return write_scenarios(Path(root), args)
    if tool == "sandbox.scenario.run":
        return run_scenarios(Path(root), _slug(args.get("slug")), meter.get("hidden_scenarios") or [])
    if tool == "sandbox.candidate.commit":
        return commit_candidate(Path(root), args, meter)
    if tool == "sandbox.custom.invoke":
        slug = _slug(args.get("slug"))
        run = RUNNER.run_tool(_tool_dir(Path(root)), slug, args.get("input") or {}, timeout=int(args.get("timeout") or 10))
        artifacts = _materialize_artifacts(Path(root), slug, run["result"])
        return {"ok": True, "result": run["result"], "artifacts": artifacts, "isolation": run["isolation"]}
    raise ValueError("unknown sandbox lab tool")
