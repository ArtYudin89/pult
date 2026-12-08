"""Read subscription quota without model calls and enforce quota-share budgets.

Codex: official account/rateLimits/read RPC. Kimi: the official CLI's usage reader.
Token counts and unknown values cannot substitute for subscription quota.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import queue
import subprocess
import threading
import time

import pult_runner as runner


class BudgetError(RuntimeError):
    def __init__(self, message, *, code="source_unavailable", provider=None, observation=None):
        super().__init__(message)
        self.code = code
        self.provider = provider
        self.observation = observation


def number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise BudgetError(label + ': нет числового значения')
    return value


def codex_rpc(cfg):
    command = runner.program(cfg, 'codex') if cfg.get('codex') else [runner.find_codex()]
    proc = subprocess.Popen([*command, 'app-server', '--listen', 'stdio://'], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding='utf-8',
                            env=runner.child_env(), **({'creationflags': runner.NO_WINDOW} if os.name == 'nt' else {}))
    messages = queue.Queue()

    def receive():
        for line in proc.stdout:
            try:
                message = json.loads(line)
                if isinstance(message, dict):
                    messages.put(message)
            except ValueError:
                pass
        messages.put(None)

    thread = threading.Thread(target=receive, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20

    def request(ident, method, params=None):
        proc.stdin.write(json.dumps({'id': ident, 'method': method, 'params': params or {}}) + '\n')
        proc.stdin.flush()
        while True:
            if time.monotonic() >= deadline:
                raise BudgetError('Codex: истекло время чтения лимитов')
            try:
                message = messages.get(timeout=max(.01, deadline-time.monotonic()))
            except queue.Empty:
                raise BudgetError('Codex: истекло время чтения лимитов') from None
            if message is None:
                raise BudgetError('Codex: процесс чтения лимитов завершился')
            if message.get('id') == ident:
                if 'error' in message:
                    raise BudgetError('Codex: ошибка чтения лимитов, RPC ' + str(message['error'].get('code')))
                return message.get('result') or {}

    try:
        request(1, 'initialize', {'clientInfo': {'name': 'pult-budget', 'version': '1'}})
        proc.stdin.write('{"method":"initialized"}\n')
        proc.stdin.flush()
        account = request(2, 'account/read').get('account') or {}
        if account.get('type') not in ('chatgpt', 'chatgptAuthTokens'):
            raise BudgetError('Codex: нужен вход по подписке ChatGPT')
        identity = hashlib.sha256(json.dumps({k: account.get(k) for k in ('type', 'email', 'id')}, sort_keys=True).encode()).hexdigest()[:16]
        return identity, request(3, 'account/rateLimits/read')
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
        thread.join(timeout=1)
        proc.stdin.close()
        proc.stdout.close()


def codex_week(identity, payload):
    buckets = payload.get('rateLimitsByLimitId') or {'codex': payload.get('rateLimits')}
    windows = {}
    for bucket, limits in buckets.items():
        for slot in ('primary', 'secondary'):
            window = (limits or {}).get(slot) or {}
            if window.get('windowDurationMins') == 10080:
                windows[f'{identity}/{bucket}/{slot}'] = {'used': window.get('usedPercent'), 'reset': window.get('resetsAt')}
    if not windows:
        raise BudgetError('Codex: источник не вернул недельное окно')
    return windows


def kimi_week(cfg):
    import pult_usage
    try:
        item = pult_usage.read_kimi()
    except pult_usage.SourceError as exc:
        raise BudgetError('Kimi: ' + str(exc)) from None
    window = next((w for w in item['windows'] if w['window_minutes'] == WEEK_MINUTES), {})
    used = window.get('used')
    if used is None:
        raise BudgetError('Kimi: подписка не предоставляет недельный показатель; месячный не заменяет недельный')
    ratio = number(used['value'], 'Kimi used_ratio')
    try:
        reset = reset_epoch(window.get('reset_at'))
    except BudgetError:
        raise BudgetError('Kimi: неизвестно время сброса недельного окна') from None
    return {'configured-cli-login': {'used': ratio*100, 'reset': reset}}


def read_week(cfg, provider):
    try:
        if provider == 'codex':
            return codex_week(*codex_rpc(cfg))
        if provider == 'kimi':
            return kimi_week(cfg)
        raise BudgetError(provider+': проверяемый источник недельного расхода не подключён')
    except BudgetError:
        raise
    except Exception as exc:
        # Do not expose auth files, response bodies, URLs with credentials or CLI output.
        raise BudgetError(provider+': недельный расход недоступен ('+type(exc).__name__+')') from None


def observe(previous, windows, budget, ceiling, now=None):
    """One provider's meters; never sum percentages of different accounts/buckets."""
    now = time.time() if now is None else now
    number(budget, 'Бюджет')
    if budget <= 0:
        raise BudgetError('Бюджет должен быть положительным')
    if not windows or (previous and set(previous['windows']) != set(windows)):
        raise BudgetError('Изменился аккаунт или набор недельных окон; контроль бюджета прерван')
    result = {'checked_at': now, 'windows': {}}
    for key, sample in windows.items():
        used, reset = number(sample.get('used'), 'Расход недели'), number(sample.get('reset'), 'Сброс недели')
        if not 0 <= used <= 100 or reset <= now:
            raise BudgetError('Недельный показатель недействителен или устарел')
        before = (previous or {}).get('windows', {}).get(key)
        if before and (before['reset'] != reset or used < before['used']):
            raise BudgetError('Недельное окно сброшено или пересчитано; нужна новая заявка с новым исходным значением')
        start = before['start'] if before else used
        spent = used-start
        if spent+1e-9 >= budget:
            raise BudgetError(f'Исчерпан бюджет — {spent:g}% из {budget:g}% недели')
        if used >= ceiling:
            raise BudgetError(f'Расход недели {used:g}% достиг потолка {ceiling:g}%')
        result['windows'][key] = {'start': start, 'used': used, 'spent': spent, 'reset': reset}
    return result


