"""Supported Startup wrapper; changes only the coordinator child environment.

--probe checks this exact wrapper without starting/claiming any work.
--probe --quotas additionally reads existing official quota sources, no model call.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

from pult_environment import child_environment, executable
from pult_participants import cli_command, load_json


def probe(quotas=False):
    import pult_usage
    commands={name:cli_command(name) for name in ('codex','cc','kimi','qwen','droid','gemini','antigravity')}
    result={'probe_only':True,'model_calls':0,'node':executable('node',dict(__import__('os').environ)), 'commands':commands}
    if quotas:
        result['quotas']={}
        for name,fn in [('codex',pult_usage.read_codex),('kimi',pult_usage.read_kimi),('factory',pult_usage.read_factory),('zai',pult_usage.read_zai),('workmate',pult_usage.read_workmate)]:
            try:
                result['quotas'][name]=fn()
            except Exception as exc:
                result['quotas'][name]={'status':'unavailable','error':str(exc) if isinstance(exc,pult_usage.SourceError) else type(exc).__name__}
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return 0


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=Path(__file__).with_name('.local')/'runner-orchestra.json')
    parser.add_argument('--probe',action='store_true')
    parser.add_argument('--quotas',action='store_true')
    parser.add_argument('--child-probe',action='store_true',help=argparse.SUPPRESS)
    args=parser.parse_args(argv)
    if args.child_probe:
        return probe(args.quotas)
    cfg=load_json(args.config)
    explicit=[cfg[k] for k in ('codex','reeves','python') if cfg.get(k)]
    explicit.extend(command for client in ('cc','kimi','qwen','droid','gemini','antigravity') if (command := cli_command(client)))
    codex=cli_command('codex')
    if codex: explicit.append(codex)
    env=child_environment(executables=explicit)
    if args.probe:
        command=[sys.executable,'-X','utf8',str(Path(__file__).resolve()),'--child-probe']+(['--quotas'] if args.quotas else [])
    else:
        if args.quotas:
            parser.error('--quotas requires --probe')
        command=[sys.executable,'-X','utf8',str(Path(__file__).with_name('pult_orchestra.py')),'--config',str(args.config.resolve()),'run']
    return subprocess.call(command,env=env,cwd=str(Path(__file__).resolve().parent))


if __name__=='__main__':
    raise SystemExit(main())
