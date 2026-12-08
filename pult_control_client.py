"""Shared request shapes for CLI, peer, Telegram control, and the local Pult MCP."""

import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class ControlError(ValueError):
    def __init__(self, message, status=0):
        super().__init__(message)
        self.status = status


def configuration(default_path, *, environment=os.environ):
    path = Path(environment.get('PULT_CONFIG') or default_path)
    values = json.loads(path.read_text(encoding='utf-8-sig')) if path.is_file() else {}
    if not isinstance(values, dict):
        raise ControlError('Параметры Пульта должны быть JSON-объектом.')
    url = (environment.get('PULT_URL') or values.get('url') or '').rstrip('/')
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost', '::1')):
        raise ControlError('Нужен HTTPS адрес Пульта (HTTP только для локальной проверки).')
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ControlError('Нужен адрес Пульта без учётных данных, query и fragment.')
    token = environment.get('PULT_TOKEN')
    if not token and values.get('token_file'):
        token = (path.parent / values['token_file']).read_text(encoding='utf-8').strip()
    if not token:
        raise ControlError('Не настроен отдельный приватный ключ Пульта.')
    if not isinstance(token, str) or len(token) > 512 or any(ord(ch) < 33 or ord(ch) > 126 for ch in token):
        raise ControlError('Неверный формат приватного ключа Пульта.')
    return {'url': url, 'token': token}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(cfg, method, path, body=None, *, session='pult-control'):
    data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode('utf-8') if body is not None else None
    req = urllib.request.Request(cfg['url'] + path, data=data, method=method,
                                 headers={'Authorization': 'Bearer ' + cfg['token'],
                                          'Content-Type': 'application/json', 'Accept': 'application/json',
                                          'X-Pult-Session': session})
    parsed = urllib.parse.urlsplit(cfg['url'])
    handlers = [NoRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context())]
    if parsed.hostname in ('127.0.0.1', 'localhost', '::1'):
        handlers.append(urllib.request.ProxyHandler({}))
    try:
        with urllib.request.build_opener(*handlers).open(req, timeout=25) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        try:
            message = json.loads(error.read()).get('error', 'Ошибка Пульта')
        except (ValueError, UnicodeError, AttributeError):
            message = 'Ошибка Пульта'
        raise ControlError(f'HTTP {error.code}: {message}', error.code) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ControlError('Нет связи с Пультом. Выполнение не подтверждено.') from None


def positive(ident, field):
    if type(ident) is not int or ident < 1:
        raise ControlError('Нужен положительный номер ' + field + '.')
    return ident


def execute(send, operation):
    if not isinstance(operation, dict):
        raise ControlError('Операция должна быть JSON-объектом.')
    action = operation.get('action')
    if action in ('participants', 'limits', 'status'):
        path = {'participants': '/api/control/participants', 'limits': '/api/usage',
                'status': '/api/control-center'}[action]
        if action == 'status' and operation.get('handoff_id') is not None:
            path = '/api/control/handoffs/' + str(positive(operation['handoff_id'], 'handoff_id'))
        if action == 'status' and operation.get('leader_id') is not None:
            path = '/api/control/leader-changes/' + str(positive(operation['leader_id'], 'leader_id'))
        return send('GET', path)
    if action in ('delegate', 'handoff', 'leader'):
        body = {key: value for key, value in operation.items() if key != 'action'}
        if 'kind' in body and body['kind'] != action:
            raise ControlError('kind должен совпадать с выбранной командой.')
        body['kind'] = action
        return send('POST', '/api/control/handoffs', body)
    if action in ('accept', 'cancel'):
        ident = positive(operation.get('handoff_id'), 'handoff_id')
        body = {'sha256': operation.get('sha256')} if action == 'accept' else {}
        return send('POST', f'/api/control/handoffs/{ident}/{action}', body)
    if action == 'accept_leader':
        ident = positive(operation.get('leader_id'), 'leader_id')
        return send('POST', f'/api/control/leader-changes/{ident}', {'sha256': operation.get('sha256')})
    if action == 'start':
        task = operation.get('task')
        if not isinstance(task, str) or not task or '/' in task or '\\' in task:
            raise ControlError('Нужен ключ карточки task.')
        path = '/api/control-center/task/' + urllib.parse.quote(task, safe='')
    elif action in ('continue', 'message', 'checkpoint', 'stop', 'pause', 'resume'):
        run = positive(operation.get('run'), 'run')
        path = '/api/control-center/run/' + str(run)
    else:
        raise ControlError('Неизвестное действие управления.')
    fields = ('action', 'message', 'text', 'executor', 'model', 'effort', 'minutes', 'budget',
              'version', 'host_class', 'workload')
    body = {key: operation[key] for key in fields if key in operation}
    if action == 'message' and 'text' not in body:
        body['text'] = body.get('message', '')
    return send('POST', path, body)