WEEK_MINUTES = 7*24*60


def calendar_month_minutes(reset):
    """Calendar month ending at the supplied reset; explicitly an inferred duration."""
    import calendar
    from datetime import datetime, timezone
    end = datetime.fromtimestamp(reset, timezone.utc)
    year, month = (end.year-1,12) if end.month == 1 else (end.year,end.month-1)
    start = end.replace(year=year,month=month,day=min(end.day,calendar.monthrange(year,month)[1]))
    return (end-start).total_seconds()/60


def reset_epoch(value):
    from datetime import datetime
    if isinstance(value,(int,float)) and not isinstance(value,bool):
        return number(value,'Сброс лимита')
    try:
        date = datetime.fromisoformat(value.replace('Z','+00:00'))
        if date.tzinfo is None:raise ValueError('timezone')
        return date.timestamp()
    except (ValueError,TypeError,AttributeError,OverflowError):
        raise BudgetError('Источник не сообщил время сброса лимита') from None


def share_from_record(provider, identity, item):
    if item.get('status') not in ('ok','exhausted') or item.get('stale'):
        raise BudgetError(provider+': свежий источник квоты недоступен')
    samples = {}
    for w in item.get('windows',[]):
        used = w.get('used')
        # Omitted secondary windows are unknown, not additional zero-valued quotas.
        if not used and w.get('raw_presence') == 'unknown':continue
        if not isinstance(used,dict):raise BudgetError(provider+': неизвестен расход окна '+w['id'])
        value = number(used.get('value'),provider+' used')
        if used.get('unit') == 'ratio':value *= 100
        elif used.get('unit') != 'percent':raise BudgetError(provider+': неизвестная единица квоты')
        interval = w.get('reset_range') if provider == 'qwen' and w.get('reset_at') is None else None
        if interval:
            interval = {'earliest':reset_epoch(interval.get('earliest')),'latest':reset_epoch(interval.get('latest'))}
            if not interval['earliest'] < interval['latest']:raise BudgetError('Qwen: недействительный диапазон сброса')
            reset = interval['latest']
        else:
            reset = reset_epoch(w.get('reset_at'))
        minutes = w.get('window_minutes')
        basis = 'source_window'
        if minutes is None and provider == 'kimi' and w['id'] in ('monthTotal','monthCode'):
            minutes,basis = calendar_month_minutes(reset),'calendar_month_before_reset'
        minutes = number(minutes,provider+' длительность окна')
        bucket = w['id'].rsplit(':',1)[0] if provider == 'codex' else 'subscription'
        samples[provider+'/'+identity+'/'+w['id']] = {
            'provider':provider, 'account':provider+'/'+identity+'/'+bucket, 'label':w.get('label') or w['id'],
            'used':value, 'reset':reset, 'reset_range':interval, 'window_minutes':minutes, 'duration_basis':basis}
    if not any(x['window_minutes'] >= WEEK_MINUTES for x in samples.values()):
        raise BudgetError(provider+': нет длинного окна для пересчёта недельной доли')
    return samples


