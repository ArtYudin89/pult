"""Public registry observations never grant or reveal cross-project authority."""
from copy import deepcopy
import json
import sqlite3
import time
from test_pult import Base, cli


def projection():
    now=time.time()
    return {'schema_version':1,'observed_at':now,'participants':[
        {'participant_id':'test-kimi','provider':'kimi','availability':'enabled','projects':['*'],'cli_version':'fixture-1',
         'components':{key:{'status':'unverified','checked_at':None,'valid_until':None} for key in ('cli','auth','guard','memory','mcp','quota','delivery')}}]}


class ParticipantAPI(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seed_tasks([])

    def setUp(self):
        with sqlite3.connect(self.db) as c:
            c.execute("DELETE FROM meta WHERE k LIKE 'runner:%'")
            c.execute("DELETE FROM grants WHERE actor_id='claude'")
            c.execute("UPDATE actors SET role='owner',owner_id='artem' WHERE id='claude'")

    def poll(self,value=None):
        body={'busy':True,'wait':0,'host':'fixture-pc','engine':'orchestra'}
        if value is not None:body['participants']=value
        return self.api('POST','/api/runner/poll',body)

    def test_old_runner_remains_compatible(self):
        self.poll()
        self.assertEqual(self.api('GET','/api/control-center',who='artem')['participants'],[])

    def test_public_projection_is_owner_scoped_and_not_in_generic_state(self):
        value=projection();self.poll(value)
        groups=self.api('GET','/api/control-center',who='artem')['participants']
        self.assertEqual(groups[0]['participants'][0]['participant_id'],'test-kimi')
        self.assertNotIn('*',groups[0]['participants'][0]['projects'])
        self.assertNotIn('participants',self.api('GET','/api/state',who='artem')['runners']['claude'])
        with sqlite3.connect(self.db) as c:
            c.execute("UPDATE actors SET owner_id=NULL WHERE id='claude'")
        self.assertEqual(self.api('GET','/api/control-center',who='artem')['participants'],[])

    def test_current_executor_acl_narrows_wildcard_and_revocation_is_immediate(self):
        with sqlite3.connect(self.db) as c:
            c.execute("UPDATE actors SET role='member' WHERE id='claude'")
            c.execute("INSERT INTO grants(actor_id,kind,target,level,created_at,created_by) VALUES ('claude','project','lab','view','2026-11-17','artem')")
        self.poll(projection())
        groups=self.api('GET','/api/control-center',who='artem')['participants']
        self.assertEqual(groups[0]['participants'][0]['projects'],['lab'])
        with sqlite3.connect(self.db) as c:c.execute("DELETE FROM grants WHERE actor_id='claude'")
        self.assertEqual(self.api('GET','/api/control-center',who='artem')['participants'],[])

    def test_foreign_or_nonexistent_project_is_filtered(self):
        value=projection();value['participants'][0]['projects']=['not-a-real-project']
        self.poll(value)
        self.assertEqual(self.api('GET','/api/control-center',who='artem')['participants'],[])

    def test_forged_verified_private_fields_bad_version_and_oversize_rejected(self):
        for change in [lambda x:x.update(schema_version=2),lambda x:x['participants'][0].update(verified=True),
                       lambda x:x['participants'][0].update(token='not-a-real-secret'),
                       lambda x:x['participants'][0]['components']['guard'].update(status='verified'),
                       lambda x:x['participants'][0].update(cli_version='x'*121),
                       lambda x:x.update(participants=x['participants']*33)]:
            value=projection();change(value)
            with self.subTest(value=value),self.assertRaises(cli.PultError) as error:self.poll(value)
            self.assertEqual(error.exception.status,400)

    def test_expired_reported_proof_is_stale_and_never_server_verified(self):
        value=projection()
        value['participants'][0]['components']['guard']={'status':'reported_verified','checked_at':time.time()-200,'valid_until':time.time()-1}
        self.poll(value)
        item=self.api('GET','/api/control-center',who='artem')['participants'][0]['participants'][0]
        self.assertEqual(item['components']['guard']['status'],'stale')

    def test_profile_origins_and_chosen_budget_survive_continuation(self):
        task=self.api('POST','/api/task',{'project':'lab','title':'Profile provenance','model':'gpt-6.1-sol'})['task']
        run=self.api('POST','/api/task/'+task['key']+'/run',{'executor':'claude','message':'Initial','effort':'high','budget':7,'minutes':91},who='artem')['run']
        poll=self.api('POST','/api/runner/poll',{'busy':False,'wait':0})
        self.assertEqual(poll['run']['profile_sources'],{'model':'task','effort':'request'})
        self.assertEqual((poll['run']['budget'],poll['run']['minutes']),(7,91))
        with sqlite3.connect(self.db) as c:c.execute("UPDATE runs SET status='done' WHERE id=?",(run['id'],))
        continued=self.api('POST','/api/run/'+str(run['id'])+'/reply',{'message':'Continue','budget':7,'minutes':91},who='artem')['run']
        poll=self.api('POST','/api/runner/poll',{'busy':False,'wait':0})
        self.assertEqual(poll['run']['id'],continued['id'])
        self.assertEqual(poll['run']['profile_sources'],{'model':'task','effort':'request'})


if __name__=='__main__':
    import unittest
    unittest.main()
