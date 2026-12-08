"""The dedicated VDS runner's opt-in lease and report contract."""

import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path

ACTOR = 'duty-vds'
CONTRACT = 'duty/1'
IDENT = re.compile(r'[a-zA-Z0-9_-]{1,128}\Z')
HOST = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}\Z')
SHA = re.compile(r'[0-9a-f]{64}\Z')
ACTIVE = ('started', 'working', 'blocked')
FINAL = {'needs_input': 'asked', 'done': 'done', 'interrupted': 'stopped'}
RECHECK_AFTER = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS run_duty(
    run_id INTEGER PRIMARY KEY REFERENCES runs(id), project TEXT NOT NULL,
    host TEXT NOT NULL, task_version INTEGER NOT NULL, retry_after REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS run_duty_leases(
    id TEXT PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES run_duty(run_id),
    actor TEXT NOT NULL, host TEXT NOT NULL, issued_at TEXT NOT NULL, closed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS run_duty_one_lease ON run_duty_leases(run_id) WHERE closed_at IS NULL;
CREATE TABLE IF NOT EXISTS run_duty_reports(
    operation_id TEXT PRIMARY KEY, lease_id TEXT NOT NULL REFERENCES run_duty_leases(id),
    request_sha TEXT NOT NULL, checkpoint_sha TEXT NOT NULL, receipt TEXT NOT NULL
);
"""


def matches(value, pattern=IDENT):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def load_policy(environ=os.environ):
    location = environ.get('PULT_DUTY_POLICY')
    if not location:
        return None
    try:
        policy = json.loads(Path(location).read_text(encoding='utf-8-sig'))
        fields = {'actor', 'host', 'projects', 'max_minutes'}
        if not isinstance(policy, dict) or set(policy) != fields or policy['actor'] != ACTOR:
            raise ValueError('policy fields')
        host, projects, minutes = policy['host'], policy['projects'], policy['max_minutes']
        if (not matches(host, HOST) or not isinstance(projects, list) or not 0 < len(projects) <= 100 or
                any(not matches(p) for p in projects) or len(set(projects)) != len(projects) or
                type(minutes) is not int or not 1 <= minutes <= 5):
            raise ValueError('policy values')
        return policy
    except (ValueError, OSError) as exc:
        raise ValueError('PULT_DUTY_POLICY: неверный профиль дежурного.') from exc


class Duty:
    def __init__(self, db, error, stamp):
        self.db = db
        self.error = error
        self.stamp = stamp

    def policy(self):
        policy = self.db.duty_policy
        if not policy:
            raise self.error(403, 'Дежурный VDS выключен.')
        return policy

    def assignment(self, c, actor, executor, task, limits, body, previous=None):
        fields = (body.get('host_class'), body.get('workload'))
        if executor['id'] != ACTOR:
            if fields != (None, None) and fields not in (('pc', 'heavy'), ('pc', 'light')):
                raise self.error(409, 'Для VDS назначьте разрешённого дежурного с workload=light.')
            return None
        policy = self.policy()
        if actor.get('kind') != 'person' or str(actor.get('via', '')).startswith('delegate:'):
            raise self.error(403, 'Дежурному VDS поручение выдаёт владелец лично.')
        project = task['project_id']
        if (project not in policy['projects'] or self.db.access(c, executor['id']).get(project, 0) < 2
                or task['status'] in ('done', 'dropped')):
            raise self.error(403, 'Проект не разрешён для записи дежурным VDS.')
        if limits['minutes'] > policy['max_minutes']:
            raise self.error(409, 'Это время выполнения требует ПК.')
        if previous:
            assignment = c.execute('SELECT * FROM run_duty WHERE run_id=?', (previous['id'],)).fetchone()
            if (fields not in ((None, None), ('vds', 'light')) or not assignment or
                    previous['status'] not in ('asked', 'stopped', 'done') or not matches(previous['session']) or
                    assignment['host'] != policy['host'] or assignment['project'] != project or
                    previous['requested_by'] != actor['id']):
                raise self.error(409, 'На VDS нет подтверждённой совместимой сессии для продолжения.')
        elif fields != ('vds', 'light'):
            raise self.error(409, 'Для дежурного VDS явно укажите host_class=vds и workload=light.')
        return policy['host']

    @staticmethod
    def bind(c, run, task, host):
        if host:
            c.execute('INSERT INTO run_duty(run_id,project,host,task_version) VALUES(?,?,?,?)',
                      (run['id'], task['project_id'], host, task['version']))

    def allowed(self, c, run, duty, policy, claimed):
        row = c.execute('SELECT * FROM tasks WHERE id=?', (run['task_id'],)).fetchone()
        executor = c.execute('SELECT owner_id FROM actors WHERE id=? AND active=1', (ACTOR,)).fetchone()
        project = duty['project']
        return bool(row and executor and executor['owner_id'] == run['requested_by'] and
                    row['project_id'] == project and row['holder'] == ACTOR and row['status'] not in ('done', 'dropped') and
                    (claimed or row['version'] == duty['task_version']) and project in policy['projects'] and
                    self.db.access(c, ACTOR).get(project, 0) >= 2 and
                    self.db.access(c, run['requested_by']).get(project, 0) >= 2)

    def poll(self, actor, body):
        policy = self.policy()
        request = body.get('duty')
        if actor['id'] != ACTOR or actor['kind'] != 'model':
            raise self.error(403, 'Для duty/1 нужен отдельный ключ дежурного.')
        host = body.get('host')
        if (not isinstance(request, dict) or request.get('contract') != CONTRACT or host != policy['host'] or
                request.get('host_class') != 'vds' or request.get('workloads') != ['light'] or
                type(body.get('busy')) is not bool or body.get('engine') != 'codex'):
            raise self.error(409, 'Запрос дежурного не совпадает с профилем duty/1.')
        projects, reason = request.get('projects'), request.get('reason')
        if (not isinstance(projects, list) or len(projects) > 100 or any(not matches(p) for p in projects) or
                not matches(reason) or type(body.get('hello', False)) is not bool):
            raise self.error(400, 'Неверные проекты или причина ожидания дежурного.')
        desired = set(projects) & set(policy['projects'])
        run, stop, mine = None, [], []
        with self.db.tx() as c:
            info = {'ts': time.time(), 'seen': self.stamp(), 'host': host, 'engine': 'duty-vds',
                    'version': 'duty-vds-1', 'busy': body['busy'], 'duty_reason': reason}
            c.execute('INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)', ('runner:' + ACTOR, json_bytes(info).decode('utf-8')))
            active = c.execute(
                "SELECT r.*, l.id AS lease FROM runs r JOIN run_duty_leases l ON l.run_id=r.id "
                "WHERE l.actor=? AND l.host=? AND l.closed_at IS NULL ORDER BY r.id",
                (ACTOR, host),
            ).fetchall()
            for old in active:
                duty = c.execute('SELECT * FROM run_duty WHERE run_id=?', (old['id'],)).fetchone()
                allowed = duty['project'] in desired and self.allowed(c, old, duty, policy, claimed=True)
                if old['stop_requested'] or not allowed:
                    stop.append(old['id'])
                if body.get('hello') and allowed:
                    mine.append(self.offer(c, old, old['lease']))
            if not body['busy'] and not body.get('hello') and not active and desired:
                queued = c.execute(
                    "SELECT r.* FROM runs r JOIN run_duty d ON d.run_id=r.id WHERE r.executor=? AND d.host=? "
                    "AND r.status='queued' AND d.retry_after <= ? AND r.minutes BETWEEN 1 AND ? ORDER BY r.id",
                    (ACTOR, host, time.time(), policy['max_minutes']),
                ).fetchall()
                for pending in queued:
                    duty = c.execute('SELECT * FROM run_duty WHERE run_id=?', (pending['id'],)).fetchone()
                    if duty['project'] not in desired or not self.allowed(c, pending, duty, policy, claimed=False):
                        continue
                    stamp, lease = self.stamp(), secrets.token_hex(16)
                    c.execute('INSERT INTO run_duty_leases(id,run_id,actor,host,issued_at) VALUES(?,?,?,?,?)',
                              (lease, pending['id'], ACTOR, host, stamp))
                    c.execute("UPDATE runs SET status='started', started_at=?, updated_at=? WHERE id=?",
                              (stamp, stamp, pending['id']))
                    self.db.bump(c)
                    run = self.offer(c, self.db._run_row(c, pending['id']), lease)
                    break
        return {'duty_contract': CONTRACT, 'actor': ACTOR, 'run': run, 'stop': stop, 'mine': mine,
                'handoff_offers': [], 'handoff_source_offers': []}

    def offer(self, c, run, lease):
        return dict(self.db._run_for_runner(c, run), lease_id=lease, workload='light', host_class='vds')

    def report(self, actor, run_id, body):
        policy = self.policy()
        status, lease = body.get('status'), body.get('lease_id')
        if actor['id'] != ACTOR or actor['kind'] != 'model':
            raise self.error(403, 'Только дежурный подтверждает свою аренду.')
        if set(body) - {'status', 'lease_id', 'operation_id', 'checkpoint_sha256', 'session',
                        'result', 'question', 'reason'} or status not in ('waiting', *FINAL) or not matches(lease):
            raise self.error(400, 'Недопустимый отчёт duty/1.')
        checkpoint = body.get('checkpoint_sha256')
        if not matches(checkpoint, SHA):
            raise self.error(400, 'Отчёт требует SHA-256 сохранённого состояния.')
        for field, maximum in (('session', 128), ('result', 4000), ('question', 2000), ('reason', 500)):
            value = body.get(field, '')
            if not isinstance(value, str) or len(value) > maximum:
                raise self.error(400, 'Неверное поле отчёта: ' + field)
        session, result, question = (body.get(k, '') for k in ('session', 'result', 'question'))
        if (session and not matches(session) or status == 'waiting' and any((session, result, question)) or
                status == 'needs_input' and (not session or not question.strip())):
            raise self.error(400, 'Отчёт не соответствует состоянию сессии.')
        fingerprint = hashlib.sha256(json_bytes(body)).hexdigest()
        with self.db.tx() as c:
            run = self.db._run_row(c, run_id)
            operation = f'{ACTOR}:{run["id"]}:{lease}:{status}'
            if body.get('operation_id') != operation:
                raise self.error(400, 'operation_id не соответствует аренде и результату.')
            current = c.execute('SELECT * FROM run_duty_leases WHERE id=? AND run_id=? AND actor=?',
                                (lease, run['id'], ACTOR)).fetchone()
            if run['executor'] != ACTOR or not current or current['host'] != policy['host']:
                raise self.error(404, 'Такой аренды дежурного нет.')
            duty = c.execute('SELECT * FROM run_duty WHERE run_id=?', (run['id'],)).fetchone()
            allowed = self.allowed(c, run, duty, policy, claimed=True)
            previous = c.execute('SELECT * FROM run_duty_reports WHERE operation_id=?', (operation,)).fetchone()
            if previous:
                if fingerprint != previous['request_sha']:
                    raise self.error(409, 'operation_id уже подтверждена с другим отчётом.')
                return json.loads(previous['receipt']), None
            if current['closed_at'] or run['status'] not in ACTIVE:
                raise self.error(409, 'Аренда уже завершена.')
            if not allowed and status not in ('waiting', 'interrupted'):
                raise self.error(403, 'Доступ к заданию дежурного отозван.')
            stamp = self.stamp()
            event = None
            if status == 'waiting' and allowed and not run['stop_requested']:
                c.execute("UPDATE runs SET status='queued', updated_at=?, started_at=NULL, reason=? WHERE id=?",
                          (stamp, body.get('reason', ''), run['id']))
                c.execute('UPDATE run_duty SET retry_after=? WHERE run_id=?', (time.time() + RECHECK_AFTER, run['id']))
                state = 'queued'
                self.db.bump(c)
            else:
                state = FINAL.get(status, 'stopped')
                safe = {'status': state, 'reason': body.get('reason', '')} if allowed else (
                    {'status': state, 'reason': 'Доступ к заданию отозван.'})
                if allowed and status != 'waiting':
                    safe.update(session=session, result=result, question=question)
                _, event = self.db._run_report_in_tx(c, actor, run['id'], safe)
            receipt = {'ok': True, 'duty_contract': CONTRACT, 'operation_id': operation, 'status': state}
            c.execute('UPDATE run_duty_leases SET closed_at=? WHERE id=?', (stamp, lease))
            c.execute('INSERT INTO run_duty_reports VALUES(?,?,?,?,?)',
                      (operation, lease, fingerprint, checkpoint, json_bytes(receipt).decode('utf-8')))
        return receipt, event
