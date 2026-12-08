"""Control-center ACL, delegation, offline queue and terminal continuation, isolated HTTP."""
import json
import sqlite3
import time
from test_pult import Base, cli


class ControlCenterAPI(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seed_tasks([])

    def setUp(self):
        with sqlite3.connect(self.db) as c:
            c.execute("DELETE FROM meta WHERE k LIKE 'control-delegate:%'")
        self.task = self.api('POST','/api/task',{'project':'lab','title':'Control test'})['task']
        self.run = self.api('POST','/api/task/'+self.task['key']+'/run',
                            {'executor':'claude','message':'Initial work'},who='artem')['run']

    def control(self, action, who='artem', **body):
        return self.api('POST','/api/control-center/run/'+str(self.run['id']),dict(action=action,**body),who=who)

    def terminal(self, status='done', snapshot=True):
        with sqlite3.connect(self.db) as c:
            c.execute('UPDATE runs SET status=?,session=? WHERE id=?',(status,'',self.run['id']))
            if snapshot:
                c.execute('INSERT OR REPLACE INTO run_orchestra VALUES(?,?,?)',
                          (self.run['id'],'2026-11-14T10:00:00Z',json.dumps({'phase':'done','checkpoint':'Local evidence'})))

    def test_queued_offline_is_observation_not_completion(self):
        rows=self.api('GET','/api/control-center',who='artem')['runs']
        row=next(r for r in rows if r['id']==self.run['id'])
        self.assertEqual(row['status'],'queued')
        self.assertFalse(row['runner']['online'])
        self.assertEqual(row['actions'],['stop'])
        self.assertNotIn('session',row)

    def test_terminal_orchestra_continues_as_new_run_with_context(self):
        self.terminal()
        new=self.control('continue',message='Continue with yesterday decision')['run']
        self.assertNotEqual(new['id'],self.run['id'])
        self.assertEqual(new['resume_of'],self.run['id'])
        self.assertEqual(new['status'],'queued')
        with self.assertRaises(cli.PultError) as e:
            self.control('continue',message='Do not duplicate')
        self.assertEqual(e.exception.status,409)

    def test_terminal_control_is_rejected(self):
        self.terminal()
        with self.assertRaises(cli.PultError) as e:
            self.control('message',text='Cannot send to finished group')
        self.assertEqual(e.exception.status,409)

    def test_model_cannot_self_delegate_or_act_without_grant(self):
        self.terminal()
        for path,body in [('/api/control-center/delegate',{'actor':'claude','enabled':True}),
                          ('/api/control-center/run/'+str(self.run['id']),{'action':'continue','message':'No grant'})]:
            with self.assertRaises(cli.PultError) as e:
                self.api('POST',path,body)
            self.assertEqual(e.exception.status,403)

    def test_explicit_delegation_and_revocation(self):
        self.terminal()
        self.api('POST','/api/control-center/delegate',{'actor':'claude','enabled':True},who='artem')
        data=self.api('GET','/api/control-center')
        self.assertTrue(data['delegated'])
        new=self.control('continue',who='claude',message='Owner authorized remote continuation')['run']
        self.assertEqual(new['requested_by'],'artem')
        self.api('POST','/api/control-center/delegate',{'actor':'claude','enabled':False},who='artem')
        with self.assertRaises(cli.PultError) as e:
            self.api('POST','/api/control-center/run/'+str(new['id']),{'action':'stop'})
        self.assertEqual(e.exception.status,403)

    def test_delegation_keeps_model_project_acl(self):
        self.terminal()
        self.api('POST','/api/control-center/delegate',{'actor':'claude','enabled':True},who='artem')
        try:
            with sqlite3.connect(self.db) as c:
                c.execute("UPDATE actors SET role='member' WHERE id='claude'")
                c.execute("DELETE FROM grants WHERE actor_id='claude'")
            self.assertNotIn(self.run['id'],[r['id'] for r in self.api('GET','/api/control-center')['runs']])
            with self.assertRaises(cli.PultError) as e:
                self.control('continue',who='claude',message='Outside project ACL')
            self.assertEqual(e.exception.status,404)
        finally:
            with sqlite3.connect(self.db) as c:
                c.execute("UPDATE actors SET role='owner' WHERE id='claude'")

    def test_live_commands_are_stored_for_executor(self):
        self.terminal('working')
        command=self.control('checkpoint',text='Save before pause')
        self.assertEqual(command['status'],'pending')
        with sqlite3.connect(self.db) as c:
            row=c.execute('SELECT kind,status FROM run_controls WHERE id=?',(command['id'],)).fetchone()
        self.assertEqual(row,('checkpoint','pending'))
        current=next(r for r in self.api('GET','/api/control-center',who='artem')['runs'] if r['id']==self.run['id'])
        self.assertEqual(current['last_control']['status'],'pending')

    def test_delegated_start_and_action_validation(self):
        self.terminal()
        self.api('POST','/api/control-center/delegate',{'actor':'claude','enabled':True},who='artem')
        new=self.api('POST','/api/control-center/task/'+self.task['key'],
                     {'executor':'claude','message':'Arbitrary owner instruction from bot'})['run']
        self.assertEqual(new['status'],'queued')
        with self.assertRaises(cli.PultError) as e:
            self.api('POST','/api/control-center/run/'+str(new['id']),{'action':'key','key':'enter'})
        self.assertEqual(e.exception.status,400)

    def test_web_endpoint_requires_csrf(self):
        response,_=self.raw('POST','/api/control-center/delegate',{'actor':'claude','enabled':True})
        self.assertIn(response.status,(401,403))


if __name__=='__main__':
    import unittest
    unittest.main()
