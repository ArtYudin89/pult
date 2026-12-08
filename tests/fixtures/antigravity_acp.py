"""Scripted ACP v1 process, using the same pipes as agy. No network."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys


trace = Path(sys.argv[1])
session = 'fixture-session'
selection = {'mode': 'default', 'model': 'fixture-other', 'thought_level': 'high'}
choices = {'mode': ['default', 'plan'], 'model': ['fixture-other', 'gemini-4-neon'],
           'thought_level': ['high', 'low']}


def record(**data):
    with trace.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(data) + '\n')


def send(**data):
    print(json.dumps({'jsonrpc': '2.0', **data}), flush=True)


def options():
    return [{'type': 'select', 'id': key, 'category': key, 'currentValue': value,
             'options': [{'value': item} for item in choices[key]]} for key, value in selection.items()]


def update(kind, **data):
    send(method='session/update', params={'sessionId': session, 'update': {'sessionUpdate': kind, **data}})


def chunk(text):
    update('agent_message_chunk', content={'type': 'text', 'text': text})


def permission(method='session/request_permission', choice=True):
    options = [{'kind': 'allow_always', 'optionId': 'always'},
               {'kind': 'reject_once', 'optionId': 'deny'}]
    if choice:
        options.append({'kind': 'allow_once', 'optionId': 'once'})
    send(id=200, method=method, params={'sessionId': session, 'options': options})


pending = None
text = ''
for line in sys.stdin.buffer:
    request = json.loads(line)
    method, ident, params = request.get('method'), request.get('id'), request.get('params', {})
    record(method=method, params=params)
    if method == 'initialize':
        record(pult_config=Path(os.environ.get('PULT_CONFIG', '')).name,
               inherited=[key for key in ('PULT_TOKEN', 'PULT_URL', 'PULT_SESSION', 'ANTIGRAVITY_CONVERSATION_ID',
                                          'CODEX_THREAD_ID', 'CLAUDE_CODE_SESSION_ID') if key in os.environ])
        send(id=ident, result={'protocolVersion': 1})
    elif method == 'session/new':
        send(id=ident, result={'sessionId': session, 'configOptions': options()})
    elif method == 'session/set_config_option':
        selection[params['configId']] = params['value']
        send(id=ident, result={'configOptions': options()})
    elif method == 'session/prompt':
        pending = ident
        text = params['prompt'][0]['text']
        if 'HELD_PIPE_KILL_TEST' in text:
            subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'],
                             cwd=str(Path(sys.executable).parent), stdin=subprocess.DEVNULL, stdout=sys.stdout)
            chunk('Child holds stdout')
            os._exit(74)
        if 'KILL_TEST' in text:
            chunk('Before process exit')
            os._exit(73)
        if 'HOLD_TEST' in text:
            chunk('Waiting for cancel')
            continue
        if 'ESCAPE_PLAN_TEST' in text:
            update('config_option_update', configOptions=[{'id': 'mode', 'currentValue': 'auto'}])
            continue
        update('agent_thought_chunk', content={'type': 'text', 'text': 'hidden reasoning'})
        update('tool_call', status='in_progress')
        permission(choice='NO_ONCE_TEST' not in text)
    elif method == 'session/cancel':
        if 'IGNORE_CANCEL_TEST' in text:
            permission()
        elif pending is not None:
            send(id=pending, result={'stopReason': 'cancelled'})
            pending = None
    elif ident == 200:
        record(permission=request.get('result', {}).get('outcome'))
        if 'IGNORE_CANCEL_TEST' in text:
            continue
        match = re.search(r'с SHA-256 ([a-f0-9]{64})', text)
        if match:
            sha = '0' * 64 if 'STALE_SHA_TEST' in text else match[1]
            proof = json.dumps({'decision_sha': sha, 'ack': True, 'verdict': 'accept', 'text': 'Independent review'})
            chunk(proof if 'STALE_SHA_TEST' in text else 'Checked.\n```json\n' + proof + '\n```')
        else:
            chunk('Ответ ')
            chunk('ACP')
        send(id=pending, result={'stopReason': 'end_turn'})
        pending = None
