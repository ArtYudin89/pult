"""Paired loopback receiver: no real browser account or outgoing connection."""
from datetime import datetime,timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from urllib.request import Request,build_opener,ProxyHandler
from urllib.error import HTTPError
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import pult_qwen_bridge as bridge


class Receiver(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='qwen-bridge-')
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.server=bridge.start(self.root,0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url='http://127.0.0.1:'+str(self.server.server_port)+'/qwen/usage'
        self.key=bridge.settings(self.root)['key']
        self.now=datetime.now(timezone.utc).timestamp()
        self.payload={'status':'ok','source_url':bridge.PAGE,'remaining_percent':83,'fetched_at':bridge.stamp(self.now),
            'reset_text':'Сброс через6дн3ч','reset_range':{'earliest':bridge.stamp(self.now+500000),'latest':bridge.stamp(self.now+507200)}}

    def post(self,payload,key=None,origin='chrome-extension://'+'a'*32):
        req=Request(self.url,data=json.dumps(payload).encode(),headers={'Content-Type':'application/json',
            'X-Pult-Qwen-Bridge':self.key if key is None else key,'Origin':origin})
        with build_opener(ProxyHandler({})).open(req,timeout=5) as r:return r.status,json.loads(r.read())

    def test_paired_visible_read_preserves_source_and_approximate_reset(self):
        self.assertEqual(self.post(self.payload),(200,{'ok':True}))
        item=bridge.read_snapshot(self.root)
        w=item['windows'][0]
        self.assertEqual(w['remaining']['value'],83)
        self.assertEqual(w['used']['value'],17)
        self.assertIsNone(w['reset_at'])
        self.assertEqual(w['reset_range'],self.payload['reset_range'])
        self.assertEqual(item['source_kind'],'qwen_visible_usage')
        self.assertNotIn(self.key,json.dumps(item))

    def test_unpaired_web_origin_and_missing_secret_cannot_write(self):
        for kwargs in ({'key':'wrong'},{'origin':'https://chat.qwen.ai'},{'origin':'https://attacker.test'}):
            with self.assertRaises(HTTPError) as error:self.post(self.payload,**kwargs)
            self.assertEqual(error.exception.code,403)
        self.assertFalse((self.root/'qwen-visible-usage.json').exists())

    def test_explicit_exhaustion_is_a_fresh_successful_observation(self):
        self.post(dict(self.payload,remaining_percent=0))
        item=bridge.read_snapshot(self.root)
        self.assertEqual(item['status'],'exhausted')
        self.assertFalse(item['stale'])
        self.assertEqual(item['windows'][0]['remaining']['value'],0)

    def test_unknown_not_zero_and_old_data_not_fresh(self):
        for value in (None,False,-1,101):
            with self.assertRaises(HTTPError):self.post(dict(self.payload,remaining_percent=value))
        self.post(self.payload)
        with self.assertRaises(bridge.QwenReadError):bridge.read_snapshot(self.root,self.now+151)

    def test_unavailable_page_preserves_old_quota_as_error(self):
        self.post(self.payload)
        self.post({'status':'unavailable','error':'quota_not_visible'})
        old=json.loads((self.root/'qwen-visible-usage.json').read_text(encoding='utf-8'))
        self.assertEqual(old['windows'][0]['remaining']['value'],83)
        self.assertTrue(old['stale'])
        with self.assertRaises(bridge.QwenReadError):bridge.read_snapshot(self.root)

    def test_extension_preparation_does_not_put_pair_key_in_public_sources(self):
        folder=bridge.prepare(self.root)
        manifest=json.loads((folder/'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['permissions'],['alarms','storage'])
        self.assertNotIn('cookies',json.dumps(manifest))
        self.assertNotIn('google',json.dumps(manifest))
        for name in ('content.js','background.js','popup.html','popup.js'):
            self.assertNotIn(self.key,(folder/name).read_text(encoding='utf-8'))


if __name__=='__main__':unittest.main()