def read_share(cfg, provider):
    """Same native sources as the display collector; only configured logins are read."""
    import pult_usage
    try:
        if provider == 'codex':
            identity, payload = codex_rpc(cfg)
            return share_from_record(provider,identity,pult_usage.normalize_codex(payload))
        if provider == 'kimi':
            # Let the official CLI refresh its own OAuth session. A copied
            # access token can expire while the subscribed CLI remains usable.
            return share_from_record(provider,'configured-cli-login',pult_usage.read_kimi())
        if provider == 'qwen':
            return share_from_record(provider,'configured-web-profile',pult_usage.read_qwen())
        if provider == 'cc':
            from pult_claude_meter import observation
            native = cfg.get('claude_quota_file')
            item = observation(Path(native) if native else None,
                               require_native=cfg.get('claude_require_native', False))
            return share_from_record(provider, pult_usage.claude_pro_identity(), item)
        raise BudgetError(provider+': автоматический источник квоты ещё не подключён; запуск запрещён')
    except BudgetError:
        raise
    except pult_usage.SourceError as exc:
        raise BudgetError(provider+': '+str(exc)) from None
    except Exception as exc:
        raise BudgetError(provider+': квота недоступна ('+type(exc).__name__+')') from None


def observe_share(previous, samples, budget, ceiling, now=None):
    """One total pool. Nested windows share a meter; independent account pools add."""
    now = time.time() if now is None else now
    if number(budget,'Бюджет') <= 0:raise BudgetError('Бюджет должен быть положительным')
    number(ceiling,'Потолок')
    before = (previous or {}).get('windows',{})
    archived = (previous or {}).get("archived_accounts", {})
    retired = {item["provider"] for item in archived.values()}
    if not samples:raise BudgetError('Нет источников бюджета')
    if retired.intersection(sample["provider"] for sample in samples.values()):
        raise BudgetError("Архивный источник цепочки нельзя открыть заново", code="source_changed")
    for provider in {x['provider'] for x in before.values()}:
        old = {k for k,x in before.items() if x['provider'] == provider}
        new = {k for k,x in samples.items() if x['provider'] == provider}
        if old != new:
            raise BudgetError('Изменился аккаунт или набор окон '+provider+'; нужна новая заявка',
                              code="source_changed", provider=provider)
    result = {'policy':'weekly_share_v1','checked_at':now,'windows':{},'accounts':{},'spent':0,'budget':budget}
    if archived:
        result["archived_accounts"] = archived
    limits = []
    for key, sample in samples.items():
        used,reset = number(sample.get('used'),'Расход'),number(sample.get('reset'),'Сброс')
        minutes = number(sample.get('window_minutes'),'Длительность окна')
        if not 0 <= used <= 100 or reset <= now or minutes <= 0:
            raise BudgetError('Показатель квоты недействителен или устарел')
        old = before.get(key)
        long = minutes >= WEEK_MINUTES
        claude_short = sample['provider'] == 'cc' and minutes == 300
        if (long or claude_short) and old:
            interval,prior = sample.get('reset_range'),old.get('reset_range')
            changed = old['reset'] != reset
            if interval and prior:
                lo,hi = max(interval['earliest'],prior['earliest']),min(interval['latest'],prior['latest'])
                changed = lo>=hi
                sample = dict(sample,reset_range={'earliest':lo,'latest':hi},reset=hi)
            elif (changed and sample['provider'] == 'codex' and not interval and not prior
                  and old['reset'] > now and abs(reset-old['reset']) <= 1):
                # The official Codex endpoint has returned adjacent epoch
                # seconds for the same window. Keep the original anchor so
                # quantization cannot stop work or gradually slide the window.
                # The raw value remains evidence; spend/baseline guards stay.
                sample = dict(sample,source_reset=reset,reset=old['reset'])
                changed = False
            if changed or old['window_minutes'] != minutes or used < old['used']:
                raise BudgetError('Окно исходного бюджета сброшено или пересчитано; нужна новая заявка',
                                  code="source_changed", provider=sample["provider"])
        start = old['start'] if old and (long or claude_short) else used
        native_spent = used-start if long or claude_short else 0
        equivalent = native_spent*minutes/WEEK_MINUTES if long else 0
        result['windows'][key] = dict(sample,start=start,native_spent=native_spent,weekly_spent=equivalent,
                                      native_budget=budget*WEEK_MINUTES/minutes if long else 25 if claude_short else None)
        if sample['provider'] == 'cc' and native_spent >= (5 if long else 25):
            limits.append((sample['provider'], sample['label'], False))
        if used >= (ceiling if long else 100):
            limits.append((sample["provider"], sample["label"], used >= 100))
        if long:
            account = sample['account']
            result['accounts'][account] = max(result['accounts'].get(account,0),equivalent)
    result['spent'] = sum(result['accounts'].values()) + sum(item["spent"] for item in archived.values())
    if result['spent']+1e-9 >= budget:
        raise BudgetError(f"Исчерпан общий бюджет — {result['spent']:g}% из {budget:g}% условной недели",
                          code="task_budget_exhausted", observation=result)
    if limits:
        provider, label, _ = limits[0]
        provider_ids = {item[0] for item in limits}
        exhausted = len(provider_ids) == 1 and any(item[2] for item in limits)
        code = "provider_exhausted" if exhausted else "source_ceiling"
        raise BudgetError(provider + ": достигнут предел источника " + label,
                          code=code, provider=provider if exhausted else None, observation=result)
    return result


