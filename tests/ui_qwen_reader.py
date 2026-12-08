"""Real Chrome cookie/sessionStorage continuity with entirely mocked Qwen pages."""
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright as real_playwright
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import pult_qwen_usage as qwen


class WebSession(unittest.TestCase):
    def test_popup_quota_and_next_browser_read_restore_session(self):
        first=[True]
        with tempfile.TemporaryDirectory(prefix='qwen-fixture-') as folder:
            profile=Path(folder)/'profile'
            @contextmanager
            def fixture_browser():
                with real_playwright() as p:
                    launch=p.chromium.launch_persistent_context
                    def controlled(*args,**kwargs):
                        c=launch(*args,**kwargs)
                        def route(r):
                            u=urlsplit(r.request.url)
                            if r.request.url.startswith(qwen.SOURCE):
                                return r.fulfill(json={'success':True,'data':{'remainingPercent':83}},headers={'Access-Control-Allow-Origin':'*'})
                            if u.hostname=='chat.qwen.ai':
                                if first[0] and u.path!='/quota-fixture':
                                    script="window.open('/quota-fixture')"
                                elif first[0]:
                                    script="document.cookie='fixture_auth=ok; Path=/; Secure';sessionStorage.setItem('fixture_auth','ok');fetch('"+qwen.SOURCE+"')"
                                else:
                                    script="if(document.cookie.includes('fixture_auth=ok')&&sessionStorage.getItem('fixture_auth')==='ok')fetch('"+qwen.SOURCE+"')"
                                return r.fulfill(content_type='text/html',body='<script>'+script+'</script>')
                            return r.abort()
                        c.route('**/*',route)
                        return c
                    with mock.patch.object(p.chromium,'launch_persistent_context',side_effect=controlled):
                        yield p
            with mock.patch('playwright.sync_api.sync_playwright',fixture_browser):
                self.assertEqual(qwen.read_qwen(profile=profile,timeout=8)['windows'][0]['remaining']['value'],83)
                saved=json.loads((Path(folder)/'qwen-web-state.json').read_text(encoding='utf-8'))
                self.assertEqual(saved['session_storage']['fixture_auth'],'ok')
                first[0]=False
                self.assertEqual(qwen.read_qwen(profile=profile,timeout=8)['windows'][0]['remaining']['value'],83)


if __name__=='__main__':unittest.main()
