"""The deployment's actual module lists must boot from a clean isolated stage."""
from pathlib import Path
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


class Packaging(unittest.TestCase):
    def test_deploy_lists_produce_importable_server_and_all_page_assets(self):
        root=Path(__file__).resolve().parents[1]
        ps=(root/'deploy/deploy.ps1').read_text(encoding='utf-8')
        sh=(root/'deploy/install.sh').read_text(encoding='utf-8')
        ps_list=re.search(r'\$modules = @\((.*?)\)',ps,re.S).group(1)
        uploaded=re.findall(r'"([A-Za-z0-9_]+\.py)"',ps_list)
        installed=re.search(r'for module in ([^;]+); do',sh).group(1).split()
        self.assertEqual(set(uploaded),set(installed))
        with tempfile.TemporaryDirectory(prefix='pult_p2_deploy_') as folder:
            stage=Path(folder)
            shutil.copy2(root/'server/pult_server.py',stage/'pult_server.py')
            for name in installed:shutil.copy2(root/name,stage/name)
            shutil.copytree(root/'server/static',stage/'static')
            env=dict(os.environ,PYTHONPATH='')
            result=subprocess.run([sys.executable,'-X','utf8',str(stage/'pult_server.py'),'--help'],cwd=stage,
                env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,encoding='utf-8',timeout=15)
            self.assertEqual(result.returncode,0,result.stderr)
            index=(stage/'static/index.html').read_text(encoding='utf-8')
            assets=re.findall(r'(?:src|href)="/static/([^"]+)"',index)
            for rel in assets:self.assertTrue((stage/'static'/rel).is_file(),rel)


if __name__=='__main__':unittest.main()
