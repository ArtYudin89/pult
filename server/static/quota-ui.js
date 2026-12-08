/* Presentation of native subscription windows. No collection or account access. */
(() => {
  'use strict';
  const names = {codex:'Codex',kimi:'Kimi',qwen:'Qwen',factory:'Factory',claude:'Claude',google:'Google / Antigravity',zai:'z.ai (GLM)'};
  const esc = value => String(value == null ? '' : value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const stamp = value => { const d=new Date(value); return value && Number.isFinite(d.getTime()) ? d.toLocaleString() : 'нет данных'; };
  const percent = metric => {
    if (!metric || typeof metric.value !== 'number' || !Number.isFinite(metric.value)) return null;
    const value=metric.unit === 'ratio' ? metric.value*100 : metric.unit === 'percent' ? metric.value : NaN;
    return value >= 0 && value <= 100 ? value : null;
  };
  function number(value, approximate=false) {
    if (value == null) return 'нет данных';
    const fmt=x=>x.toLocaleString(undefined,{maximumFractionDigits:2});
    const text=value > 0 && value < .01 ? '<'+fmt(.01) : value > 99.99 && value < 100 ? '>'+fmt(99.99) : fmt(value);
    return (approximate ? '≈' : '')+text+'%';
  }
  function metric(value, approximate) {
    if (!value || value.value == null) return 'нет данных';
    const p=percent(value);
    const text=p == null ? (typeof value.value === 'number' && Number.isFinite(value.value) ? String(value.value)+' '+(value.unit || '') : 'нет данных') : number(p,approximate);
    return esc(text)+' <span class="orch-basis">('+(value.basis === 'derived' ? 'вычислено' : 'источник')+(value.unit === 'ratio' ? '; из доли 0–1' : '')+')</span>';
  }
  const ageOf = item => {const at=Date.parse(item.source_at || item.fetched_at);return Number.isFinite(at) ? Math.max(0,(Date.now()-at)/1000) : null;};
  function fresh(item,snapshot) {
    const age=ageOf(item);
    return !item.stale && snapshot.source_online !== false && age !== null && age <= (snapshot.stale_seconds || 600) && ['ok','exhausted'].includes(item.status);
  }
  const toneOf = value => value == null ? 'unknown' : value <= 10 ? 'critical' : value <= 30 ? 'warn' : 'good';
  const toneLabel = {good:'Есть запас',warn:'Стоит экономить',critical:'Мало остатка',unknown:'Нужно проверить'};
  function classify(item,snapshot) {
    const windows=item.windows || [], groups=new Map();
    for (const w of windows) {
      // Antigravity explicitly labels independent model groups; never pool them.
      const label=String(w.label || w.id || 'Лимит');
      const key=item.provider === 'google' ? (label.includes(' · ') ? label.split(' · ')[0] : label) : names[item.provider] || item.provider;
      if (!groups.has(key)) groups.set(key,[]);
      groups.get(key).push(w);
    }
    if (!groups.size) groups.set(names[item.provider] || item.provider,[]);
    return [...groups].map(([label,list])=>{
      const known=list.filter(w=>percent(w.remaining) !== null).sort((a,b)=>percent(a.remaining)-percent(b.remaining));
      const limiting=known[0], remaining=limiting ? percent(limiting.remaining) : null;
      const partial=known.length !== list.length;
      const tone=!fresh(item,snapshot) || remaining == null || (partial && remaining > 30) ? 'unknown' : toneOf(remaining);
      return {label,remaining,window:limiting,tone,partial,approximate:item.source_kind === 'factory_native_limits'};
    });
  }
  function reset(w) {
    const parts=[w.reset_at ? 'Сброс: '+stamp(w.reset_at) : w.reset_text || w.reset_range ? 'Точное время сброса не сообщено.' : 'Сброс: нет данных'];
    if (w.reset_text) parts.push('При чтении: '+w.reset_text);
    if (w.reset_range) parts.push('Диапазон сброса: '+stamp(w.reset_range.earliest)+' — '+stamp(w.reset_range.latest));
    return '<p class="hint orch-reset">'+parts.map(esc).join('<br>')+'</p>';
  }
  function renderProvider(item,snapshot) {
    const isFresh=fresh(item,snapshot), groups=classify(item,snapshot), age=ageOf(item);
    const approximate=item.source_kind === 'factory_native_limits';
    const worst=groups.slice().sort((a,b)=>['critical','warn','unknown','good'].indexOf(a.tone)-['critical','warn','unknown','good'].indexOf(b.tone))[0];
    const tone=worst.tone;
    const state=!isFresh ? (item.status === 'error' ? 'Ошибка чтения' : item.stale || (age !== null && age>(snapshot.stale_seconds || 600)) ? 'Данные устарели' : snapshot.source_online === false ? 'Нет свежей связи' : 'Нет данных') : groups.length>1 ? 'По группам моделей' : toneLabel[tone];
    const states={ok:'данные получены',stale:'устарело',error:'ошибка чтения',exhausted:'лимит исчерпан',unavailable:'недоступно',unsupported:'источник не подтверждён'};
    const windows=(item.windows || []).map(w=>{
      const remaining=percent(w.remaining), tone=isFresh ? toneOf(remaining) : 'unknown';
      const label=w.label || w.id;
      return '<div class="orch-window" data-tone="'+tone+'"><div class="quota-window-head"><b>'+esc(label)+'</b><strong class="quota-value">'+esc(number(remaining,approximate))+'</strong></div>'+
        (isFresh && remaining !== null ? '<meter class="quota-track" role="meter" min="0" max="100" low="10" high="30" optimum="100" value="'+remaining+'" aria-label="'+esc(label)+' — осталось" aria-valuetext="'+esc(number(remaining,approximate))+'">'+esc(number(remaining,approximate))+'</meter>' : '<p class="quota-window-note">'+(remaining === null ? 'Остаток не сообщён' : 'Последнее известное; обновите перед выбором модели')+'</p>')+
        '<dl><dt>Осталось</dt><dd class="orch-remaining">'+metric(w.remaining,approximate)+'</dd><dt>Использовано</dt><dd>'+metric(w.used,approximate)+'</dd></dl>'+reset(w)+
        (w.window_minutes != null ? '<span class="orch-meta">Окно: '+esc(w.window_minutes)+' мин</span>' : '')+'</div>';
    }).join('');
    const credits=item.credits == null ? '' : '<div class="orch-credits"><b>Кредиты — отдельно от подписки</b>'+item.credits.map(c=>'<p>'+esc(c.label)+': '+(c.unlimited === true ? 'без ограничений' : c.balance == null ? 'нет данных' : esc(c.balance)+' credits')+'</p>').join('')+'</div>';
    const session=item.session_usage == null ? '' : '<div class="orch-session"><b>Токены сеанса — отдельно от подписки</b>'+Object.entries(item.session_usage).map(([key,value])=>'<p>'+esc(key)+': '+esc(value == null ? 'нет данных' : value)+'</p>').join('')+'</div>';
    return '<article class="orch-provider" data-usage-provider="'+esc(item.provider)+'" data-tone="'+tone+'"><div class="quota-provider-head"><h3>'+esc(names[item.provider] || item.provider)+'</h3><span class="quota-status">'+esc(state)+'</span></div>'+
      '<p class="quota-caption">'+(approximate ? 'Показания округлены источником. ' : '')+(age === null ? 'Время замера неизвестно' : 'Замер '+Math.floor(age/60)+' мин назад')+'</p>'+
      (!isFresh && item.fetched_at ? '<p class="orch-last-known">Последнее известное значение</p>' : '')+
      (windows ? '<div class="quota-windows">'+windows+'</div>' : '<p class="quota-empty">Подтверждённого остатка нет. Этот сервис пока не участвует в подсказках.</p>')+
      (item.error ? '<p class="orch-usage-error">Не удалось прочитать источник. Подробности ниже.</p>' : '')+
      '<details class="quota-details" data-section="usage-'+esc(item.provider)+'"><summary>Все данные и источник</summary><p class="orch-usage-state">'+esc(states[item.status] || item.status)+(item.stale ? ' · устарело' : '')+'</p>'+
      '<p>Аккаунт: '+esc(item.account_label || 'не указан')+'</p><p>Источник подписки: '+esc(item.pool_ref || 'не указан')+' · учётная запись не проверена</p>'+
      (item.model ? '<p>Модель: '+esc(item.model)+' · усилие: '+esc(item.effort || 'по умолчанию')+'<br>Источник модели: '+esc(item.metadata_source || 'не указан')+'</p>' : '')+
      (item.error ? '<p class="orch-usage-error">'+esc(item.error)+'</p>' : '')+(item.note ? '<p>'+esc(item.note)+'</p>' : '')+credits+session+
      '<p>'+esc(item.source_kind || 'источник не подтверждён')+' · '+esc(item.source_detail || 'нет данных')+'</p><p>Получено: '+esc(stamp(item.fetched_at))+'<br>Время источника: '+esc(stamp(item.source_at))+'<br>Последняя попытка: '+esc(stamp(item.attempted_at))+'</p></details></article>';
  }
  function renderOverview(sources) {
    const entries=sources.flatMap(source=>{
      const snapshot={...source.observation.snapshot,source_online:source.online};
      return (snapshot.providers || []).flatMap(item=>classify(item,snapshot).map(group=>({...group,label:item.provider === 'google' ? 'Google · '+group.label : group.label,provider:item.provider,source:source.id,host:source.host})));
    });
    const lanes=[['good','Можно использовать'],['warn','Стоит экономить'],['unknown','Проверить данные']];
    return '<section class="quota-overview" aria-label="Как распределить работу между моделями">'+lanes.map(([tone,title])=>{
      const list=entries.filter(x=>tone === 'warn' ? ['warn','critical'].includes(x.tone) : x.tone === tone);
      return '<div class="quota-lane" data-tone="'+tone+'"><h2>'+title+' <span>'+list.length+'</span></h2><div class="quota-chips">'+(list.length ? list.map(x=>'<button type="button" class="quota-jump" data-quota-jump="'+esc(x.source)+'" data-provider="'+esc(x.provider)+'"><b>'+esc(x.label)+'</b><span>'+esc(x.tone === 'unknown' ? 'нет свежего полного замера' : number(x.remaining,x.approximate)+' · '+(x.window.label || x.window.id))+'</span>'+(sources.length>1 ? '<small>'+esc(x.host)+'</small>' : '')+'</button>').join('') : '<p>Пока нет подтверждённых значений</p>')+'</div></div>';
    }).join('')+'</section><p class="quota-legend">Подсказки по окну с наименьшим остатком: до 10% — мало, до 30% — экономить, выше — есть запас. Скорость расхода не учтена. У Google группы моделей раздельные; у моделей одного сервиса запас может быть общим.</p>';
  }
  window.PultQuota={renderProvider,renderOverview,classify,percent,number,fresh,providerName:id=>names[id] || id};
})();
