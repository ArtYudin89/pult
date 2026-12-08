/* One shared reset-time axis. Account observations are never extrapolated. */
(() => {
  'use strict';
  const periods={day:{label:'День',days:1,title:'Ближайшие 24 часа'},week:{label:'Неделя',days:7,title:'Ближайшие 7 дней'},month:{label:'Месяц',days:30,title:'Ближайшие 30 дней'}};
  const esc=value=>String(value == null ? '' : value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const parse=value=>typeof value === 'string' && value ? Date.parse(value) : NaN;
  const key=value=>Object.prototype.hasOwnProperty.call(periods,value) ? value : 'week';
  const fullDate=value=>new Date(value).toLocaleString(undefined,{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});
  function readPeriod() {try{return key(localStorage.getItem('pult-quota-horizon'));}catch(_){return 'week';}}
  function savePeriod(value) {try{localStorage.setItem('pult-quota-horizon',key(value));}catch(_) {}}
  function resetOf(w) {
    const exact=parse(w.reset_at);
    if (Number.isFinite(exact)) return {kind:'exact',start:exact,end:exact};
    const start=parse(w.reset_range?.earliest),end=parse(w.reset_range?.latest);
    return Number.isFinite(start) && Number.isFinite(end) && end>=start ? {kind:'range',start,end} : {kind:'unknown'};
  }
  function position(reset,now,end) {
    if (reset.kind === 'unknown') return {kind:'unknown'};
    if (reset.end<=now) return {kind:'past',start:0,end:0};
    if (reset.start>end) return {kind:'after',start:100,end:100};
    const at=value=>Math.max(0,Math.min(100,(value-now)/(end-now)*100));
    return {kind:reset.kind,start:at(reset.start),end:at(reset.end),clipped:reset.end>end};
  }
  function rows(sources,now=Date.now()) {
    const q=window.PultQuota;
    return sources.flatMap(source=>{
      const snapshot={...source.observation.snapshot,source_online:source.online};
      return (snapshot.providers || []).flatMap(item=>{
        const list=item.windows?.length ? item.windows : [{id:'unknown',label:'Подписка',remaining:null}];
        return list.map(w=>{
          const remaining=q.percent(w.remaining),reset=resetOf(w),passed=reset.kind !== 'unknown' && reset.end<=now;
          const fresh=q.fresh(item,snapshot) && !passed;
          return {source:source.id,host:source.host,provider:item.provider,name:q.providerName(item.provider),window:w.label || w.id,remaining,reset,resetText:w.reset_text || '',passed,fresh,
            tone:!fresh || remaining === null ? 'unknown' : remaining<=10 ? 'critical' : remaining<=30 ? 'warn' : 'good',
            approximate:item.source_kind === 'factory_native_limits'};
        });
      });
    });
  }
  const ticks=[0,25,50,75,100];
  function axis(now,end,period) {
    return '<svg class="qtl-axis-svg" width="100%" height="38" aria-hidden="true">'+ticks.map((value,i)=>{
      const at=now+(end-now)*value/100;
      const label=i===0 ? 'Сейчас' : period==='day' ? new Date(at).toLocaleTimeString(undefined,{hour:'2-digit',minute:'2-digit'}) : new Date(at).toLocaleDateString(undefined,{day:'numeric',month:'short'});
      const quarter=i===1 || i===3 ? ' qtl-axis-quarter' : '';
      return '<text class="qtl-axis-tick'+quarter+'" x="'+value+'%" y="13" text-anchor="'+(i===0 ? 'start' : i===4 ? 'end' : 'middle')+'"><title>'+esc(fullDate(at))+'</title>'+esc(label)+'</text>'+
        (period==='day' ? '<text class="qtl-axis-day'+quarter+'" x="'+value+'%" y="28" text-anchor="'+(i===0 ? 'start' : i===4 ? 'end' : 'middle')+'">'+esc(new Date(at).toLocaleDateString(undefined,{day:'numeric',month:'short'}))+'</text>' : '');
    }).join('')+'</svg>';
  }
  function arrow() {return '<svg x="100%" y="12" width="12" height="18" overflow="visible" aria-hidden="true"><path class="qtl-arrow" d="M-12 9H-3M-8 3L-2 9L-8 15"/></svg>';}
  function plot(row,now,end) {
    const reset=row.reset,p=position(reset,now,end);
    const caption=reset.kind==='exact' ? fullDate(reset.start) : reset.kind==='range' ? fullDate(reset.start)+' — '+fullDate(reset.end) : row.resetText ? 'При чтении: '+row.resetText+' · точное время неизвестно' : 'Время сброса не сообщено';
    let mark='',note=caption;
    if (p.kind==='exact') mark='<circle class="qtl-dot" cx="'+p.start+'%" cy="21" r="5"/>';
    else if (p.kind==='range') mark='<rect class="qtl-band" x="'+p.start+'%" y="13" width="'+(p.end-p.start)+'%" height="16" rx="3"/><line class="qtl-bound" x1="'+p.start+'%" x2="'+p.start+'%" y1="12" y2="30"/><line class="qtl-bound" x1="'+p.end+'%" x2="'+p.end+'%" y1="12" y2="30"/>'+(p.clipped ? arrow() : '');
    else if (p.kind==='after') {mark=arrow();note='За пределами шкалы · '+caption;}
    else if (p.kind==='past') {mark='<circle class="qtl-past" cx="0%" cy="21" r="5"/>';note='Сброс уже прошёл · '+caption;}
    if (!row.fresh && !row.passed) note='Последнее известное · '+note;
    return '<div class="qtl-lane" data-reset-kind="'+p.kind+'"><svg class="qtl-plot" width="100%" height="42" role="img" aria-label="'+esc(row.name+' · '+row.window+': '+note)+'"><title>'+esc(note)+'</title>'+ticks.map(value=>'<line class="qtl-gridline" x1="'+value+'%" x2="'+value+'%" y1="0" y2="42"/>').join('')+'<line class="qtl-trackline" x1="0%" x2="100%" y1="21" y2="21"/>'+mark+'</svg><p class="qtl-reset">'+esc(note)+'</p></div>';
  }
  function render(sources,period='week',now=Date.now()) {
    const selected=key(period),end=now+periods[selected].days*86400000,list=rows(sources,now),q=window.PultQuota;
    const header='<header class="qtl-head"><div><h2 id="quota-timeline-title">Общая диаграмма лимитов</h2><p>'+periods[selected].title+' · '+esc(fullDate(now))+' — '+esc(fullDate(end))+'</p></div><div class="qtl-periods" role="group" aria-label="Горизонт диаграммы">'+Object.entries(periods).map(([id,p])=>'<button type="button" data-quota-period="'+id+'" aria-pressed="'+(id===selected)+'">'+p.label+'</button>').join('')+'</div></header>';
    const legend='<p class="qtl-legend"><span><svg width="14" height="14" aria-hidden="true"><circle cx="7" cy="7" r="4"/></svg>точный сброс</span><span><svg width="18" height="14" aria-hidden="true"><rect x="1" y="3" width="16" height="8" rx="2"/></svg>диапазон времени</span><span><svg width="18" height="14" aria-hidden="true"><path d="M1 7H15M10 2L16 7L10 12"/></svg>позже шкалы</span></p>';
    const body=list.length ? '<div class="qtl-chart" role="table" aria-label="Остаток и ближайший сброс по окнам подписок"><div class="qtl-columns" role="row"><span class="qtl-label-head" role="columnheader">Сервис / окно</span><span class="qtl-left-head" role="columnheader">Осталось</span><div class="qtl-axis" role="columnheader"><span class="qtl-axis-title">Ближайший сброс</span>'+axis(now,end,selected)+'</div></div>'+list.map(row=>{
      const value=q.number(row.remaining,row.approximate);
      return '<div class="qtl-row" role="row" data-tone="'+row.tone+'" data-fresh="'+row.fresh+'" data-provider="'+esc(row.provider)+'"><div class="qtl-label" role="cell"><button type="button" data-quota-jump="'+esc(row.source)+'" data-provider="'+esc(row.provider)+'"><b>'+esc(row.name)+'</b><span>'+esc(row.window)+'</span></button>'+(sources.length>1 ? '<small>'+esc(row.host)+'</small>' : '')+'</div><div class="qtl-remaining" role="cell"><strong>'+esc(row.remaining===null ? '—' : value)+'</strong>'+
        (row.remaining===null ? '<small>нет процента</small>' : row.fresh ? '<meter class="quota-track" min="0" max="100" value="'+row.remaining+'" low="10" high="30" optimum="100" aria-label="'+esc(row.name+' · '+row.window+' — осталось '+value)+'">'+esc(value)+'</meter>' : '<small>'+(row.passed ? 'нужен новый замер' : 'последнее известное')+'</small>')+'</div><div class="qtl-time-cell" role="cell">'+plot(row,now,end)+'</div></div>';
    }).join('')+'</div>' : '<p class="qtl-empty">Пока нет снимков подписок. После получения данных здесь появятся проценты и время сбросов.</p>';
    return '<section class="quota-timeline" aria-labelledby="quota-timeline-title" data-period="'+selected+'">'+header+body+legend+'<p class="qtl-note">Проценты — на момент замера. Шкала показывает ближайший известный сброс; расход и повторные сбросы не прогнозируются.</p></section>';
  }
  window.PultQuotaTimeline={render,rows,resetOf,position,readPeriod,savePeriod};
})();
