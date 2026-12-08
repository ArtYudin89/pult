"""Read Qwen's Agent weekly quota from the user's ordinary Chrome usage page.

The website's entitlement endpoint does not accept the CLI OAuth token. This
default reader consumes the paired extension's visible-page observation. Explicit
profile diagnostics can capture the official endpoint, but automated Google login
is not part of normal reading. No prompts, resets or billing changes are submitted.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import sys
import threading
import time
from urllib.parse import urlsplit

PAGE = 'https://chat.qwen.ai/settings/usage-billing'
SOURCE = 'https://sg-entitlement.qwen.com/api/entitlement/agent/usage'
LOCAL = Path(__file__).resolve().parent/'.local'
LOCK = threading.Lock()


class QwenReadError(RuntimeError):
    pass


def _save_web_state(context, path, source_page=None):
    saved = context.storage_state()
    def owned(host):
        host = host.lstrip('.')
        return host in ('qwen.ai','qwen.com') or host.endswith(('.qwen.ai','.qwen.com'))
    # An OAuth popup can visit another identity provider. Keep only Qwen's
    # own app state, never the identity provider's browser state.
    saved['cookies'] = [x for x in saved.get('cookies',[]) if owned(x.get('domain',''))]
    saved['origins'] = [x for x in saved.get('origins',[]) if owned(urlsplit(x.get('origin','')).hostname or '')]
    pages = [pg for pg in context.pages if urlsplit(pg.url).hostname == 'chat.qwen.ai']
    pg = source_page if source_page in pages else (pages[-1] if pages else None)
    if pg:
        saved['session_storage'] = pg.evaluate('Object.fromEntries(Object.entries(sessionStorage))')
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(saved),encoding='utf-8')
    os.replace(temp,path)


def normalize_qwen(payload, fetched_at=None):
    if not isinstance(payload, dict) or payload.get('success') is not True:
        raise QwenReadError('Qwen: нужен действующий веб-вход для чтения квоты.')
    data = payload.get('data')
    if not isinstance(data, dict):
        raise QwenReadError('Qwen: неизвестная форма ответа квоты.')
    remaining = data.get('remainingPercent')
    if isinstance(remaining, bool) or not isinstance(remaining, (int, float)) or not math.isfinite(remaining) or not 0 <= remaining <= 100:
        raise QwenReadError('Qwen: источник не вернул корректный остаток; ноль не подставлен.')
    reset = data.get('resetAt')
    reset_at = None
    if isinstance(reset, (int, float)) and not isinstance(reset, bool) and math.isfinite(reset) and reset > 0:
        try:
            # The official UI subtracts Date.now(): resetAt is milliseconds.
            reset_at = datetime.fromtimestamp(reset/1000, timezone.utc).isoformat()
        except (ValueError, OverflowError, OSError):
            pass
    stamp = fetched_at or datetime.now(timezone.utc).isoformat()
    used = float(Decimal('100')-Decimal(str(remaining)))
    if remaining > 0 and used == 100:
        used = math.nextafter(100.0,0.0)
    return {'provider':'qwen', 'account_label':'Qwen веб-вход', 'model':None, 'effort':None,
            'metadata_source':None, 'status':'exhausted' if remaining == 0 else 'ok', 'stale':False, 'fetched_at':stamp,
            'source_at':None, 'attempted_at':stamp, 'source_kind':'qwen_web_entitlement',
            'source_detail':SOURCE, 'error':None,
            'note':'Общий недельный лимит Qwen Code, Agent Mode, Coder и Deep Research. Видео отдельно.',
            'windows':[{'id':'agent_weekly', 'label':'Неделя: Agent / Qwen Code', 'window_minutes':10080,
                        'raw_presence':'present', 'remaining':{'value':remaining,'unit':'percent','basis':'source'},
                        'used':{'value':used,'unit':'percent','basis':'derived'}, 'reset_at':reset_at}],
            'credits':None, 'session_usage':None}


def read_qwen(*, login=False, profile=None, timeout=None):
    """A fresh page read; failures let UsageCollector retain an explicitly stale record."""
    if not login and profile is None:
        from pult_qwen_bridge import read_snapshot
        return read_snapshot()
    from playwright.sync_api import sync_playwright
    profile = Path(profile or os.environ.get('PULT_QWEN_PROFILE') or LOCAL/'qwen-web-profile')
    profile.mkdir(parents=True, exist_ok=True)
    state_path = profile.parent/'qwen-web-state.json'
    seconds = timeout if timeout is not None else (3600 if login else 35)
    result, error, source_pages = [], [], []

    def capture(response):
        parts = urlsplit(response.url)
        if (parts.scheme, parts.hostname, parts.path) != ('https','sg-entitlement.qwen.com','/api/entitlement/agent/usage'):
            return
        if response.request.method != 'GET':
            return
        try:
            result.append(normalize_qwen(response.json()))
            try:
                source_pages.append(response.request.frame.page)
            except Exception:
                pass
        except QwenReadError as exc:
            error.append(str(exc))
        except Exception:
            error.append('Qwen: ответ источника не удалось прочитать.')

    with LOCK:
        try:
            with sync_playwright() as p:
                context = p.chromium.launch_persistent_context(str(profile),channel='chrome',headless=not login,chromium_sandbox=True,
                    viewport={'width':1100,'height':850})
                try:
                    # Qwen may keep login in session cookies/storage. A separate
                    # app-owned state file preserves those across short reads.
                    # Never export it to Pult, logs or the usage snapshot.
                    if state_path.exists():
                        saved = json.loads(state_path.read_text(encoding='utf-8'))
                        context.add_cookies(saved.get('cookies', []))
                        origin = next((x for x in saved.get('origins', []) if x.get('origin') == 'https://chat.qwen.ai'), {})
                        values = {x['name']:x['value'] for x in origin.get('localStorage', [])}
                        session = saved.get('session_storage', {})
                        context.add_init_script('if(location.origin==="https://chat.qwen.ai"){'+
                            'for(const [k,v] of Object.entries('+json.dumps(values)+'))localStorage.setItem(k,v);'+
                            'for(const [k,v] of Object.entries('+json.dumps(session)+'))sessionStorage.setItem(k,v);}')
                    context.on('response',capture)
                    page = context.pages[0] if context.pages else context.new_page()
                    page.goto(PAGE,wait_until='domcontentloaded',timeout=45000)
                    deadline = time.monotonic()+seconds
                    while not result and time.monotonic() < deadline:
                        page.wait_for_timeout(250)
                    if not result:
                        raise QwenReadError(error[-1] if error else 'Qwen: вход не подтверждён или страница не вернула квоту; выполните pult_qwen_usage.py login.')
                    _save_web_state(context,state_path,source_pages[-1] if source_pages else None)
                    return result[-1]
                finally:
                    try:
                        if login and not result:
                            _save_web_state(context,state_path)
                    finally:
                        context.close()
        except QwenReadError:
            raise
        except Exception as exc:
            # Browser exceptions can contain profiles, command lines or response text.
            raise QwenReadError('Qwen: чтение браузером недоступно ('+type(exc).__name__+').') from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('login','read'))
    parser.add_argument('--profile')
    args = parser.parse_args()
    try:
        item = read_qwen(login=args.action=='login',profile=args.profile)
        LOCAL.mkdir(exist_ok=True)
        (LOCAL/'qwen-usage-latest.json').write_text(json.dumps(item,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        print(json.dumps(item,ensure_ascii=False,indent=2))
        return 0
    except QwenReadError as exc:
        print(json.dumps({'provider':'qwen','status':'unavailable','error':str(exc)},ensure_ascii=False))
        return 1


if __name__ == '__main__':
    sys.exit(main())
