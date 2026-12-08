"""Global snapshots/refresh: isolated DB, strict ownership and durable receipts."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import secrets
import sqlite3
import time
from test_pult import Base, cli, sha
from test_usage_orchestra import ControlledCollector
import pult_global_usage as page
import pult_usage as usage
from usage_fixture import usage_snapshot


def envelope(context, sequence=1, snapshot=None):
    snap = snapshot or usage_snapshot()
    snap.update(auto_seconds=3300, manual_seconds=60, stale_seconds=3900)
    return {'schema_version':1,'binding':context['binding'],'sequence':sequence,'collection_id':'e'*32,
            'observed_at':usage.stamp(),'pool_refs':{p:p+'-fixture' for p in usage.PROVIDERS},
            'snapshot':snap,'request_id':None,'request_state':None}


class GlobalAPI(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seed_tasks([])

    def setUp(self):
        with sqlite3.connect(self.db) as c:
            c.execute("DELETE FROM meta WHERE k LIKE 'usage-%' OR k LIKE 'runner:%' OR k LIKE 'control-delegate:%'")
            c.execute("UPDATE actors SET active=1,owner_id='artem',kind='model',role='owner' WHERE id='claude'")
        self.context = self.poll()['usage_context']

    def poll(self, raw=None, host='fixture-pc', **extra):
        body = {'busy':True,'wait':0,'host':host,'usage_enabled':True,**extra}
        if raw is not None:
            body['global_usage'] = raw
        return self.api('POST','/api/runner/poll',body)

    def sources(self, who='artem'):
        return self.api('GET','/api/usage',who=who)['sources']

    def publish(self, snapshot=None):
        self.raw_value = envelope(self.context, snapshot=snapshot)
        self.poll(self.raw_value)
        return self.sources()[0]

    def refresh(self, operation='fixture-1', sources=None, who='artem'):
        body = {'operation_id':operation}
        if sources is not None:
            body['sources'] = sources
        return self.api('POST','/api/usage/refresh',body,who=who)

    def test_idle_roundtrip_separate_hosts_owner_and_native_units(self):
        first = self.publish()
        self.assertEqual(first['owner'], 'artem')
        self.assertEqual(first['producer'], 'claude')
        self.assertEqual(first['observation']['snapshot']['providers'][0]['windows'][0]['remaining']['value'],0)
        self.assertIsNone(first['observation']['snapshot']['providers'][1]['windows'][1]['remaining'])
        other = self.poll(host='second-pc')['usage_context']
        self.poll(envelope(other), host='second-pc')
        self.assertEqual(len(self.sources()),2)
        self.assertNotEqual(other['source_id'],first['id'])
        self.assertIn('received_at',first)
        self.assertNotIn('binding',first)
        self.assertNotIn('binding',first['observation'])

    def test_refresh_replay_conflict_coalescing_throttle_and_stale_receipt(self):
        source = self.publish()
        receipt = self.refresh()
        self.assertEqual(self.refresh(),receipt)
        self.assertEqual(self.refresh('coalesced')['requests'][0]['id'],receipt['requests'][0]['id'])
        req = receipt['requests'][0]
        raw = envelope(self.context,2)
        raw.update(request_id=req['id'],request_state='collecting')
        raw['snapshot']['collecting'] = True
        self.poll(raw)
        self.assertEqual(self.sources()[0]['request']['status'],'collecting')
        raw = envelope(self.context,3)
        raw.update(request_id=req['id'],request_state='received')
        self.poll(raw)
        self.assertEqual(self.sources()[0]['request']['status'],'received')
        with self.assertRaises(cli.PultError) as e:
            self.refresh('new-too-soon')
        self.assertEqual(e.exception.status,429)
        other = self.poll(host='second-pc')['usage_context']
        self.poll(envelope(other),host='second-pc')
        with self.assertRaises(cli.PultError) as e:
            self.refresh(sources=[other['source_id']])
        self.assertEqual(e.exception.status,409)
        with sqlite3.connect(self.db) as c:
            row = c.execute('SELECT v FROM meta WHERE k=?',('usage-source:'+source['id'],)).fetchone()
            record = json.loads(row[0]); record['manual_at'] -= 61
            c.execute('UPDATE meta SET v=? WHERE k=?',(json.dumps(record),'usage-source:'+source['id']))
        new_req=self.refresh('next',sources=[source['id']])['requests'][0]
        raw['sequence']=4;raw['observed_at']=usage.stamp()
        self.poll(raw)
        self.assertEqual(next(x for x in self.sources() if x['id']==source['id'])['request']['id'],new_req['id'])
        self.assertEqual(next(x for x in self.sources() if x['id']==source['id'])['request']['status'],'requested')

    def test_expired_collecting_request_can_be_retried_from_the_page(self):
        source = self.publish()
        self.assertTrue(source["refreshable"])
        request = self.refresh()["requests"][0]
        raw = envelope(self.context, 2)
        raw.update(request_id=request["id"], request_state="collecting")
        raw["snapshot"]["collecting"] = True
        self.poll(raw)
        self.assertFalse(self.sources()[0]["refreshable"])
        key = "usage-source:" + source["id"]
        with sqlite3.connect(self.db) as conn:
            record = json.loads(conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()[0])
            record["manual_at"] -= page.REQUEST_TIMEOUT_SECONDS + 1
            record["request"]["updated_at"] -= page.REQUEST_TIMEOUT_SECONDS + 1
            conn.execute("UPDATE meta SET v=? WHERE k=?", (json.dumps(record), key))
        self.assertTrue(self.sources()[0]["refreshable"])
        retried = self.refresh("after-timeout")["requests"][0]
        self.assertNotEqual(retried["id"], request["id"])
        self.assertEqual(self.sources()[0]["request"]["status"], "requested")
        self.assertFalse(self.sources()[0]["refreshable"])

    def test_strict_schema_timestamp_and_order_exact_replay(self):
        first=self.publish(); received=first['received_at']
        self.poll(self.raw_value)
        self.assertEqual(self.sources()[0]['received_at'],received)
        bad=deepcopy(self.raw_value);bad['snapshot']['providers'][0]['note']='different'
        with self.assertRaises(cli.PultError) as e:self.poll(bad)
        self.assertEqual(e.exception.status,409)
        good=envelope(self.context,3);self.poll(good)
        delayed=envelope(self.context,2);self.poll(delayed)
        self.assertEqual(self.sources()[0]['observation']['sequence'],3)
        for mutate in (lambda x:x.update(owner='foreign'), lambda x:x.update(schema_version=True),
                       lambda x:x.update(observed_at=usage.stamp(time.time()+86400)),
                       lambda x:x['snapshot']['providers'][0]['windows'][0]['remaining'].update(value=float('nan')),
                       lambda x:x['pool_refs'].update(codex='private path /token')):
            bad=envelope(self.context,4);mutate(bad)
            with self.subTest(bad=bad),self.assertRaises(cli.PultError) as e:self.poll(bad)
            self.assertEqual(e.exception.status,400)

    def test_ownership_transfer_A_B_A_never_resurrects_data_or_operation(self):
        source=self.publish();receipt=self.refresh()
        self.api('POST','/api/actor',{'id':'fixture-owner','name':'Fixture owner','kind':'person'},who='artem')
        for owner in ('fixture-owner','artem'):
            self.api('PATCH','/api/actor/claude',{'owner':owner},who='artem')
            self.assertEqual(self.sources(),[])
            response=self.poll(self.raw_value)
            self.assertTrue(response['usage_reset'])
            self.assertNotEqual(response['usage_context']['binding'],self.context['binding'])
            self.assertEqual(self.sources(),[])
        with self.assertRaises(cli.PultError) as e:self.refresh(sources=[source['id']])
        self.assertEqual(e.exception.status,404)

    def test_model_owner_role_not_global_person_or_refresh_authority(self):
        self.publish()
        self.assertEqual(len(self.sources(who='claude')),1)
        with self.assertRaises(cli.PultError) as e:self.refresh(who='claude')
        self.assertEqual(e.exception.status,403)
        self.api('POST','/api/control-center/delegate',{'actor':'claude','enabled':True},who='artem')
        self.refresh(who='claude')
        self.api('POST','/api/control-center/delegate',{'actor':'claude','enabled':False},who='artem')
        with self.assertRaises(cli.PultError) as e:self.refresh(who='claude')
        self.assertEqual(e.exception.status,403)

    def test_offline_stale_distinct_retains_snapshot_and_heartbeat_separate(self):
        source=self.publish()
        with sqlite3.connect(self.db) as c:
            row=c.execute('SELECT v FROM meta WHERE k=?',('usage-source:'+source['id'],)).fetchone()
            rec=json.loads(row[0]);rec['last_seen']=time.time()-200
            rec['observation']['snapshot']['providers'][0]['fetched_at']=usage.stamp(time.time()-3901)
            c.execute('UPDATE meta SET v=? WHERE k=?',(json.dumps(rec),'usage-source:'+source['id']))
        view=self.api('GET','/api/usage',who='artem')
        self.assertFalse(view['sources'][0]['online'])
        self.assertTrue(view['sources'][0]['observation']['snapshot']['providers'][0]['stale'])
        self.assertEqual(len(view['heartbeats']),1)
        self.assertIsNone(view['heartbeats'][0]['week'])

    def test_longpoll_wakes_without_run_and_preserves_context(self):
        source=self.publish()
        with ThreadPoolExecutor(max_workers=1) as pool:
            started=time.time()
            pending=pool.submit(self.poll,None,'fixture-pc',wait=5)
            time.sleep(.15)
            receipt=self.refresh()
            result=pending.result(4)
        self.assertLess(time.time()-started,4)
        self.assertIsNone(result['run'])
        self.assertEqual(result['usage_context']['binding'],self.context['binding'])
        self.assertEqual(result['usage_context']['sequence'],1)
        self.assertEqual(result['usage_request']['id'],receipt['requests'][0]['id'])

    def test_additive_storage_survives_old_poll_without_observation(self):
        source=self.publish(); receipt=self.refresh()
        self.api('POST','/api/runner/poll',{'wait':0,'busy':True,'host':'fixture-pc'})
        self.assertEqual(self.sources()[0]['id'],source['id'])
        self.assertEqual(self.poll()['usage_request']['id'],receipt['requests'][0]['id'])
        with sqlite3.connect(self.db) as c:
            tables={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn('global_usage',tables)

    def test_missing_local_file_recovers_server_sequence_and_inflight_outbox(self):
        for seq in (1,7):
            raw=envelope(self.context,seq)
            self.poll(raw)
            reply=self.poll()
            made=[];saved=[]
            def factory():
                c=ControlledCollector(time.time);made.append(c);self.addCleanup(c.close);return c
            driver=page.PageCollector(factory,lambda state:saved.append(deepcopy(state)),pool_refs=raw['pool_refs'])
            driver.context(reply['usage_context'],reply.get('usage_ack'),reply.get('usage_restore'))
            value=driver.tick()
            accepted=self.poll(value)
            self.assertEqual(accepted['usage_ack']['sequence'],value['sequence'])
            self.assertGreaterEqual(value['sequence'],seq)
            self.assertEqual(made[0].pool.submitted,[])
        request=self.refresh()['requests'][0]
        raw=envelope(self.context,10)
        raw.update(request_id=request['id'],request_state='collecting')
        raw['snapshot']['collecting']=True
        self.poll(raw)
        reply=self.poll()
        driver=page.PageCollector(factory,lambda state:None,pool_refs=raw['pool_refs'])
        driver.context(reply['usage_context'],reply.get('usage_ack'),reply.get('usage_restore'))
        value=driver.tick(reply['usage_request'])
        self.assertEqual(value['request_state'],'interrupted')
        self.assertGreater(value['sequence'],10)
        self.assertEqual(made[-1].pool.submitted,[])
        self.poll(value)
        self.assertEqual(self.sources()[0]['request']['status'],'interrupted')

    def test_heartbeat_removed_for_new_owner_and_reenabled_actor(self):
        self.publish()
        self.poll(week=83.5,five=14.25,usage_at=int(time.time()))
        ident='fixture-heartbeat-owner'
        self.api('POST','/api/actor',{'id':ident,'name':'Other fixture','kind':'person'},who='artem')
        token=secrets.token_urlsafe(32);self.tok[ident]=token
        with sqlite3.connect(self.db) as c:
            c.execute('INSERT INTO keys(hash,actor_id,label,created_at) VALUES (?,?,?,?)',(sha(token),ident,'fixture',usage.stamp()))
        self.api('PATCH','/api/actor/claude',{'owner':ident},who='artem')
        self.assertEqual(self.api('GET','/api/usage',who=ident)['heartbeats'],[])
        self.api('PATCH','/api/actor/claude',{'owner':'artem'},who='artem')
        self.assertEqual(self.api('GET','/api/usage',who='artem')['heartbeats'],[])
        self.poll(week=10,usage_at=int(time.time()))
        self.api('PATCH','/api/actor/claude',{'active':False},who='artem')
        self.api('PATCH','/api/actor/claude',{'active':True},who='artem')
        self.assertEqual(self.api('GET','/api/usage',who='artem')['heartbeats'],[])

    def test_numeric_snapshot_requires_observation_age_and_no_future_attempt(self):
        for mutate in (lambda x:x['snapshot']['providers'][0].update(fetched_at=None,source_at=None,attempted_at=None),
                       lambda x:x['snapshot'].update(attempted_at=usage.stamp(time.time()+3600))):
            raw=envelope(self.context);mutate(raw)
            with self.assertRaises(cli.PultError) as e:self.poll(raw)
            self.assertEqual(e.exception.status,400)
        raw=envelope(self.context)
        raw['snapshot']['providers'][0].update(fetched_at=usage.stamp(0),source_at=usage.stamp(0))
        self.poll(raw)
        self.assertTrue(self.sources()[0]['observation']['snapshot']['providers'][0]['stale'])


if __name__=='__main__':
    import unittest
    unittest.main()
