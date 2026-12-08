"""Durable run notices and replies, isolated SQLite and mocked Telegram only."""
import json
import unittest
from unittest import mock
from test_pult import Base, srv


class RunNotices(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seed_tasks([])

    def setUp(self):
        task=self.api('POST','/api/task',{'project':'lab','title':'Notice fixture'})['task']
        self.run=self.api('POST',f"/api/task/{task['key']}/run",{'executor':'claude','message':'fixture'},who='artem')['run']
        self.api('POST','/api/runner/poll',{'busy':False,'wait':0,'engine':'orchestra'})
        self.path=f"/api/run/{self.run['id']}/orchestra"
        self.snap={'phase':'awaiting_answer','leader':'leader', 'agents':[],
                   'questions':[{'id':'leader:1','agent':'leader','text':'Нужен ответ на вопрос'}]}
        self.db=srv.DB(self.db_path)
        self.addCleanup(self.db.conn.close)

    @property
    def db_path(self):
        return type(self).db

    def rows(self):
        return self.api('GET',self.path)['notices']

    def record(self):
        row=self.db.q1('SELECT * FROM run_notices WHERE run_id=? ORDER BY id DESC LIMIT 1',(self.run['id'],))
        return dict(row)

    def bind(self):
        self.db.meta_set('tg:artem', {'chat':'777','user':'fixture'})

    def test_question_is_durable_and_retried_snapshot_is_idempotent(self):
        self.api('POST',self.path,{'snapshot':self.snap})
        self.api('POST',self.path,{'snapshot':self.snap})
        rows=self.rows()
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['status'],'pending')
        self.assertEqual(rows[0]['attempts'],0)
        reopened=srv.DB(self.db_path)
        try:
            self.assertEqual(reopened.q1('SELECT count(*) FROM run_notices WHERE run_id=?',(self.run['id'],))[0],1)
        finally:
            reopened.conn.close()

    def test_delivery_failure_survives_restart_then_records_receipt_and_reply_mapping(self):
        self.api('POST',self.path,{'snapshot':self.snap})
        self.bind()
        bot=srv.TelegramBot(self.db,'fixture','https://pult.test')
        with mock.patch.object(bot,'call',side_effect=RuntimeError('Telegram sendMessage: offline')):
            bot.deliver_run_notice(self.record())
        self.assertEqual((self.rows()[0]['status'],self.rows()[0]['attempts']),('retry',1))
        reopened=srv.DB(self.db_path)
        try:
            bot=srv.TelegramBot(reopened,'fixture','https://pult.test')
            with mock.patch.object(bot,'call',return_value={'message_id':991}) as send:
                bot.deliver_run_notice(self.record())
            self.assertIn('Нужен ответ на вопрос',send.call_args.args[1]['text'])
            self.assertEqual((self.rows()[0]['status'],self.rows()[0]['attempts']),('sent',2))
            self.assertTrue(self.rows()[0]['delivered_at'])
            self.assertEqual(reopened.tg_run_of(777,991),self.run['id'])
        finally:
            reopened.conn.close()

    def test_live_telegram_reply_goes_to_same_run_without_new_allowance(self):
        self.api('POST',self.path,{'snapshot':self.snap})
        self.bind()
        self.db.finish_run_notice(self.record()['id'],chat=777,message=992)
        bot=srv.TelegramBot(self.db,'fixture','https://pult.test')
        bot.handle({'chat':{'id':777,'type':'private'},'text':'Можно продолжать','reply_to_message':{'message_id':992}})
        view=self.api('GET',self.path)
        self.assertEqual(view['controls'][0]['text'],'Можно продолжать')
        self.assertEqual(view['controls'][0]['agent'],'leader')
        self.assertEqual(view['run']['id'],self.run['id'])
        self.assertEqual(view['run']['status'],'started')
        self.assertEqual(self.db.q1('SELECT count(*) FROM runs WHERE task_key=?',(self.run['task'],))[0],1)

    def test_missing_telegram_is_visible_retry_and_final_report_is_not_silent(self):
        self.api('POST',f"/api/run/{self.run['id']}/report",{'status':'failed','reason':'Ведущий завершился',
                 'result':'Сохранены исследования; сводка не подключена.'})
        bot=srv.TelegramBot(self.db,'fixture','https://pult.test')
        self.db.meta_set('tg:artem',None)
        bot.deliver_run_notice(self.record())
        row=self.rows()[0]
        self.assertEqual(row['status'],'retry')
        self.assertIn('не привязан',row['last_error'])
        text=bot.run_notice_text(json.loads(self.record()['payload']))
        self.assertIn('Ведущий завершился',text)
        self.assertIn('сводка не подключена',text)


if __name__=='__main__':
    unittest.main()
