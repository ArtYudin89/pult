"""Page-only observations. No model prompts, budget decisions or new credentials."""
from copy import deepcopy
import hashlib
import json
import math
import re
import secrets
import time

import pult_usage as usage

AUTO_SECONDS = 3300
MANUAL_SECONDS = 60
STALE_SECONDS = 3900
REQUEST_TIMEOUT_SECONDS = 180
TERMINAL = {'received', 'unavailable', 'interrupted'}
SAFE_REF = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}\Z')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                                     allow_nan=False).encode('utf-8')).hexdigest()


def request_expired(request, now):
    return bool(request and request['status'] == 'collecting'
                and now - request['updated_at'] > REQUEST_TIMEOUT_SECONDS)


def validate(raw, validate_usage):
    fields = {'schema_version', 'binding', 'sequence', 'collection_id', 'observed_at',
              'pool_refs', 'snapshot', 'request_id', 'request_state'}
    if not isinstance(raw, dict) or set(raw) != fields or raw['schema_version'] != 1 or type(raw['schema_version']) is not int:
        raise ValueError('invalid envelope')
    for key in ('binding', 'collection_id'):
        if not isinstance(raw[key], str) or not re.fullmatch('[a-f0-9]{32}', raw[key]):
            raise ValueError('invalid identifier')
    if type(raw['sequence']) is not int or not 1 <= raw['sequence'] <= 2**53:
        raise ValueError('invalid sequence')
    at = usage.epoch(raw['observed_at'])
    if at is None or not 0 <= at <= time.time() + 60:
        raise ValueError('invalid observed_at')
    refs = raw['pool_refs']
    if not isinstance(refs, dict) or set(refs) != set(usage.PROVIDERS):
        raise ValueError('invalid pools')
    if any(not isinstance(v, str) or not SAFE_REF.fullmatch(v) for v in refs.values()):
        raise ValueError('invalid pool reference')
    snap = validate_usage(raw['snapshot'])
    if (snap.get('auto_seconds'), snap.get('manual_seconds'), snap.get('stale_seconds')) != (AUTO_SECONDS, MANUAL_SECONDS, STALE_SECONDS):
        raise ValueError('invalid page intervals')
    if {p['provider'] for p in snap['providers']} != set(usage.PROVIDERS):
        raise ValueError('missing providers')
    if usage.epoch(snap.get('attempted_at')) is not None and usage.epoch(snap['attempted_at']) > time.time() + 60:
        raise ValueError('future attempt timestamp')
    for item in snap['providers']:
        has_values = any(w.get('used') is not None or w.get('remaining') is not None for w in item['windows'])
        if (item['status'] in ('ok', 'exhausted') or has_values or item.get('credits') or item.get('session_usage')) and usage.epoch(item.get('source_at') or item.get('fetched_at')) is None:
            raise ValueError('numeric observation needs source age')
        for key in ('fetched_at', 'source_at', 'attempted_at'):
            at = usage.epoch(item.get(key))
            if at is not None and at > time.time() + 60:
                raise ValueError('future source timestamp')
    req, state = raw['request_id'], raw['request_state']
    if req is None:
        if state is not None:
            raise ValueError('orphan request state')
    elif not isinstance(req, str) or not re.fullmatch('[a-f0-9]{32}', req) or state not in TERMINAL | {'collecting'}:
        raise ValueError('invalid request state')
    if state in TERMINAL and snap.get('collecting') or state == 'collecting' and not snap.get('collecting'):
        raise ValueError('inconsistent collection state')
    if len(json.dumps(raw, ensure_ascii=False, allow_nan=False)) > 100000:
        raise ValueError('oversize observation')
    return deepcopy(raw)