def freeze_exhausted_source(observation, provider, budget, now=None):
    """Keep the exhausted provider's observed spend, including after a relay."""
    now = time.time() if now is None else now
    if observation.get("policy") != "weekly_share_v1" or observation.get("budget") != budget:
        raise BudgetError("Исходный общий бюджет изменился", code="source_changed")
    if not observation.get("windows") or observation.get("spent", budget) + 1e-9 >= budget:
        raise BudgetError("Исчерпан общий бюджет", code="task_budget_exhausted")
    failed = {key: row for key, row in observation["windows"].items() if row["provider"] == provider}
    if not failed or not any(row["used"] >= 100 for row in failed.values()):
        raise BudgetError("Исчерпание источника не подтверждено", code="source_unavailable")
    if any(row["window_minutes"] >= WEEK_MINUTES and row["reset"] <= now for row in failed.values()):
        raise BudgetError("Окно исходного ресурса уже сброшено", code="source_changed")
    previous = dict(observation, windows={key: row for key, row in observation["windows"].items()
                                         if row["provider"] != provider})
    archived = dict(observation.get("archived_accounts", {}))
    failed_accounts = {row["account"] for row in failed.values() if row["window_minutes"] >= WEEK_MINUTES}
    if not failed_accounts or failed_accounts.intersection(archived):
        raise BudgetError("Нельзя повторно архивировать исходный ресурс", code="source_changed")
    for key in failed_accounts:
        archived[key] = {"provider": provider, "spent": observation["accounts"][key]}
    previous["archived_accounts"] = archived
    return previous


def carry_exhausted_source(observation, provider, replacement, budget, ceiling, now=None):
    """Freeze the exhausted provider's spend before adding an independently read replacement."""
    previous = freeze_exhausted_source(observation, provider, budget, now)
    replacements = {row["provider"] for row in replacement.values()} - {provider}
    retained = {row["provider"] for row in previous["windows"].values()}
    # A successor cannot treat an old live window as a fresh observation.
    if len(replacements - retained) != 1:
        raise BudgetError("Нет одного свежего разрешённого ресурса для передачи", code="source_unavailable")
    return observe_share(previous, replacement, budget, ceiling, now=now)
