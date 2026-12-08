"""Validate public quota data and controls with a temporary local Pult server."""
from copy import deepcopy
import unittest
from test_pult import Base, cli
from usage_fixture import usage_snapshot, visible_qwen_snapshot


class UsageAPI(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seed_tasks([])

    def setUp(self):
        task = self.api('POST','/api/task',{'project':'lab','title':'Isolated usage API'})['task']
        self.run = self.api('POST',f"/api/task/{task['key']}/run",{'executor':'claude','message':'Fixture only'},who='artem')['run']
        self.api('POST','/api/runner/poll',{'engine':'orchestra','busy':False,'wait':0})
        self.endpoint = f"/api/run/{self.run['id']}/orchestra"
        self.control = f"/api/run/{self.run['id']}/control"
        self.addCleanup(self.stop_run)

    def stop_run(self):
        if self.api('GET',self.endpoint)['run']['status'] in ('started','working','blocked'):
            self.api('POST',f"/api/run/{self.run['id']}/report",{'status':'stopped'})

    def report(self, value):
        return self.api('POST',self.endpoint,{'snapshot':{'phase':'working','agents':[],'usage':value}})

    def test_actual_qwen_producer_roundtrip_and_strict_optional_reset_range(self):
        for with_range in (False,True):
            snapshot=visible_qwen_snapshot(with_range)
            self.report(snapshot)
            self.assertEqual(self.api('GET',self.endpoint)['snapshot']['usage'],snapshot)
            self.assertIsNone(snapshot['providers'][2]['windows'][0]['reset_at'])
        invalid=[]
        for value in (False,[],{}, {'earliest':None,'latest':None},
                      {'earliest':'2030-01-02T00:00:00Z','latest':'2030-01-01T00:00:00Z'},
                      {'earliest':'2030-01-01','latest':'2030-01-02'},
                      {'earliest':'bad','latest':'2030-01-02T00:00:00Z'},
                      {'earliest':'2030-01-01T00:00:00Z','latest':'2030-01-02T00:00:00Z','token':'fixture'}):
            snapshot=visible_qwen_snapshot()
            snapshot['providers'][2]['windows'][0]['reset_range']=value
            invalid.append(snapshot)
        for value in (False,201*'x'):
            snapshot=visible_qwen_snapshot()
            snapshot['providers'][2]['windows'][0]['reset_text']=value
            invalid.append(snapshot)
        for index,snapshot in enumerate(invalid):
            with self.subTest(index=index):
                with self.assertRaises(cli.PultError) as raised:self.report(snapshot)
                self.assertEqual(raised.exception.status,400)

    def test_roundtrip_null_zero_units_error_and_control_permissions(self):
        snapshot = usage_snapshot()
        self.report(snapshot)
        self.assertEqual(self.api('GET',self.endpoint)['snapshot']['usage'],snapshot)
        with self.assertRaises(cli.PultError) as raised:
            self.api('POST',self.control,{'kind':'usage_refresh'})
        self.assertEqual(raised.exception.status,403)
        result = self.api('POST',self.control,{'kind':'usage_refresh'},who='artem')
        self.assertEqual(result['status'],'pending')
        self.assertEqual(self.api('GET',self.endpoint)['controls'][0]['kind'],'usage_refresh')
        self.stop_run()
        self.assertEqual(self.api('GET',self.endpoint)['snapshot']['usage'],snapshot)
        with self.assertRaises(cli.PultError) as raised:
            self.api('POST',self.control,{'kind':'usage_refresh'},who='artem')
        self.assertEqual(raised.exception.status,409)

    def test_reject_unknown_auth_fields_types_duplicates_and_invalid_numbers(self):
        valid = usage_snapshot()
        invalid = []
        for key, value in [('token','fixture-not-a-secret'),('providers',{}),('version',True),('collecting',1)]:
            sample=deepcopy(valid); sample[key]=value; invalid.append(sample)
        for key, value in [('cookies',{}),('status','invented'),('fetched_at','yesterday'),('stale','yes')]:
            sample=deepcopy(valid); sample['providers'][0][key]=value; invalid.append(sample)
        sample=deepcopy(valid); sample['providers'].append(deepcopy(sample['providers'][0])); invalid.append(sample)
        for value in (-1,101,True,'0',float('nan'),float('inf')):
            sample=deepcopy(valid); sample['providers'][0]['windows'][0]['remaining']['value']=value; invalid.append(sample)
        for sample in invalid:
            with self.subTest(sample=invalid.index(sample)):
                with self.assertRaises(cli.PultError) as raised:
                    self.report(sample)
                self.assertEqual(raised.exception.status,400)
        self.report(valid)


if __name__ == '__main__':
    unittest.main()
