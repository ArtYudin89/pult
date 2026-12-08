"""Synthetic subscription observations, never account data."""
from datetime import datetime, timedelta, timezone
import pult_usage as usage


def usage_snapshot():
    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=20)).isoformat()
    records = {p: usage.unknown(p) for p in usage.PROVIDERS}
    records['codex'].update(status='exhausted', fetched_at=now.isoformat(), attempted_at=now.isoformat(),
        source_kind='fixture', source_detail='account/rateLimits/read', model='fixture-model',
        effort='high', metadata_source='orchestra configuration', windows=[{
            'id':'week', 'label':'Fixture week <img src=x onerror="window.usageXSS=true">',
            'window_minutes':10080, 'raw_presence':'present', 'reset_at':(now+timedelta(days=1)).isoformat(),
            'used':{'value':100,'unit':'percent','basis':'source'},
            'remaining':{'value':0,'unit':'percent','basis':'derived'}}],
        credits=[{'label':'Fixture balance', 'unit':'credits', 'balance':0,'unlimited':False,'has_credits':False}])
    records['kimi'].update(status='error', stale=True, fetched_at=old, attempted_at=now.isoformat(),
        source_kind='fixture', source_detail='fixture-only/'+'long-source-'*12,
        error='Fixture source unavailable <script>window.usageXSS=true</script>', windows=[{
            'id':'five', 'label':'Fixture 5h', 'window_minutes':300, 'raw_presence':'present', 'reset_at':None,
            'used':{'value':.25,'unit':'ratio','basis':'source'},
            'remaining':{'value':.75,'unit':'ratio','basis':'derived'}}, {
            'id':'week','label':'Fixture unknown week','window_minutes':10080,
            'raw_presence':'unknown','used':None,'remaining':None,'reset_at':None}])
    return {'version':1,'collecting':False,'providers':list(records.values()),'attempted_at':now.isoformat(),
            'auto_seconds':300,'manual_seconds':60,'stale_seconds':600,
            'task_usage_note':'Fixture: task usage is not measured.'}


def boundary_snapshot():
    """Realistic complements for exact and near-endpoint metrics in both units."""
    snapshot = usage_snapshot()
    for item in snapshot['providers']:
        if item['provider'] not in ('codex','kimi'):
            continue
        ratio = item['provider'] == 'kimi'
        unit, maximum = ('ratio',1) if ratio else ('percent',100)
        values = (0,.000001,.999999,1,None) if ratio else (0,.004,99.999,100,None)
        item['windows'] = []
        for index,value in enumerate(values):
            item['windows'].append({'id':str(index),'label':'Formatting fixture '+str(index),
                'window_minutes':300,'reset_at':None,'raw_presence':'present',
                'remaining':None if value is None else {'value':value,'unit':unit,'basis':'source'},
                'used':None if value is None else {'value':maximum-value,'unit':unit,'basis':'derived'}})
    return snapshot


def visible_qwen_snapshot(with_range=True):
    """Use the real producer, not a hand-maintained approximation of its schema."""
    import time
    import pult_qwen_bridge as bridge
    now=time.time()
    payload={'status':'ok','source_url':'https://chat.qwen.ai/settings/usage-billing',
             'fetched_at':bridge.stamp(now),'remaining_percent':83,
             'reset_text':'Reset in 6 days 1 hour <img src=x onerror="window.usageXSS=true">'}
    if with_range:
        payload['reset_range']={'earliest':bridge.stamp(now+6*86400),'latest':bridge.stamp(now+6*86400+7200)}
    snapshot=usage_snapshot()
    snapshot['providers'][2]=bridge.normalize_visible(payload,now=now)
    return snapshot
