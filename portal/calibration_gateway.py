"""Fabra sandbox-native boundary for Hermes V4 calibration actions.

Role outputs never write to host or production paths. Generic file/code actions are
resolved inside the iteration candidate workspace; only validated forks become draft
Agent Packs, and candidate-authored Python executes in the isolated code runner.
"""
from __future__ import annotations
import time
import sandbox_backend as S
import sandbox_lab as LAB


def execute(root,tool,args,allowed,meter,pack_id,session_id,role='executor',permissions=None):
    began=time.monotonic()
    if tool not in allowed or tool not in S.SAFE_TOOLS:
        return {'ok':False,'error':'tool not granted to this candidate and sandbox','gateway':'sandbox-native',
                'tool':tool,'duration_ms':0}
    granted=set((permissions or {}).get(role) or [])
    required=LAB.TOOL_CAPABILITY.get(tool)
    if required and required not in granted:
        return {'ok':False,'error':'role permission denied: '+required,'gateway':'sandbox-native',
                'tool':tool,'role':role,'duration_ms':0}
    if tool not in LAB.META_TOOLS and 'sandbox.task.tools' not in granted:
        return {'ok':False,'error':'role permission denied: sandbox.task.tools','gateway':'sandbox-native',
                'tool':tool,'role':role,'duration_ms':0}
    try:
        result=S._execute_tool(root,tool,args,meter)
        if not isinstance(result,dict):raise ValueError('tool result must be an object')
    except Exception as exc:result={'ok':False,'error':str(exc)[:500]}
    result['gateway']='sandbox-native';result['tool']=tool
    result['duration_ms']=round((time.monotonic()-began)*1000)
    result['session_id']=session_id;result['pack_id']=pack_id
    return result
