"""Versioned continuation material and the Pult transfer transaction."""

import hashlib
import json
import math
import re
import subprocess
import time
from pathlib import Path, PurePosixPath


PROTOCOL = 1
MAX_PACKAGE = 256 * 1024
PROOF_TTL = 90
HASH = re.compile(r"[0-9a-f]{64}")
REVISION = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
OPERATION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,95}")
PRIVATE_PART = re.compile(
    r"(?i)^(?:\.(?:env.*|git|ssh|aws|local|claude|codex|orchestra)|"
    r"credentials?.*|secrets?.*|tokens?.*|id_[^.]+|.*\.(?:pem|key|pfx|p12|kdbx))$"
)
PRIVATE_TEXT = re.compile(
    r"(?i)-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:\bBearer\s+|\bsk-|\bgh[pousr]_)[A-Za-z0-9_./~-]{16,}|"
    r"\b\d{8,12}:[A-Za-z0-9_-]{30,}|\b(?:password|api[_-]?key|token)\s*[:=]\s*\S{12,}"
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS run_handoffs(
  id INTEGER PRIMARY KEY, requested_by TEXT NOT NULL, requested_via TEXT NOT NULL,
  operation_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
  from_run INTEGER NOT NULL REFERENCES runs(id), to_run INTEGER REFERENCES runs(id),
  source_task INTEGER NOT NULL, target_task INTEGER NOT NULL, project TEXT NOT NULL,
  to_executor TEXT NOT NULL, to_host TEXT NOT NULL, kind TEXT NOT NULL,
  status TEXT NOT NULL, details TEXT NOT NULL, ready TEXT,
  UNIQUE(requested_by, operation_id));
CREATE INDEX IF NOT EXISTS run_handoffs_source ON run_handoffs(from_run, status);
CREATE INDEX IF NOT EXISTS run_handoffs_target ON run_handoffs(to_executor, to_host, status);
CREATE INDEX IF NOT EXISTS run_handoffs_result ON run_handoffs(to_run);
CREATE TABLE IF NOT EXISTS run_writer_releases(
  run_id INTEGER PRIMARY KEY REFERENCES runs(id), details TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS run_leader_changes(
  id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id),
  operation_id TEXT NOT NULL, requested_by TEXT NOT NULL, requested_via TEXT NOT NULL,
  to_executor TEXT NOT NULL, status TEXT NOT NULL, details TEXT NOT NULL,
  UNIQUE(requested_by, operation_id));
CREATE INDEX IF NOT EXISTS run_leader_changes_pending ON run_leader_changes(run_id,status);
"""

PACKAGE_REQUIRED = {
    'schema_version', 'source_run', 'project', 'revision', 'assignment',
    'original_request', 'clarifications', 'excluded', 'progress', 'decision',
    'objections', 'acks', 'checks', 'paths', 'open_questions', 'next_action',
}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True, allow_nan=False)


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def is_hash(value, pattern=HASH):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def whole(value):
    return type(value) is int and value > 0


def numeric(value):
    return type(value) in (float, int) and math.isfinite(value)


def read_package(raw):
    if not 0 < len(raw) <= MAX_PACKAGE:
        raise ValueError('Недопустимый размер пакета продолжения.')

    def unique_pairs(pairs):
        values = dict(pairs)
        if len(pairs) != len(values):
            raise ValueError('Поля пакета не должны повторяться.')
        return values

    try:
        data = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_pairs)
        if not isinstance(data, dict) or set(data) != PACKAGE_REQUIRED:
            raise ValueError('Нужен пакет продолжения схемы 1 с полным составом полей.')
        if type(data['schema_version']) is not int or data['schema_version'] != PROTOCOL:
            raise ValueError('Неизвестная схема пакета продолжения.')
        if not whole(data['source_run']) or not is_hash(data['revision'], REVISION):
            raise ValueError('Пакет требует номер исходной заявки и полную Git-ревизию.')
        for field in ('project', 'assignment', 'original_request', 'progress', 'next_action'):
            if not isinstance(data[field], str) or not data[field].strip() or len(data[field]) > 16000:
                raise ValueError('Неверное поле пакета: ' + field)
        for field in ('clarifications', 'excluded', 'objections', 'acks', 'checks', 'open_questions'):
            if not isinstance(data[field], list) or len(data[field]) > 100 or any(
                    not isinstance(value, str) or len(value) > 4000 for value in data[field]):
                raise ValueError('Неверный список пакета: ' + field)
        decision = data['decision']
        if decision is not None and (not isinstance(decision, dict) or set(decision) != {'version', 'sha256', 'text'} or
                not isinstance(decision['version'], str) or not decision['version'].strip() or
                not isinstance(decision['text'], str) or not decision['text'].strip() or
                not is_hash(decision['sha256']) or sha256(decision['text'].encode('utf-8')) != decision['sha256']):
            raise ValueError('Решение требует неизменяемую версию, текст и совпадающий SHA-256.')
        if not isinstance(data['paths'], list) or len(data['paths']) > 250:
            raise ValueError('Неверный список путей пакета.')
        seen = set()
        for item in data['paths']:
            if (not isinstance(item, dict) or set(item) != {'path', 'sha256', 'changed'} or
                    type(item['changed']) is not bool or
                    (item['sha256'] is not None and not is_hash(item['sha256']))):
                raise ValueError('Пути требуют относительный путь, SHA-256 и признак локальной правки.')
            name = item['path']
            if (not isinstance(name, str) or len(name) > 240 or '\\' in name or ':' in name or
                    any(ord(c) < 32 for c in name) or not name or
                    any(p in ('', '.', '..') or PRIVATE_PART.fullmatch(p) for p in name.split('/')) or
                    name.casefold() in seen or (item['sha256'] is None and not item['changed'])):
                raise ValueError('Недопустимый или приватный путь в пакете.')
            seen.add(name.casefold())
        if PRIVATE_TEXT.search(canonical(data)):
            raise ValueError('В пакете найдено возможное значение секрета; удалите его перед передачей.')
    except (UnicodeError, RecursionError) as exc:
        raise ValueError('Пакет должен быть UTF-8 JSON.') from exc
    return data


def verify_workspace(root, package):
    root = Path(root).resolve(strict=True)

    def git(*args):
        output = subprocess.run(
            ['git', '-C', str(root), *args], check=False, capture_output=True, timeout=20,
        )
        if output.returncode:
            raise ValueError('Не подтверждена Git-ревизия на принимающем хосте.')
        return output.stdout

    top = git('rev-parse', '--show-toplevel').decode('utf-8').strip()
    if (Path(top).resolve() != root or
            git('rev-parse', '--verify', 'HEAD').decode('ascii').strip() != package['revision']):
        raise ValueError('Папка и ревизия принимающего проекта не совпадают с пакетом.')
    for item in package['paths']:
        rel = PurePosixPath(item['path'])
        path = root.joinpath(*rel.parts)
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or resolved != path:
            raise ValueError('Путь выходит из рабочей папки или перенаправлен: ' + item['path'])
        if item['sha256'] is None:
            if path.exists():
                raise ValueError('Ожидалось отсутствие файла: ' + item['path'])
            continue
        if not path.is_file():
            raise ValueError('Нет требуемого файла: ' + item['path'])
        with path.open('rb') as stream:
            checksum = hashlib.sha256()
            for block in iter(lambda: stream.read(65536), b''):
                checksum.update(block)
            if checksum.hexdigest() != item['sha256']:
                raise ValueError('Неверный SHA-256 рабочего файла: ' + item['path'])
    return root


class Transfers:
    def __init__(self, db, api_error, active_states, timestamp, *, budget_callback=None):
        self.db = db
        self.error = api_error
        self.active_states = active_states
        self.timestamp = timestamp
        self.budget_callback = budget_callback

    def enabled(self):
        if not self.db.handoffs_enabled:
            raise self.error(404, 'Передачи Pult выключены.')

    def task(self, c, ident):
        task = c.execute('SELECT * FROM tasks WHERE id=?', (ident,)).fetchone()
        if not task:
            raise self.error(404, 'Карточка передачи больше недоступна.')
        return task

    def actor(self, c, ident):
        row = c.execute('SELECT * FROM actors WHERE id=? AND active=1', (ident,)).fetchone()
        if not row:
            raise self.error(403, 'Участник передачи недоступен.')
        return dict(row, owner=row['owner_id'])

    def principal(self, c, caller, source, target, kind):
        for task in (source, target):
            self.db._need_edit(c, self.db.access(c, caller['id']), task['project_id'], task['key'])
        principal = self.db._control_identity(c, caller, handoff_scope=True)
        for task in (source, target):
            self.db._need_edit(c, self.db.access(c, principal['id']), task['project_id'], task['key'])
        if caller['kind'] == 'model':
            row = c.execute('SELECT v FROM meta WHERE k=?', ('control-delegate:' + caller['id'],)).fetchone()
            scopes = json.loads(row['v']).get('handoffs', {})
            if kind not in scopes.get(source['key'], ()) or (
                    kind == 'delegate' and kind not in scopes.get(target['key'], ())):
                raise self.error(403, 'Для операции не выдано делегирование по этой карточке.')
        return principal

    def participants(self, c, source, receiver_id, requester, project, *, same_executor=False):
        origin = self.actor(c, source['executor'])
        receiver = self.actor(c, receiver_id)
        if (source['requested_by'] != requester['id'] or origin['owner_id'] != requester['id'] or
                receiver['owner_id'] != requester['id'] or origin['kind'] != 'model' or
                receiver['kind'] != 'model' or (not same_executor and origin['id'] == receiver_id)):
            raise self.error(403, 'Передачу делает исходный заказчик между своими разными моделями.')
        for item in (origin, receiver):
            if self.db.access(c, item['id']).get(project, 0) < 2:
                raise self.error(403, 'У исполнителя нет права править проект передачи.')

    def check_reserved(self, c, task_id, active_run=None):
        pending = c.execute(
            "SELECT h.id FROM run_handoffs h LEFT JOIN runs r ON r.id=h.to_run "
            "WHERE (h.source_task=? OR h.target_task=?) AND "
            "(h.status IN ('waiting_release','waiting_accept') OR "
            " (h.status='accepted' AND r.status IN ('queued','started','working','blocked'))) "
            "AND (? IS NULL OR COALESCE(h.to_run,0) != ?) LIMIT 1",
            (task_id, task_id, active_run, active_run),
        ).fetchone()
        if pending:
            raise self.error(409, 'Для этой карточки уже действует передача.')

    def source_release(self, c, source):
        row = c.execute('SELECT details FROM run_writer_releases WHERE run_id=?', (source['id'],)).fetchone()
        return json.loads(row['details']) if row else None

    def request(self, caller, body, read_blob):
        self.enabled()
        allowed = {
            'kind', 'operation_id', 'from_run', 'to_executor', 'to_host', 'task_version',
            'target_task', 'target_version', 'file_id', 'sha256', 'reason',
            'target_profile',
        }
        if not isinstance(body, dict) or set(body) - allowed:
            raise self.error(400, 'Неизвестные параметры передачи.')
        kind = body.get('kind')
        if kind not in ('handoff', 'delegate'):
            raise self.error(400, 'Укажите handoff или delegate.')
        profile = body.get('target_profile')
        if profile is not None and (
                kind != 'handoff' or not isinstance(profile, dict)
                or set(profile) != {'participant_id', 'provider', 'model', 'effort'}
                or not all(isinstance(profile[key], str) and re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', profile[key])
                           for key in ('participant_id', 'provider'))
                or not isinstance(profile['model'], str)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/:-]{0,159}', profile['model'])
                or profile['effort'] not in ('', 'low', 'medium', 'high', 'xhigh', 'max')):
            raise self.error(400, 'Неверный закреплённый профиль получателя.')
        operation = body.get('operation_id')
        if not is_hash(operation, OPERATION) or not all(whole(body.get(k)) for k in (
                'from_run', 'task_version', 'file_id')) or not is_hash(body.get('sha256')):
            raise self.error(400, 'Нужны operation_id, from_run, task_version, file_id и sha256.')
        for key, maximum in (('to_executor', 100), ('to_host', 80), ('reason', 500)):
            val = body.get(key)
            if not isinstance(val, str) or not val.strip() or len(val) > maximum:
                raise self.error(400, 'Неверный параметр передачи: ' + key)
        if kind == 'delegate':
            if not isinstance(body.get('target_task'), str) or not whole(body.get('target_version')):
                raise self.error(400, 'Укажите существующую карточку подзадачи и её версию.')
        elif {'target_task', 'target_version'} & body.keys():
            raise self.error(400, 'При handoff передаётся исходная карточка.')
        digest = sha256(canonical(body).encode('utf-8'))
        with self.db.tx() as c:
            run = self.db._orchestra_run(c, caller, body['from_run'], write=True)
            source = self.task(c, run['task_id'])
            target = self.db.task_row(c, body['target_task']) if kind == 'delegate' else source
            principal = self.principal(c, caller, source, target, kind)
            self.participants(c, run, body['to_executor'], principal, source['project_id'])
            previous = c.execute('SELECT * FROM run_handoffs WHERE requested_by=? AND operation_id=?',
                                 (principal['id'], operation)).fetchone()
            if previous:
                if digest != previous['fingerprint']:
                    raise self.error(409, 'Эта operation_id уже использована для другой передачи.')
                return self.out(c, previous)
            if c.execute('SELECT 1 FROM run_leader_changes WHERE requested_by=? AND operation_id=?',
                         (principal['id'], operation)).fetchone():
                raise self.error(409, 'Эта operation_id использована для смены ведущего.')
            if target['project_id'] != source['project_id'] or (kind == 'delegate' and target['id'] == source['id']):
                raise self.error(403, 'Для подзадачи нужна отдельная карточка того же проекта.')
            if source['version'] != body['task_version'] or (
                    kind == 'delegate' and target['version'] != body['target_version']):
                raise self.error(409, 'Версия карточки изменилась; обновите материалы передачи.')
            busy = self.db._active_run(c, source['id'])
            if ((busy and busy['id'] != run['id']) or source['holder'] != run['executor'] or
                    (not busy and not self.source_release(c, run)) or
                    (target['id'] != source['id'] and self.db._active_run(c, target['id']))):
                raise self.error(409, 'Заявка уже сменилась или подзадача занята.')
            self.check_reserved(c, source['id'], run['id'])
            self.check_reserved(c, target['id'], run['id'])
            info = self.db.runner_info(c, run['executor']) or {}
            if run['status'] in self.active_states and run['status'] != 'queued' and info.get('handoff_protocol') != PROTOCOL:
                raise self.error(409, 'Исходный runner ещё не подтверждает освобождение области.')
            file = self.db._file_row(c, caller, body['file_id'])
            if file['task_id'] != source['id'] or file['sha'] != body['sha256']:
                raise self.error(409, 'Вложение или его SHA-256 не соответствуют исходной карточке.')
            try:
                raw = read_blob(file)
                if file['size'] != len(raw) or sha256(raw) != file['sha']:
                    raise ValueError('Фактический размер или SHA-256 вложения не совпал.')
                package = read_package(raw)
                parent = self.material_for_run(c, run['id'])
                original_sha = parent['original_sha256'] if parent else sha256(run['message'].encode('utf-8'))
                if package['source_run'] != run['id'] or package['project'] != source['project_id'] or (
                        sha256(package['original_request'].encode('utf-8')) != original_sha):
                    raise ValueError('Пакет не соответствует исходной заявке и поручению.')
            except (ValueError, OSError) as exc:
                raise self.error(409, 'Пакет передачи не подтверждён: ' + str(exc)) from None
            details = {
                'task': source['key'], 'target_task': target['key'], 'task_version': source['version'],
                'target_version': target['version'], 'file_id': file['id'], 'size': file['size'],
                'sha256': file['sha'], 'revision': package['revision'], 'reason': body['reason'],
                'decision': ({k: package['decision'][k] for k in ('version', 'sha256')}
                             if package['decision'] else None),
                'assignment': package['assignment'][:4000],
                'original_sha256': sha256(package['original_request'].encode('utf-8')),
                'created_at': self.timestamp(),
            }
            if profile is not None:
                details['target_profile'] = profile
                details['target_ceiling'] = run['ceiling']
            if run['status'] == 'queued':
                stamp = self.timestamp()
                c.execute("UPDATE runs SET status='cancelled',updated_at=?,finished_at=?,reason=? WHERE id=?",
                          (stamp, stamp, 'Отменена до запуска для передачи', run['id']))
                self.record_release(c, run, {'safe': True, 'spent': 0, 'started': False})
            released = self.source_release(c, run)
            status = 'waiting_accept' if released and not released.get('started') else 'waiting_release'
            if not released:
                c.execute('UPDATE runs SET stop_requested=1, updated_at=? WHERE id=?', (self.timestamp(), run['id']))
            cur = c.execute(
                'INSERT INTO run_handoffs(requested_by,requested_via,operation_id,fingerprint,from_run,'
                'source_task,target_task,project,to_executor,to_host,kind,status,details) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (principal['id'], caller['id'], operation, digest, run['id'], source['id'], target['id'],
                 source['project_id'], body['to_executor'], body['to_host'], kind, status, canonical(details)),
            )
            self.db._journal(c, caller, caller.get('via'), 'run', task=source, text=body['reason'],
                             changes=[f'Запрошена передача #{cur.lastrowid}: {kind} → {body["to_executor"]}'])
            self.db.bump(c)
            return self.out(c, self.row(c, cur.lastrowid))

    def row(self, c, ident):
        if not str(ident).isdigit():
            raise self.error(404, 'Нет такой передачи.')
        row = c.execute('SELECT * FROM run_handoffs WHERE id=?', (int(ident),)).fetchone()
        if not row:
            raise self.error(404, 'Нет такой передачи.')
        return row

    def out(self, c, row):
        details = json.loads(row['details'])
        result = {key: row[key] for key in ('id', 'kind', 'status', 'operation_id', 'from_run',
                                            'to_run', 'project', 'to_executor', 'to_host', 'requested_by')}
        result.update({k: v for k, v in details.items() if k != 'assignment'})
        result['resume_of'] = row['from_run'] if row['kind'] == 'handoff' else None
        release = self.source_release(c, self.db._run_row(c, row['from_run']))
        proof = json.loads(row['ready']) if row['ready'] else None
        if row['status'] == 'waiting_release':
            result['waiting_reason'] = (details.get('source_error') or
                ('Ожидается сверка пакета на исходном хосте после остановки.' if release else
                 'Ожидается подтверждение остановки исходного писателя.'))
        elif row['status'] == 'waiting_accept' and (not release or release.get('spent') is None):
            result['waiting_reason'] = 'Ожидается подтверждённый остаток исходного бюджета.'
        elif row['status'] == 'waiting_accept':
            if proof and time.time() - proof['at'] < PROOF_TTL:
                result['waiting_reason'] = proof.get('error') or 'Ожидается собственное принятие получателем.'
            else:
                result['waiting_reason'] = 'Ожидается проверка материалов и ревизии принимающим runner.'
        return result

    def list(self, c, caller):
        if not self.db.handoffs_enabled:
            return []
        access = self.db.access(c, caller['id'])
        return [self.out(c, r) for r in c.execute('SELECT * FROM run_handoffs ORDER BY id DESC').fetchall()
                if access.get(r['project']) and self.same_project(c, r)][:100]

    def same_project(self, c, row):
        return all(c.execute('SELECT 1 FROM tasks WHERE id=? AND project_id=?', (row[k], row['project'])).fetchone()
                   for k in ('source_task', 'target_task'))

    def view(self, c, caller, ident):
        self.enabled()
        row = self.row(c, ident)
        if not self.db.access(c, caller['id']).get(row['project']) or not self.same_project(c, row):
            raise self.error(404, 'Нет такой передачи.')
        return row

    def get(self, caller, ident):
        with self.db.lock:
            c = self.db.conn
            return self.out(c, self.view(c, caller, ident))

    def offers(self, c, caller, host):
        if not self.db.handoffs_enabled:
            return []
        return [self.out(c, r) for r in c.execute(
            "SELECT * FROM run_handoffs WHERE to_executor=? AND to_host=? AND status='waiting_accept' ORDER BY id LIMIT 10",
            (caller['id'], host),
        ).fetchall() if self.db.access(c, caller['id']).get(r['project'], 0) >= 2 and self.same_project(c, r)]

    def source_offers(self, c, caller, host):
        if not self.db.handoffs_enabled:
            return []
        access = self.db.access(c, caller['id'])
        return [dict(self.out(c, r), source_workspace=r['folder']) for r in c.execute(
            "SELECT h.*,r.folder FROM run_handoffs h JOIN runs r ON r.id=h.from_run "
            "JOIN run_writer_releases p ON r.id=p.run_id WHERE r.executor=? AND h.status='waiting_release' "
            "AND json_extract(p.details,'$.host')=? ORDER BY h.id LIMIT 10", (caller['id'], host),
        ).fetchall() if access.get(r['project'], 0) >= 2 and self.same_project(c, r)]

    def record_release(self, c, run, proof):
        if not isinstance(proof, dict) or proof.get('safe') is not True:
            raise self.error(400, 'Требуется подтверждение runner об остановке всех писателей.')
        spent = proof.get('spent')
        if spent is not None and (not numeric(spent) or spent < 0):
            raise self.error(400, 'Недопустимый измеренный расход.')
        deadline = proof.get('deadline')
        if deadline is not None and not numeric(deadline):
            raise self.error(400, 'Недопустимый срок передачи.')
        if run['started_at'] and deadline is None and proof.get('no_deadline') is not True:
            raise self.error(400, 'Нет сохранённого срока исходной заявки.')
        record = {'safe': True, 'spent': spent, 'deadline': deadline, 'no_deadline': proof.get('no_deadline') is True,
                  'at': self.timestamp(), 'started': bool(run['started_at']), 'host': proof.get('host'),
                  'decision_sha': proof.get('decision_sha')}
        c.execute('INSERT OR IGNORE INTO run_writer_releases VALUES(?,?)', (run['id'], canonical(record)))

    def source_ready(self, caller, ident, proof):
        with self.db.tx() as c:
            row = self.view(c, caller, ident)
            run = self.db._run_row(c, row['from_run'])
            release = self.source_release(c, run)
            if caller['kind'] != 'model' or caller['id'] != run['executor']:
                raise self.error(403, 'Исходные материалы проверяет runner исходного исполнителя.')
            self.db._need_edit(c, self.db.access(c, caller['id']), row['project'], json.loads(row['details'])['task'])
            info = self.db.runner_info(c, caller['id']) or {}
            if (not release or release['host'] != proof.get('host') or not info.get('online') or
                    info.get('handoff_protocol') != PROTOCOL or info.get('host') != release['host']):
                raise self.error(409, 'Ожидается исходный runner на хосте, освободившем рабочую область.')
            if row['status'] != 'waiting_release':
                return self.out(c, row)
            details = json.loads(row['details'])
            error = proof.get('error')
            if error and (not isinstance(error, str) or len(error) > 300 or PRIVATE_TEXT.search(error)):
                raise self.error(400, 'Недопустимое описание ошибки исходного runner.')
            if (proof.get('sha256') != details['sha256'] or proof.get('revision') != details['revision'] or
                    (details.get('decision') or {}).get('sha256') != release.get('decision_sha')):
                error = 'Исходное решение или SHA материалов не совпали с пакетом.'
            if not error:
                details['source_verified_at'] = self.timestamp()
            details['source_error'] = error
            new_state = 'waiting_release' if error else 'waiting_accept'
            c.execute('UPDATE run_handoffs SET details=?,status=? WHERE id=?',
                      (canonical(details), new_state, row['id']))
            self.db.bump(c)
            return self.out(c, self.row(c, row['id']))

    def ready(self, caller, ident, proof):
        with self.db.tx() as c:
            row = self.view(c, caller, ident)
            if caller['kind'] != 'model' or caller['id'] != row['to_executor']:
                raise self.error(403, 'Материалы проверяет только runner получателя.')
            self.db._need_edit(c, self.db.access(c, caller['id']), row['project'], json.loads(row['details'])['task'])
            runner = self.db.runner_info(c, caller['id']) or {}
            if (runner.get('host') != row['to_host'] or not runner.get('online') or
                    runner.get('handoff_protocol') != PROTOCOL or not isinstance(proof, dict) or
                    proof.get('host') != row['to_host']):
                raise self.error(409, 'Runner получателя не подтверждён на выбранном хосте.')
            if row['status'] != 'waiting_accept':
                return self.out(c, row)
            error = proof.get('error')
            details = json.loads(row['details'])
            if error:
                if not isinstance(error, str) or len(error) > 300 or PRIVATE_TEXT.search(error):
                    raise self.error(400, 'Недопустимое описание ошибки принимающего runner.')
            elif proof.get('sha256') != details['sha256'] or proof.get('revision') != details['revision']:
                raise self.error(409, 'SHA или ревизия принимающего runner не соответствуют передаче.')
            if not error and details.get('target_profile') is not None and (
                    runner.get('engine') != 'orchestra' or proof.get('target_profile') != details['target_profile']
                    or proof.get('quota_ready') is not True or proof.get('quota_ceiling') != details['target_ceiling']):
                raise self.error(409, 'Принимающий runner должен подтвердить закреплённый профиль и квоту.')
            c.execute('UPDATE run_handoffs SET ready=? WHERE id=?',
                      (canonical({'at': time.time(), 'error': error, 'quota_ready': proof.get('quota_ready') is True,
                                  'quota_ceiling': proof.get('quota_ceiling'),
                                  'target_profile': proof.get('target_profile') if not error else None}), row['id']))
            return self.out(c, self.row(c, row['id']))

    def revalidate(self, c, row):
        details = json.loads(row['details'])
        source = self.task(c, row['source_task'])
        target = self.task(c, row['target_task'])
        requester = self.actor(c, row['requested_via'])
        principal = self.principal(c, requester, source, target, row['kind'])
        run = self.db._run_row(c, row['from_run'])
        self.participants(c, run, row['to_executor'], principal, row['project'])
        if not self.same_project(c, row):
            raise self.error(409, 'Карточка сменила проект.')
        file = self.db._file_row(c, requester, details['file_id'])
        if file['task_id'] != source['id'] or file['sha'] != details['sha256']:
            raise self.error(409, 'Изменилось вложение передачи.')
        return source, target, requester, principal, run, details

    def accept(self, caller, ident, body):
        with self.db.tx() as c:
            row = self.view(c, caller, ident)
            if caller['kind'] != 'model' or caller['id'] != row['to_executor']:
                raise self.error(403, 'Роль подтверждает сам получатель своим ключом.')
            source, target, requester, principal, run, details = self.revalidate(c, row)
            if not isinstance(body, dict) or body.get('sha256') != details['sha256']:
                raise self.error(409, 'Подтвердите точный SHA-256 пакета.')
            if row['status'] == 'accepted':
                return self.out(c, row)
            if row['status'] != 'waiting_accept':
                raise self.error(409, 'Освобождение ещё не подтверждено или передача отменена.')
            proof = json.loads(row['ready']) if row['ready'] else {}
            info = self.db.runner_info(c, caller['id']) or {}
            if (proof.get('error') or time.time() - proof.get('at', 0) >= PROOF_TTL or not info.get('online') or
                    info.get('host') != row['to_host'] or info.get('handoff_protocol') != PROTOCOL):
                raise self.error(409, 'Нет свежего подтверждения файлов и ревизии принимающего runner.')
            profile = details.get('target_profile') or {}
            if profile and (info.get('engine') != 'orchestra' or proof.get('target_profile') != profile
                            or proof.get('quota_ready') is not True or proof.get('quota_ceiling') != run['ceiling']):
                raise self.error(409, 'Закреплённый профиль или квота получателя больше не подтверждены.')
            if source['version'] != details['task_version'] or target['version'] != details['target_version']:
                raise self.error(409, 'Карточка изменилась; примите новый пакет с актуальными версиями.')
            if self.db._active_run(c, source['id']) or self.db._active_run(c, target['id']):
                raise self.error(409, 'Рабочая область ещё занята.')
            release = self.source_release(c, run)
            if not release or release['spent'] is None or run['budget'] is None or run['minutes'] is None:
                raise self.error(409, 'Остаток исходного бюджета или срока не подтверждён.')
            remaining = run['budget'] - release['spent']
            seconds = release['deadline'] - time.time() if release['deadline'] else run['minutes'] * 60
            if remaining <= 0 or seconds <= 0:
                raise self.error(409, 'Исходный бюджет или срок исчерпан.')
            if self.budget_callback:
                self.budget_callback(c, 'before_accept', dict(row), run, release, None)
            patch = {'holder': caller['id'], 'status': 'doing'}
            self.db._update_in_tx(c, principal, target, patch,
                                  extra=[f'Передача #{row["id"]} подтверждена получателем'])
            executor = self.actor(c, caller['id'])
            new = self.db._insert_run(
                c, target, executor, principal, profile.get('model', ''), profile.get('effort', ''), details['assignment'],
                {'budget': remaining, 'minutes': max(1, math.ceil(seconds / 60))}, run['ceiling'],
            )
            if row['kind'] == 'handoff':
                c.execute('UPDATE runs SET resume_of=? WHERE id=?', (run['id'], new['id']))
            details.update(accepted_at=self.timestamp(), accepted_by=caller['id'],
                           approved_task_version=self.task(c, target['id'])['version'],
                           budget={'previous_spent': release['spent'], 'remaining': remaining,
                                   'deadline': release['deadline'] or (
                                       time.time() + seconds if not release['no_deadline'] else None),
                                   'no_deadline': release['no_deadline']})
            c.execute("UPDATE run_handoffs SET status='accepted',to_run=?,details=? WHERE id=?",
                      (new['id'], canonical(details), row['id']))
            if self.budget_callback:
                self.budget_callback(c, 'after_accept', dict(row), run, release, new)
            self.db._journal(c, caller, caller.get('via'), 'run', task=target,
                             changes=[f'Получатель принял передачу #{row["id"]}, заявка #{new["id"]}'])
            self.db.bump(c)
            return self.out(c, self.row(c, row['id']))

    def cancel(self, caller, ident):
        with self.db.tx() as c:
            row = self.view(c, caller, ident)
            source = self.task(c, row['source_task'])
            target = self.task(c, row['target_task'])
            principal = self.principal(c, caller, source, target, row['kind'])
            if principal['id'] != row['requested_by']:
                raise self.error(403, 'Передачу отменяет исходный заказчик.')
            if row['status'] in ('waiting_release', 'waiting_accept'):
                c.execute("UPDATE run_handoffs SET status='cancelled' WHERE id=?", (row['id'],))
                self.db._journal(c, caller, caller.get('via'), 'run', task=source,
                                 changes=[f'Передача #{row["id"]} отменена'])
                self.db.bump(c)
            elif row['status'] != 'cancelled':
                raise self.error(409, 'Для принятой передачи используйте остановку новой заявки.')
            return self.out(c, self.row(c, row['id']))

    def row_for_run(self, c, run_id):
        return c.execute('SELECT * FROM run_handoffs WHERE to_run=?', (run_id,)).fetchone()

    def material_for_run(self, c, run_id):
        row = self.row_for_run(c, run_id)
        return self.out(c, row) if row else None

    def runner_access(self, c, run, row=None):
        row = row or self.row_for_run(c, run['id'])
        if not row:
            return True
        if not self.db.handoffs_enabled:
            return False
        try:
            self.revalidate(c, row)
            return True
        except self.error:
            return False

    def claimable(self, c, run, poll):
        row = self.row_for_run(c, run['id'])
        if not row:
            return True
        if (not self.db.handoffs_enabled or poll.get('handoff_protocol') != PROTOCOL or
                poll.get('host') != row['to_host']):
            return False
        if not self.runner_access(c, run, row):
            return False
        target = self.task(c, row['target_task'])
        details = json.loads(row['details'])
        if (row['source_task'] != row['target_task'] and
                self.task(c, row['source_task'])['version'] != details['task_version']):
            return False
        return target['version'] == details['approved_task_version'] and (
            details['budget']['deadline'] is None or details['budget']['deadline'] > time.time()
        )

    def leader_context(self, c, caller, run_id, *, require_active=True):
        self.enabled()
        run = self.db._orchestra_run(c, caller, run_id, write=True)
        task = self.task(c, run['task_id'])
        if require_active and (run['status'] not in ('started', 'working', 'blocked') or run['stop_requested']):
            raise self.error(409, 'Смена ведущего требует активной группы.')
        saved = c.execute('SELECT snapshot FROM run_orchestra WHERE run_id=?', (run['id'],)).fetchone()
        snap = json.loads(saved['snapshot']) if saved else {}
        return run, task, snap

    @staticmethod
    def owner_leader_candidates(snap):
        return [a["id"] for a in snap.get("agents", ()) if isinstance(a, dict)
                and isinstance(a.get("id"), str) and a["id"] != snap.get("leader")
                and not a.get("ended") and a.get("delivery") == "confirmed"
                and a.get("status") not in ("done", "failed", "ended", "stopped")]

    def owner_leader_valid(self, run, task, snap, request):
        return (not run["stop_requested"] and run["status"] in ("started", "working", "blocked")
                and task["version"] == request["task_version"] and snap.get("leader") == request["from_agent"]
                and snap.get("decision_sha") == request["decision_sha"]
                and request["to_agent"] in self.owner_leader_candidates(snap))

    def owner_leader_request(self, caller, run_id, body):
        if caller["kind"] != "person":
            raise self.error(403, "Смену ведущего запрашивает человек-владелец.")
        fields = {"operation_id", "task_version", "from_agent", "to_agent", "decision_sha"}
        if (not isinstance(body, dict) or set(body) != fields or not is_hash(body["operation_id"], OPERATION)
                or not whole(body["task_version"]) or not is_hash(body["decision_sha"])
                or any(not isinstance(body[key], str) or not 0 < len(body[key]) <= 100
                       for key in ("from_agent", "to_agent"))):
            raise self.error(400, "Нужны участники, версия карточки, SHA решения и номер операции.")
        with self.db.tx() as c:
            self.db.need_owner(c, caller, "Запрашивать смену ведущего")
            run, task, snap = self.leader_context(c, caller, run_id, require_active=False)
            self.participants(c, run, run["executor"], caller, task["project_id"], same_executor=True)
            request = dict(body, kind="leader", from_run=run["id"], to_executor=run["executor"])
            previous = c.execute("SELECT * FROM run_leader_changes WHERE requested_by=? AND operation_id=?",
                                 (caller["id"], body["operation_id"])).fetchone()
            if previous:
                old = json.loads(previous["details"])
                if old.get("owner_managed") and old["request"] == request:
                    return self.leader_out(previous)
                raise self.error(409, "Эта operation_id уже использована.")
            if c.execute("SELECT 1 FROM run_handoffs WHERE requested_by=? AND operation_id=?",
                         (caller["id"], body["operation_id"])).fetchone():
                raise self.error(409, "Эта operation_id уже использована.")
            if not self.owner_leader_valid(run, task, snap, request):
                raise self.error(409, "Карточка, решение или состав группы изменились.")
            self.check_reserved(c, task["id"], run["id"])
            if self.leader_pending(c, run["id"]):
                raise self.error(409, "В группе уже запрошена смена ведущего.")
            info = self.db.runner_info(c, run["executor"]) or {}
            if info.get("leader_owner_protocol") != 1 or not info.get("online"):
                raise self.error(409, "Координатор ещё не поддерживает запрос владельца.")
            details = {"request": request, "owner_managed": True, "project": task["project_id"],
                       "task": task["key"], "created_at": self.timestamp(), "expires_at": time.time() + 600}
            cur = c.execute(
                "INSERT INTO run_leader_changes(run_id,operation_id,requested_by,requested_via,to_executor,status,details) "
                "VALUES(?,?,?,?,?,'preparing',?)",
                (run["id"], body["operation_id"], caller["id"], caller["id"], run["executor"], canonical(details)),
            )
            self.db._journal(c, caller, caller.get("via"), "run", task=task,
                             changes=[f"Владелец запросил смену ведущего #{cur.lastrowid}"])
            self.db.bump(c)
            return self.leader_out(c.execute("SELECT * FROM run_leader_changes WHERE id=?", (cur.lastrowid,)).fetchone())

    def owner_leader_material(self, caller, ident, body):
        with self.db.tx() as c:
            row = c.execute("SELECT * FROM run_leader_changes WHERE id=?", (ident,)).fetchone()
            if not row:
                raise self.error(404, "Нет такой смены ведущего.")
            run, task, snap = self.leader_context(c, caller, row["run_id"])
            if caller["kind"] != "model" or run["executor"] != caller["id"]:
                raise self.error(403, "Пакет готовит координатор этой заявки.")
            details = json.loads(row["details"])
            request = details["request"]
            if not details.get("owner_managed") or not self.owner_leader_valid(run, task, snap, request):
                raise self.error(409, "Запрос владельца или состояние группы изменились.")
            try:
                raw = canonical(body["package"]).encode("utf-8")
                package = read_package(raw)
                checkpoint = c.execute(
                    "SELECT 1 FROM run_events WHERE run_id=? AND agent=? AND kind='checkpoint' "
                    "AND substr(text,1,?)=?",
                    (run["id"], request["from_agent"], len("LEADER-CHECKPOINT " + request["operation_id"] + "\n"),
                     "LEADER-CHECKPOINT " + request["operation_id"] + "\n"),
                ).fetchone()
                if (package["source_run"] != run["id"] or package["project"] != task["project_id"]
                        or not checkpoint or not package["decision"]
                        or package["decision"]["sha256"] != request["decision_sha"]):
                    raise ValueError("Пакет не подтверждает контрольную точку этой группы и решения.")
            except (KeyError, TypeError, ValueError, UnicodeError) as exc:
                raise self.error(409, "Пакет смены ведущего не подтверждён.") from exc
            if row["status"] == "waiting_accept" and details.get("sha256") == sha256(raw):
                return self.leader_out(row)
            if row["status"] != "preparing" or details["expires_at"] < time.time():
                raise self.error(409, "Запрос истёк или пакет уже подготовлен.")
            details.update(package=package, sha256=sha256(raw), revision=package["revision"], size=len(raw))
            c.execute("UPDATE run_leader_changes SET status='waiting_accept',details=? WHERE id=?",
                      (canonical(details), ident))
            self.db.bump(c)
            return dict(self.leader_out(row), status="waiting_accept", sha256=details["sha256"])

    def leader_request(self, caller, body, read_blob):
        fields = {'kind', 'operation_id', 'from_run', 'task_version', 'to_executor',
                  'from_agent', 'to_agent', 'decision_sha', 'file_id', 'sha256'}
        if (set(body) != fields or not is_hash(body['operation_id'], OPERATION) or
                not all(whole(body[k]) for k in ('from_run', 'task_version', 'file_id')) or
                not all(is_hash(body[k]) for k in ('decision_sha', 'sha256')) or
                not all(isinstance(body[k], str) and 0 < len(body[k]) <= 100
                        for k in ('from_agent', 'to_agent', 'to_executor')) or body['from_agent'] == body['to_agent']):
            raise self.error(400, 'Нужны участники, текущая версия решения и защищённый пакет.')
        with self.db.tx() as c:
            run, task, snap = self.leader_context(c, caller, body['from_run'], require_active=False)
            principal = self.principal(c, caller, task, task, 'leader')
            self.participants(c, run, body['to_executor'], principal, task['project_id'], same_executor=True)
            previous = c.execute(
                'SELECT * FROM run_leader_changes WHERE requested_by=? AND operation_id=?',
                (principal['id'], body['operation_id']),
            ).fetchone()
            if previous:
                if json.loads(previous['details'])['request'] != body:
                    raise self.error(409, 'Эта operation_id уже использована.')
                return self.leader_out(previous)
            if c.execute('SELECT 1 FROM run_handoffs WHERE requested_by=? AND operation_id=?',
                         (principal['id'], body['operation_id'])).fetchone():
                raise self.error(409, 'Эта operation_id использована для передачи заявки.')
            if run['status'] not in ('started', 'working', 'blocked') or run['stop_requested']:
                raise self.error(409, 'Смена ведущего требует активной группы.')
            if (task['version'] != body['task_version'] or snap.get('leader') != body['from_agent'] or
                    snap.get('decision_sha') != body['decision_sha'] or
                    snap.get('leader_candidates', {}).get(body['to_agent']) != body['to_executor']):
                raise self.error(409, 'Ведущий, доступный участник, версия карточки или решение изменились.')
            self.check_reserved(c, task['id'], run['id'])
            if self.leader_pending(c, run['id']):
                raise self.error(409, 'В группе уже запрошена смена ведущего.')
            file = self.db._file_row(c, caller, body['file_id'])
            try:
                if file['task_id'] != task['id'] or file['sha'] != body['sha256']:
                    raise ValueError('Вложение не относится к группе.')
                raw = read_blob(file)
                if len(raw) != file['size'] or sha256(raw) != file['sha']:
                    raise ValueError('Контрольная сумма вложения не совпала.')
                data = read_package(raw)
                if (data['source_run'] != run['id'] or data['project'] != task['project_id'] or
                        not data['decision'] or data['decision']['sha256'] != body['decision_sha']):
                    raise ValueError('Пакет не подтверждает актуальное состояние группы.')
            except (OSError, ValueError) as exc:
                raise self.error(409, str(exc)) from None
            details = {'request': body, 'project': task['project_id'], 'task': task['key'],
                       'revision': data['revision'], 'size': len(raw), 'created_at': self.timestamp()}
            cur = c.execute(
                "INSERT INTO run_leader_changes(run_id,operation_id,requested_by,requested_via,to_executor,status,details) "
                "VALUES(?,?,?,?,?,'waiting_accept',?)",
                (run['id'], body['operation_id'], principal['id'], caller['id'], body['to_executor'], canonical(details)),
            )
            self.db._journal(c, caller, caller.get('via'), 'run', task=task,
                             changes=[f'В группе запрошена смена ведущего #{cur.lastrowid}'])
            self.db.bump(c)
            row = c.execute('SELECT * FROM run_leader_changes WHERE id=?', (cur.lastrowid,)).fetchone()
            return self.leader_out(row)

    @staticmethod
    def leader_out(row, *, include_package=False):
        details = json.loads(row['details'])
        if not include_package:
            details.pop('package', None)
        return {'id': row['id'], 'status': row['status'], 'requested_by': row['requested_by'],
                **details.pop('request'), **details}

    def leader_pending(self, c, run_id):
        return c.execute("SELECT * FROM run_leader_changes WHERE run_id=? "
                         "AND status IN ('preparing','waiting_accept','accepted') ORDER BY id LIMIT 1", (run_id,)).fetchone()

    def leader_list(self, c, caller):
        if not self.db.handoffs_enabled:
            return []
        access = self.db.access(c, caller['id'])
        return [self.leader_out(row) for row in c.execute(
            "SELECT l.* FROM run_leader_changes l JOIN runs r ON r.id=l.run_id JOIN tasks t ON t.id=r.task_id "
            "WHERE json_extract(l.details,'$.project')=t.project_id ORDER BY l.id DESC",
        ).fetchall() if access.get(json.loads(row['details'])['project'])][:100]

    def leader_get(self, caller, ident):
        self.enabled()
        with self.db.lock:
            c = self.db.conn
            row = c.execute('SELECT * FROM run_leader_changes WHERE id=?', (ident,)).fetchone()
            if not row:
                raise self.error(404, 'Нет такой смены ведущего.')
            run = self.db._orchestra_run(c, caller, row['run_id'])
            if self.task(c, run['task_id'])['project_id'] != json.loads(row['details'])['project']:
                raise self.error(404, 'Нет такой смены ведущего.')
            return self.leader_out(row)

    def leader_accept(self, caller, ident, body):
        with self.db.tx() as c:
            row = c.execute('SELECT * FROM run_leader_changes WHERE id=?', (ident,)).fetchone()
            if not row:
                raise self.error(404, 'Нет такой смены ведущего.')
            run, task, snap = self.leader_context(c, caller, row['run_id'], require_active=False)
            if caller['kind'] != 'model' or caller['id'] != row['to_executor']:
                raise self.error(403, 'Новую роль подтверждает личный ключ выбранного участника.')
            record = self.leader_out(row)
            request = record['requested_by']
            original = self.actor(c, row['requested_via'])
            principal = self.principal(c, original, task, task, 'leader')
            self.participants(c, run, row['to_executor'], principal, task['project_id'], same_executor=True)
            if body.get('sha256') != record.get('sha256') or request != principal['id']:
                raise self.error(409, 'Нужно подтвердить точный пакет продолжения.')
            if row['status'] in ('accepted', 'applied'):
                return record
            if (row['status'] != 'waiting_accept' or run['status'] not in ('started', 'working', 'blocked') or
                    run['stop_requested'] or task['version'] != record['task_version'] or
                    snap.get('leader') != record['from_agent'] or snap.get('decision_sha') != record['decision_sha'] or
                    (not self.owner_leader_valid(run, task, snap, record) if record.get('owner_managed') else
                     snap.get('leader_candidates', {}).get(record['to_agent']) != caller['id'])):
                raise self.error(409, 'Состояние группы изменилось.')
            if record.get('owner_managed'):
                self.db.need_owner(c, original, "Запрашивать смену ведущего")
                text = f"LEADER-ACK {row['id']} {record['sha256']}"
                ack = c.execute("SELECT 1 FROM run_events WHERE run_id=? AND agent=? AND kind='ack' AND text=?",
                                (run["id"], record["to_agent"], text)).fetchone()
                if not ack or record["expires_at"] < time.time():
                    raise self.error(409, "Нужен собственный ACK выбранного участника на SHA пакета.")
            else:
                file = self.db._file_row(c, caller, record['file_id'])
                if file['task_id'] != task['id'] or file['sha'] != record['sha256']:
                    raise self.error(409, 'Пакет смены ведущего больше недоступен.')
            details = json.loads(row['details'])
            details.update(accepted_by=caller['id'], accepted_at=self.timestamp())
            c.execute("UPDATE run_leader_changes SET status='accepted',details=? WHERE id=?",
                      (canonical(details), row['id']))
            self.db.bump(c)
            return dict(record, status='accepted', accepted_by=caller['id'], accepted_at=details['accepted_at'])

    def leader_for_runner(self, c, run):
        if not self.db.handoffs_enabled or run['stop_requested']:
            return None
        row = self.leader_pending(c, run['id'])
        if not row:
            return None
        record = self.leader_out(row, include_package=True)
        if row['status'] != 'accepted' and not record.get('owner_managed'):
            return None
        try:
            task = self.task(c, run['task_id'])
            caller = self.actor(c, row['requested_via'])
            principal = self.principal(c, caller, task, task, 'leader')
            self.participants(c, run, row['to_executor'], principal, task['project_id'], same_executor=True)
            if record.get('owner_managed'):
                self.db.need_owner(c, caller, "Запрашивать смену ведущего")
                if task['version'] != record['task_version'] or time.time() > record['expires_at']:
                    raise self.error(409, 'Карточка изменилась или запрос истёк.')
            else:
                file = self.db._file_row(c, caller, record['file_id'])
                if task['version'] != record['task_version'] or file['sha'] != record['sha256']:
                    raise self.error(409, 'Пакет или карточка изменились.')
        except self.error:
            c.execute("UPDATE run_leader_changes SET status='cancelled' WHERE id=?", (row['id'],))
            self.db.bump(c)
            return None
        return record

    def leader_report(self, c, caller, run, report):
        if not self.db.handoffs_enabled:
            return
        if not isinstance(report, dict):
            raise self.error(400, 'Неверный отчёт смены ведущего.')
        row = self.leader_pending(c, run['id'])
        if not row or row['id'] != report.get('id'):
            return
        state = report.get('status')
        if state not in ('applied', 'cancelled'):
            raise self.error(400, 'Неизвестный результат смены ведущего.')
        if row['status'] != 'accepted' and (state != "cancelled" or not json.loads(row["details"]).get("owner_managed")):
            return
        c.execute('UPDATE run_leader_changes SET status=? WHERE id=?', (state, row['id']))
        self.db._journal(c, caller, caller.get('via'), 'run', task=self.task(c, run['task_id']),
                         changes=[f'Смена ведущего #{row["id"]}: {state}'])
        self.db.bump(c)

    def finish_group(self, c, run_id):
        c.execute("UPDATE run_leader_changes SET status='cancelled' WHERE run_id=? "
                  "AND status IN ('preparing','waiting_accept','accepted')", (run_id,))