class PageCollector:
    """Durable single-flight for the page, separate from run and budget reads."""
    def __init__(self, factory, persist, saved=None, pool_refs=None, clock=time.time):
        self.factory, self.persist, self.clock = factory, persist, clock
        if pool_refs is not None and (not isinstance(pool_refs, dict) or set(pool_refs) - set(usage.PROVIDERS)):
            raise ValueError('global_usage.pool_refs: unknown provider')
        self.refs = {p: (pool_refs or {}).get(p, p + '-local') for p in usage.PROVIDERS}
        if any(not isinstance(v, str) or not SAFE_REF.fullmatch(v) for v in self.refs.values()):
            raise ValueError('global_usage.pool_refs: invalid safe reference')
        self.state = deepcopy(saved or {})
        self.collector = None
        self.context_value = None

    def context(self, value, ack=None, restore=None):
        if not isinstance(value, dict) or not isinstance(value.get('binding'), str):
            return
        binding = value['binding']
        if self.state.get('binding') != binding or self.state.get('pool_refs') != self.refs:
            sequence = self.state.get('sequence', 0) if self.state.get('binding') == binding else 0
            if self.collector:
                self.collector.close()
            # Never relabel an old owner's cache, even after A -> B -> A.
            self.state = {'binding': binding, 'pool_refs': self.refs, 'sequence': sequence, 'acked': 0, 'handled': []}
            self.collector = None
            self.persist(self.state)
        self.context_value = value
        if (restore and restore.get('binding') == binding and restore.get('pool_refs') == self.refs and
                (not self.state.get('envelope') or restore['sequence'] > self.state['sequence'])):
            if self.collector:
                self.collector.close()
            self.collector = None
            self.state.update(envelope=deepcopy(restore), sequence=restore['sequence'], acked=restore['sequence'],
                              terminal=not restore['snapshot'].get('collecting'))
            if restore.get('request_id') and restore['request_id'] not in self.state['handled']:
                self.state['handled'] = (self.state['handled'] + [restore['request_id']])[-128:]
            self.persist(self.state)
        elif value.get('sequence', 0) > self.state['sequence']:
            # Changed pool refs retain the server counter, but not its old data.
            self.state.update(sequence=value['sequence'], acked=value['sequence'])
            self.persist(self.state)
        if ack and ack.get('binding') == binding:
            self.state['acked'] = max(self.state.get('acked', 0), min(ack['sequence'], self.state['sequence']))
            self.persist(self.state)
        if self.collector is None:
            self.collector = self.factory()
            self.collector.auto_seconds = AUTO_SECONDS
            self.collector.stale_seconds = STALE_SECONDS
            envelope = self.state.get('envelope')
            if envelope:
                self.collector.restore(envelope['snapshot'])
                if envelope['snapshot'].get('collecting'):
                    snapshot = self.collector.snapshot()
                    snapshot['collecting'] = False
                    self._publish(snapshot, envelope['collection_id'], envelope.get('request_id'),
                                  'interrupted' if envelope.get('request_id') else None, terminal=True)

    def _publish(self, snapshot, collection, request=None, status=None, terminal=False):
        self.state['sequence'] += 1
        self.state['envelope'] = {'schema_version': 1, 'binding': self.state['binding'],
            'sequence': self.state['sequence'], 'collection_id': collection, 'observed_at': usage.stamp(self.clock()),
            'pool_refs': self.refs, 'snapshot': snapshot, 'request_id': request, 'request_state': status}
        self.state['terminal'] = terminal
        self.persist(self.state)  # The outbox always precedes network delivery.

    def tick(self, request=None):
        if self.collector is None:
            return None
        previous = self.state.get('envelope')
        if self.state.get('terminal') and self.state.get('acked', 0) < self.state['sequence']:
            return deepcopy(previous)
        current_id = previous.get('request_id') if previous else None
        pending_id = request.get('id') if request and request.get('status') not in TERMINAL else None
        fresh = pending_id and pending_id not in self.state['handled']
        collection = previous['collection_id'] if previous else secrets.token_hex(16)
        request_id = current_id if self.collector.pending else None
        before = bool(self.collector.pending)
        if fresh:
            elapsed = self.clock() - self.collector.last_attempt if self.collector.last_attempt is not None else MANUAL_SECONDS
            if before or elapsed >= MANUAL_SECONDS:
                self.state['handled'] = (self.state['handled'] + [pending_id])[-128:]
                request_id = pending_id
                collection = collection if before else secrets.token_hex(16)
                # Persist an interrupted-on-restart marker BEFORE submitting reads.
                marker = self.collector.snapshot()
                marker['collecting'] = True
                marker['attempted_at'] = usage.stamp(self.clock())
                self._publish(marker, collection, request_id, 'collecting')
                if not before:
                    self.collector.start(manual=True)
        elif not self.collector.pending:
            elapsed = self.clock() - self.collector.last_attempt if self.collector.last_attempt is not None else AUTO_SECONDS
            if elapsed >= AUTO_SECONDS:
                collection = secrets.token_hex(16)
                marker = self.collector.snapshot()
                marker['collecting'] = True
                marker['attempted_at'] = usage.stamp(self.clock())
                self._publish(marker, collection)
                self.collector.start()
        snapshot = self.collector.snapshot()
        active_request = request_id
        collecting = snapshot['collecting']
        state = ('collecting' if collecting else 'received' if any(
            p['status'] in ('ok', 'exhausted') and not p.get('stale') for p in snapshot['providers']) else 'unavailable') if active_request else None
        current = self.state.get('envelope')
        if (not current or current['snapshot'] != snapshot or current['request_id'] != active_request or
                current['request_state'] != state):
            self._publish(snapshot, collection, active_request, state, terminal=not collecting)
        return deepcopy(self.state.get('envelope'))


