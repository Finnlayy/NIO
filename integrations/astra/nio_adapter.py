#!/usr/bin/env python3
"""Restricted adapter to the *existing* NIO/NEU orchestrator CLI.

No duplicate agent orchestration, no direct Limb invocation, no live trading.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

READ_ONLY = frozenset({'sys.ping','sys.echo','toolbox.ping','toolbox.describe','toolbox.search','trading.ping','trading.status','trading.lake_summary','speech.ping','vault.ping','vault.search'})


def registry(root: Path) -> tuple[dict,dict]:
    o=json.loads((root/'protocol'/'operations.json').read_text(encoding='utf-8'))['operations']
    limbs=json.loads((root/'limbs'/'registry.json').read_text(encoding='utf-8'))['limbs']
    return o,limbs


def allowed(root: Path) -> dict:
    operations, limbs=registry(root)
    return {name:spec for name,spec in operations.items() if name in READ_ONLY and
            spec.get('risk') in ('none','read') and spec.get('requires_elevation') == 'none' and
            any(limbs.get(limb,{}).get('status')=='active' and name in limbs[limb].get('operations',[]) for limb in spec.get('implemented_by',[]))}


def run(root: Path, op: str, params: dict, goal: str, timeout: int=30) -> dict:
    if op not in allowed(root):
        raise ValueError(f'Operation {op!r} is not approved and active; fail closed')
    if not isinstance(params,dict) or not isinstance(goal,str) or not goal.strip():
        raise ValueError('Params must be an object and goal must be nonempty')
    # NIO owns the intent IDs, timers, permission checks, job persistence and dispatch.
    cmd=[sys.executable,'-m','orchestrator','job','run','--goal',goal,'--op',op,'--params',json.dumps(params,ensure_ascii=False)]
    proc=subprocess.run(cmd,cwd=root, text=True,capture_output=True,timeout=timeout,check=False,
                        env={**os.environ,'PYTHONUNBUFFERED':'1'})
    return {'operation':op,'exit_code':proc.returncode,'stdout':proc.stdout[-16000:],'stderr':proc.stderr[-4000:],
            'success':proc.returncode==0}


def main() -> int:
    parser=argparse.ArgumentParser(description='Safe ASTRA adapter for NIO orchestrator')
    parser.add_argument('--nio-root',type=Path,default=Path(os.environ.get('NIO_ROOT','.')))
    sub=parser.add_subparsers(dest='command',required=True)
    sub.add_parser('list')
    call=sub.add_parser('run')
    call.add_argument('--op',required=True)
    call.add_argument('--goal',required=True)
    call.add_argument('--params',default='{}')
    args=parser.parse_args()
    root=args.nio_root.resolve()
    try:
        if args.command=='list':
            print(json.dumps({'active_safe_operations':list(allowed(root))},indent=2))
        else:
            result=run(root,args.op,json.loads(args.params),args.goal)
            print(json.dumps(result,ensure_ascii=False,indent=2))
            return 0 if result['success'] else 1
    except (OSError,ValueError,json.JSONDecodeError,subprocess.TimeoutExpired) as exc:
        print(json.dumps({'error':str(exc),'success':False}),file=sys.stderr)
        return 2
    return 0

if __name__=='__main__':
    raise SystemExit(main())
