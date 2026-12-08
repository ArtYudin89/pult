"""Light bot client uses the protected Pult API, no Telegram/model services."""
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from unittest import mock
from test_pult import Base

SOURCE=Path(__file__).resolve().parents[2]/'claude-setup/codex-telegram/pult_control.py'
spec=importlib.util.spec_from_file_location('bot_pult_control',SOURCE)
control=importlib.util.module_from_spec(spec)
spec.loader.exec_module(control)


class BotControlClient(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seed_tasks([])

    def test_owner_delegated_client_continuation_and_message(self):
        self.api('POST','/api/control-center/delegate',{'actor':'claude','enabled':True},who='artem')
        task=self.api('POST','/api/task',{'project':'lab','title':'Bot controlled'})['task']
        cfg={'url':self.url,'token':self.tok['claude']}
        run=control.execute(cfg,{'action':'start','task':task['key'],'executor':'claude','message':'Owner task'})['run']
        with sqlite3.connect(self.db) as c:
            c.execute("UPDATE runs SET status='asked',question='Which variant?' WHERE id=?",(run['id'],))
            c.execute('INSERT INTO run_orchestra VALUES(?,?,?)',(run['id'],'2026-11-14T10:00:00Z',json.dumps({'phase':'asked'})))
        new=control.execute(cfg,{'action':'continue','run':run['id'],'message':'Use A; preserve exceptions'})['run']
        self.assertEqual(new['resume_of'],run['id'])
        data=control.request(cfg,'GET','/api/control-center')
        self.assertIn(task['key'],control.summary(data))
        self.assertIn('нет свежей связи',control.summary(data))

    def test_operation_allowlist_rejects_native_keys_and_paths(self):
        for op in ({'action':'key','run':1},{'action':'start','task':'../x'}, {'action':'stop','run':True}):
            with self.assertRaises(control.ControlError):
                control.execute({},op)

    def test_configuration_hides_malformed_token_and_rejects_remote_http(self):
        with mock.patch.dict(os.environ,{'PULT_URL':'https://example.com','PULT_TOKEN':'SECRET\nOTHER','PULT_CONFIG':'nonexistent-config.json'}):
            with self.assertRaises(control.ControlError) as caught:
                control.configuration()
            self.assertNotIn('SECRET',str(caught.exception))
        with mock.patch.dict(os.environ,{'PULT_URL':'http://example.com','PULT_TOKEN':'safe-token','PULT_CONFIG':'nonexistent-config.json'}):
            with self.assertRaises(control.ControlError):
                control.configuration()


if __name__=='__main__':
    import unittest
    unittest.main()