class UsageStore:
    """Existing DB transactions/authentication own storage and authorization."""
    def __init__(self, db, validator, error):
        self.db, self.validator, self.error = db, validator, error

    @staticmethod
    def get(c, key):
        row = c.execute('SELECT v FROM meta WHERE k=?', (key,)).fetchone()
        return json.loads(row['v']) if row else None

    @staticmethod
    def put(c, key, value):
        c.execute('INSERT OR REPLACE INTO meta(k,v) VALUES (?,?)', (key, json.dumps(value, ensure_ascii=False, allow_nan=False)))

    @staticmethod
    def invalidate(c, actor_id):
        c.execute("DELETE FROM meta WHERE k=? OR k IN (SELECT 'usage-binding:'||id FROM actors WHERE owner_id=?)",
                  ('usage-binding:' + actor_id, actor_id))
        c.execute("DELETE FROM meta WHERE k=? OR k IN (SELECT 'runner:'||id FROM actors WHERE owner_id=?)",
                  ('runner:' + actor_id, actor_id))

    def poll(self, c, actor, body):
        if body.get('usage_enabled') is not True:
            if 'global_usage' in body:
                raise self.error(400, 'global_usage requires usage_enabled')
            return {}
        producer = c.execute("SELECT * FROM actors WHERE id=? AND active=1 AND kind='model'", (actor['id'],)).fetchone()
        owner = c.execute("SELECT * FROM actors WHERE id=? AND active=1 AND kind='person'", (producer['owner_id'] if producer else None,)).fetchone()
        if not owner:
            raise self.error(403, 'usage: producer needs an active person owner')
        host = body.get('host')
        if not isinstance(host, str) or not 1 <= len(host) <= 80 or any(ord(x) < 32 for x in host):
            raise self.error(400, 'usage: invalid host')
        context_key = 'usage-binding:' + actor['id']
        context = self.get(c, context_key)
        if not context or context['owner'] != owner['id']:
            context = {'owner': owner['id'], 'binding': secrets.token_hex(16)}
            self.put(c, context_key, context)
        source_id = digest([actor['id'], host, context['binding']])
        response = {'usage_context': {'binding': context['binding'], 'source_id': source_id}}
        key = 'usage-source:' + source_id
        record = self.get(c, key)
        if body.get('global_usage') is not None:
            try:
                raw = validate(body['global_usage'], self.validator)
            except (ValueError, TypeError, KeyError, OverflowError):
                raise self.error(400, 'usage: invalid global observation') from None
            if raw['binding'] != context['binding']:
                response['usage_reset'] = True
            else:
                old = record.get('observation') if record else None
                if old and raw['sequence'] == old['sequence'] and raw != old:
                    raise self.error(409, 'usage: conflicting observation sequence')
                if not old or raw['sequence'] > old['sequence']:
                    if old and usage.epoch(raw['observed_at']) < usage.epoch(old['observed_at']):
                        raise self.error(409, 'usage: delayed observation')
                    if not record:
                        record = {'id': source_id, 'producer': actor['id'], 'owner': owner['id'], 'host': host,
                                  'binding': context['binding'], 'manual_at': None, 'request': None}
                    record['observation'], record['received_at'] = raw, usage.stamp()
                    req = record.get('request')
                    if req and raw['request_id'] == req['id'] and req['status'] not in TERMINAL:
                        if req.get('collection_id') not in (None, raw['collection_id']):
                            raise self.error(409, 'usage: wrong collection receipt')
                        req.update(collection_id=raw['collection_id'], status=raw['request_state'], updated_at=time.time())
                    self.put(c, key, record)
                if record:
                    response['usage_ack'] = {'binding': context['binding'], 'sequence': record['observation']['sequence']}
        if record:
            record['last_seen'] = time.time()
            self.put(c, key, record)
            if record.get('request') and record['request']['status'] not in TERMINAL:
                response['usage_request'] = record['request']
            response['usage_context']['sequence'] = record['observation']['sequence']
            incoming = body.get('global_usage')
            if not incoming or incoming.get('sequence', 0) < record['observation']['sequence']:
                response['usage_restore'] = record['observation']
        else:
            response['usage_context']['sequence'] = 0
        return response

    def _principal(self, c, actor, refresh=False):
        if actor['kind'] == 'person':
            return actor['id'], actor.get('role') == 'owner', None
        try:
            person = self.db._control_identity(c, actor)
            return person['id'], False, None
        except self.error:
            if refresh:
                raise self.error(403, 'usage: refresh requires explicit owner delegation') from None
            return actor.get('owner'), False, actor['id']

    def sources(self, c, actor, refresh=False):
        owner, all_owners, only_producer = self._principal(c, actor, refresh)
        result = []
        for row in c.execute("SELECT v FROM meta WHERE k LIKE 'usage-source:%'"):
            rec = json.loads(row['v'])
            producer = c.execute("SELECT * FROM actors WHERE id=? AND kind='model' AND active=1", (rec['producer'],)).fetchone()
            binding = self.get(c, 'usage-binding:' + rec['producer'])
            person = c.execute("SELECT 1 FROM actors WHERE id=? AND kind='person' AND active=1", (rec['owner'],)).fetchone()
            if not producer or not person or producer['owner_id'] != rec['owner'] or not binding or binding['binding'] != rec['binding']:
                continue
            if not all_owners and (rec['owner'] != owner or only_producer and rec['producer'] != only_producer):
                continue
            rec['producer_name'] = producer['name']
            result.append(rec)
        return result

    def read(self, actor):
        with self.db.lock:
            c = self.db.conn
            records = self.sources(c, actor)
            can_refresh = True
            try:
                self._principal(c, actor, refresh=True)
            except self.error:
                can_refresh = False
            now = time.time()
            for rec in records:
                rec['online'] = now - rec.get('last_seen', 0) < 120
                rec['manual_after'] = max(0, math.ceil(MANUAL_SECONDS - (now - (rec['manual_at'] or 0))))
                req = rec.get('request')
                rec['refreshable'] = rec['manual_after'] == 0 and (
                    not req or req['status'] in TERMINAL or request_expired(req, now))
                snap = rec['observation']['snapshot']
                for item in snap['providers']:
                    at = usage.epoch(item.get('source_at') or item.get('fetched_at'))
                    item['stale'] = bool(item.get('stale') or at is not None and time.time() - at > STALE_SECONDS)
                    if item['stale'] and item['status'] == 'ok':
                        item['status'] = 'stale'
                    item['pool_ref'] = rec['observation']['pool_refs'][item['provider']]
                    item['precision'] = 'approximate' if item.get('source_kind') == 'factory_native_limits' else 'source'
                rec.pop('binding', None)
                rec['observation'].pop('binding', None)
            owner, all_owners, only = self._principal(c, actor)
            heartbeats = []
            for producer in c.execute("SELECT * FROM actors WHERE kind='model' AND active=1"):
                if not all_owners and (producer['owner_id'] != owner or only and producer['id'] != only):
                    continue
                info = self.db.runner_info(c, producer['id'])
                if info:
                    heartbeats.append(dict(producer=producer['id'], producer_name=producer['name'],
                        **{k: info.get(k) for k in ('week', 'five', 'usage_at', 'online', 'host', 'engine', 'seen')}))
            return {'sources': records, 'heartbeats': heartbeats, 'can_refresh': can_refresh,
                    'auto_seconds': AUTO_SECONDS, 'manual_seconds': MANUAL_SECONDS, 'stale_seconds': STALE_SECONDS,
                    'updated_at': usage.stamp()}

    def refresh(self, actor, body):
        if not isinstance(body, dict) or set(body) - {'operation_id', 'sources'}:
            raise self.error(400, 'usage: invalid refresh')
        operation = body.get('operation_id')
        if not isinstance(operation, str) or not re.fullmatch('[A-Za-z0-9_.:-]{1,96}', operation):
            raise self.error(400, 'usage: operation_id required')
        with self.db.tx() as c:
            visible = {r['id']: r for r in self.sources(c, actor, refresh=True)}
            ids = body.get('sources', sorted(visible))
            if not isinstance(ids, list) or not 1 <= len(ids) <= 64 or any(not isinstance(x, str) for x in ids):
                raise self.error(400, 'usage: select available sources')
            ids = sorted(set(ids))
            if any(x not in visible for x in ids):
                raise self.error(404, 'usage: source unavailable')
            opkey = 'usage-operation:' + digest([actor['id'], operation])
            old = self.get(c, opkey)
            if old:
                if old['sources'] != ids:
                    raise self.error(409, 'usage: operation arguments changed')
                return old['receipt']
            now = time.time()
            for ident in ids:
                rec = visible[ident]
                req = rec.get('request')
                active = req and req['status'] not in TERMINAL
                if not active or request_expired(req, now):
                    if rec['manual_at'] is not None and now - rec['manual_at'] < MANUAL_SECONDS:
                        raise self.error(429, 'Повторное чтение доступно через ' + str(math.ceil(MANUAL_SECONDS - (now-rec['manual_at']))) + ' с.')
            requests = []
            for ident in ids:
                rec = visible[ident]
                req = rec.get('request')
                if not req or req['status'] in TERMINAL or request_expired(req, now):
                    req = {'id': secrets.token_hex(16), 'status': 'requested', 'requested_at': now,
                           'updated_at': now, 'collection_id': None}
                    rec['request'], rec['manual_at'] = req, now
                    self.put(c, 'usage-source:' + ident, rec)
                requests.append({'source_id': ident, **req})
            receipt = {'requests': requests, 'operation_id': operation}
            self.put(c, opkey, {'sources': ids, 'receipt': receipt})
            return receipt
