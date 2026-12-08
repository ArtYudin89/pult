"""Local receiver for the user-installed visible-page Qwen reader."""
from __future__ import annotations
import argparse
from datetime import datetime,timezone
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import threading
import time

from pult_qwen_usage import normalize_qwen,QwenReadError,PAGE

LOCAL=Path(__file__).resolve().parent/'.local'
PORT=47450
ORIGIN=re.compile(r'^chrome-extension://[a-p]{32}$')
LOCK=threading.Lock()


def stamp(value=None):
    return datetime.fromtimestamp(time.time() if value is None else value,timezone.utc).isoformat()


def epoch(value):
    try:
        dt=datetime.fromisoformat(value.replace('Z','+00:00'))
        if dt.tzinfo is None:raise ValueError('timezone')
        return dt.timestamp()
    except (ValueError,TypeError,AttributeError,OverflowError):
        raise QwenReadError('Qwen: неизвестное время чтения или сброса.') from None


def save(path,data):
    temp=path.with_suffix('.tmp')
    temp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    os.replace(temp,path)


def settings(root=LOCAL):
    root=Path(root);root.mkdir(parents=True,exist_ok=True)
    path=root/'qwen-bridge.json'
    with LOCK:
        if path.exists():return json.loads(path.read_text(encoding='utf-8'))
        cfg={'key':secrets.token_urlsafe(32)}
        save(path,cfg)
        return cfg


def normalize_visible(payload,now=None):
    now=time.time() if now is None else now
    if payload.get('source_url')!=PAGE or payload.get('status')!='ok':
        raise QwenReadError('Qwen: видимая недельная квота не найдена; откройте вкладку Agent.')
    fetched=epoch(payload.get('fetched_at'))
    if not -30<=now-fetched<=120:raise QwenReadError('Qwen: устаревшее чтение видимой страницы.')
    item=normalize_qwen({'success':True,'data':{'remainingPercent':payload.get('remaining_percent')}},stamp(fetched))
    item.update(source_kind='qwen_visible_usage',source_detail=PAGE,account_label='Qwen в обычном Chrome',
        note='Видимый недельный Agent-лимит. Процент с экрана; подпись сброса относительная, точное время неизвестно.')
    window=item['windows'][0]
    window['reset_text']=str(payload.get('reset_text') or '')[:100]
    limits=payload.get('reset_range')
    if limits is not None:
        if not isinstance(limits,dict):raise QwenReadError('Qwen: неизвестная подпись сброса.')
        lo,hi=epoch(limits.get('earliest')),epoch(limits.get('latest'))
        if not fetched-60<=lo<hi<=fetched+8*86400 or hi-lo>2*86400+1:
            raise QwenReadError('Qwen: недействительный диапазон сброса.')
        window['reset_range']={'earliest':stamp(lo),'latest':stamp(hi)}
    item['attempted_at']=stamp(now)
    return item


def read_snapshot(root=LOCAL,now=None):
    now=time.time() if now is None else now
    path=Path(root)/'qwen-visible-usage.json'
    try:
        with LOCK:item=json.loads(path.read_text(encoding='utf-8'))
    except (OSError,ValueError):raise QwenReadError('Qwen: ожидается расширение в обычном Chrome и открытая страница использования.') from None
    if item.get('status') not in ('ok','exhausted') or not -30<=now-epoch(item.get('fetched_at'))<=150:
        raise QwenReadError('Qwen: видимая страница недоступна или данные старше150с; обновите вкладку использования.')
    return item


def start(root=LOCAL,port=PORT):
    root=Path(root);cfg=settings(root)
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def answer(self,status,data):
            body=json.dumps(data,ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type','application/json; charset=utf-8')
            self.send_header('Content-Length',str(len(body)))
            if ORIGIN.fullmatch(self.headers.get('Origin','')):
                self.send_header('Access-Control-Allow-Origin',self.headers['Origin'])
                self.send_header('Access-Control-Allow-Headers','Content-Type, X-Pult-Qwen-Bridge')
                self.send_header('Access-Control-Allow-Methods','POST, OPTIONS')
            self.end_headers();self.wfile.write(body)
        def do_OPTIONS(self):
            self.answer(200 if ORIGIN.fullmatch(self.headers.get('Origin','')) else 403,{'ok':True})
        def do_POST(self):
            if (self.path!='/qwen/usage' or not ORIGIN.fullmatch(self.headers.get('Origin','')) or
                not secrets.compare_digest(self.headers.get('X-Pult-Qwen-Bridge',''),cfg['key'])):
                return self.answer(403,{'error':'source_not_paired'})
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=8192:return self.answer(413,{'error':'invalid_size'})
                payload=json.loads(self.rfile.read(length))
                if not isinstance(payload,dict):raise ValueError('payload')
                with LOCK:
                    if payload.get('status')=='unavailable':
                        path=root/'qwen-visible-usage.json'
                        old=json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'provider':'qwen'}
                        old.update(status='error',stale=True,attempted_at=stamp(),error='Видимая квота Qwen недоступна.')
                        save(path,old)
                    else:
                        save(root/'qwen-visible-usage.json',normalize_visible(payload))
                self.answer(200,{'ok':True})
            except (ValueError,TypeError,QwenReadError):self.answer(400,{'error':'invalid_quota'})
    server=http.server.ThreadingHTTPServer(('127.0.0.1',port),Handler)
    threading.Thread(target=server.serve_forever,name='qwen-visible-bridge',daemon=True).start()
    return server


def prepare(root=LOCAL):
    root=Path(root);cfg=settings(root)
    source=Path(__file__).resolve().parent/'browser/qwen-usage'
    folder=root/'qwen-extension';folder.mkdir(exist_ok=True)
    for name in ('manifest.json','background.js','content.js','popup.html','popup.js'):
        shutil.copy2(source/name,folder/name)
    save(folder/'bridge-config.json',cfg)
    return folder


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=['prepare','serve'])
    args=p.parse_args()
    if args.action=='prepare':
        print(json.dumps({'folder':str(prepare()),'reads':'Qwen usage page','writes':'127.0.0.1:47450'},ensure_ascii=False))
    else:
        server=start()
        print('Qwen visible-page receiver: 127.0.0.1:47450',flush=True)
        try:
            while True:time.sleep(30)
        finally:server.shutdown();server.server_close()


if __name__=='__main__':main()
