/* Native quota windows grouped for comparison, without pooling or forecasting. */
(() => {
  'use strict';
  const esc=x=>String(x == null ? '' : x).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const types=[['short','5 часов'],['week','Неделя'],['month','Месяц']];
  const horizons={day:24,week:168,month:720};
  const date=at=>new Date(at).toLocaleString(undefined,{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});
  function columnOf(w) {
    if (typeof w.window_minutes === 'number' && Number.isFinite(w.window_minutes) && w.window_minutes>0)
      return ({300:'short',10080:'week',43200:'month'})[w.window_minutes] || 'other';
    const id=String(w.id || '').toLowerCase(),label=String(w.label || '').toLowerCase().split(' · ').pop().trim();
    if (/^(five|five_hour|five-hour|short|limit5h|5h)$/.test(id) || /^(5\s*(ч|часов)|5[- ]?hours?|5h)$/.test(label)) return 'short';
    if (/^(week|weekly|limit7d)$/.test(id) || /^(неделя|7\s*дней|weekly|week)$/.test(label)) return 'week';
    if (/^(month|monthly|monthtotal|monthcode)$/.test(id) || /^(месяц|monthly|month)$/.test(label) || /^месяц · /i.test(w.label || '')) return 'month';
    return 'other';
  }
  function duration(ms) {
    const minutes=Math.max(1,Math.ceil(ms/60000));
    if (minutes<60) return minutes+' мин';
    if (minutes<1440) return Math.floor(minutes/60)+' ч'+(minutes%60 ? ' '+minutes%60+' м' : '');
    return Math.floor(minutes/1440)+' д'+(Math.floor(minutes%1440/60) ? ' '+Math.floor(minutes%1440/60)+' ч' : '');
  }
  function resetInfo(w,period,now) {
    const r=window.PultQuotaTimeline.resetOf(w),end=now+(horizons[period] || horizons.week)*3600000;
    if (r.kind==='unknown') return {kind:r.kind,text:'Сброс неизвестен',full:w.reset_text ? 'При чтении: '+w.reset_text+'; точное время неизвестно' : 'Время сброса не сообщено',inside:false,passed:false};
    if (r.end<=now) return {...r,text:'Нужен новый замер',full:'Сброс уже прошёл: '+date(r.end),inside:false,passed:true};
    const text=r.kind==='range' ? (r.start<=now ? 'до '+duration(r.end-now) : duration(r.start-now)+'–'+duration(r.end-now)) : 'через '+duration(r.start-now);
    return {...r,text,full:r.kind==='range' ? 'Интервал: '+date(r.start)+' — '+date(r.end) : 'Сброс: '+date(r.start),inside:r.start<=end,passed:false};
  }
  function timeScale(w,reset,fresh,now) {
    const unknown=reason=>({kind:'unknown',reason});
    if (!fresh) return unknown(reset.passed ? 'Сброс уже прошёл — нужен новый замер' : 'Нет свежего времени сброса');
    if (reset.kind==='unknown') return unknown('Время сброса неизвестно');
    if (typeof w.window_minutes!=='number' || !Number.isFinite(w.window_minutes) || w.window_minutes<=0)
      return unknown('Длительность окна неизвестна — долю времени вычислить нельзя');
    const total=w.window_minutes*60000,remaining=reset.end-now;
    if (remaining>total+60000) return unknown('Сброс дальше длительности окна — нужен новый замер');
    const percent=at=>Math.max(0,Math.min(100,(at-now)/total*100));
    return {kind:reset.kind,min:percent(reset.start),max:percent(reset.end),label:'Время до сброса: '+reset.text+'; длительность окна '+duration(total)};
  }
  function rows(sources,period='week',now=Date.now()) {
    const q=window.PultQuota;
    return sources.flatMap(source=>{
      const snapshot={...source.observation.snapshot,source_online:source.online};
      return (snapshot.providers || []).flatMap(item=>{
        const groups=new Map();
        for (const w of item.windows || []) {
          const raw=String(w.label || w.id || 'Лимит');
          const group=item.provider==='google' ? raw.split(' · ')[0] : item.provider==='codex' && String(w.id).includes(':') ? String(w.id).split(':')[0] : '';
          if (!groups.has(group)) groups.set(group,[]);
          groups.get(group).push(w);
        }
        if (!groups.size) groups.set('',[]);
        return [...groups].map(([group,windows])=>{
          const cells={short:[],week:[],month:[],other:[]};
          const providerFresh=q.fresh(item,snapshot),approximate=item.source_kind==='factory_native_limits';
          const label=item.provider==='google' && group ? group : q.providerName(item.provider)+(item.provider==='codex' && group && group!=='codex' ? ' · '+group : '');
          for (const w of windows) {
            const reset=resetInfo(w,period,now),remaining=q.percent(w.remaining),fresh=providerFresh && !reset.passed;
            const column=columnOf(w);
            let caption=String(w.label || w.id || 'Лимит');
            if (item.provider==='google' && caption.startsWith(group+' · ')) caption=caption.slice(group.length+3);
            if (column==='month' && caption.startsWith('Месяц · ')) caption=caption.slice(8);
            if (item.provider==='codex' && column!=='other') caption=types.find(([key])=>key===column)[1];
            const unobserved=w.raw_presence==='unknown' && remaining===null && reset.kind==='unknown';
            cells[column].push({id:w.id,caption,remaining,reset,time:timeScale(w,reset,fresh,now),fresh,approximate,unobserved,tone:!fresh || remaining===null ? 'unknown' : remaining<=10 ? 'critical' : remaining<=30 ? 'warn' : 'good'});
          }
          const at=Date.parse(item.source_at || item.fetched_at);
          const status=providerFresh ? Number.isFinite(at) ? 'замер '+Math.floor(Math.max(0,now-at)/60000)+' мин назад' : 'время замера неизвестно' : item.status==='error' ? 'ошибка чтения' : snapshot.source_online===false ? 'нет связи' : Number.isFinite(at) ? 'нет свежего замера' : 'нет данных';
          return {label,provider:item.provider,source:source.id,host:source.host,group,caption:item.provider==='google' ? 'Google' : '',status,cells};
        });
      });
    });
  }
  function timeTrack(time) {
    if (time.kind==='unknown') return '<span class="qmx-time-scale qmx-scale-unknown" data-scale-kind="unknown" role="img" aria-label="'+esc(time.reason)+'" title="'+esc(time.reason)+'"></span>';
    const attrs=' min="0" max="100"';
    if (time.kind==='exact') return '<meter class="qmx-time-scale" data-scale-kind="exact"'+attrs+' value="'+time.max+'" aria-label="'+esc(time.label)+'" title="'+esc(time.label)+'">'+Math.round(time.max)+'%</meter>';
    return '<span class="qmx-time-scale qmx-time-range" data-scale-kind="range" role="img" aria-label="'+esc(time.label)+'; интервал" title="'+esc(time.label)+'; интервал">'+
      '<meter class="qmx-time-bound qmx-time-upper"'+attrs+' value="'+time.max+'" aria-hidden="true"></meter><meter class="qmx-time-bound qmx-time-lower"'+attrs+' value="'+time.min+'" aria-hidden="true"></meter></span>';
  }
  function cell(w,owner,showCaption=false) {
    const q=window.PultQuota,value=w.remaining===null ? '?' : q.number(w.remaining,w.approximate);
    const label=owner.label+' · '+w.caption+' · '+(w.remaining===null ? 'остаток неизвестен' : 'осталось '+value)+' · '+w.reset.full;
    return '<div class="qmx-window" data-tone="'+w.tone+'" data-fresh="'+w.fresh+'" data-within="'+(w.fresh && w.reset.inside)+'" data-window="'+esc(w.id)+'">'+
      (showCaption ? '<span class="qmx-caption">'+esc(w.caption)+'</span>' : '')+'<strong class="qmx-value">'+esc(value)+'</strong>'+
      (w.fresh && w.remaining!==null ? '<meter class="quota-track" min="0" max="100" value="'+w.remaining+'" low="10" high="30" optimum="100" aria-label="'+esc(label)+'">'+esc(value)+'</meter>' : '<span class="quota-track qmx-scale-unknown" role="img" aria-label="'+(w.fresh ? 'Остаток неизвестен' : 'Нет свежего остатка')+'"></span>')+
      '<span class="qmx-reset" title="'+esc(w.reset.full)+'">'+esc(!w.fresh && !w.reset.passed && w.remaining!==null ? 'последнее известное' : w.reset.text)+'</span>'+
      (!w.fresh && !w.reset.passed && w.remaining!==null ? '<span class="qmx-last-reset">'+esc(w.reset.text)+'</span>' : '')+timeTrack(w.time)+'</div>';
  }
  function nearest(list,now) {
    const candidates=list.flatMap(row=>Object.values(row.cells).flat().filter(w=>w.fresh && ['exact','range'].includes(w.reset.kind)).map(w=>({row,w}))).sort((a,b)=>Math.max(now,a.w.reset.start)-Math.max(now,b.w.reset.start));
    const first=candidates[0];
    if (!first) return '<p class="qmx-nearest">Свежего времени сброса пока нет.</p>';
    return '<p class="qmx-nearest"><b>Ближайший известный сброс:</b> '+esc(first.row.label)+' · '+esc(first.w.caption)+' · <strong>'+esc(first.w.reset.text)+'</strong>'+(first.w.reset.kind==='range' ? ' (интервал)' : '')+'</p>';
  }
  function bestBanner(list) {
    const picks=list.map(row=>{
      const w5=row.cells.short.find(w=>w.fresh && w.remaining!==null);
      const w7=row.cells.week.find(w=>w.fresh && w.remaining!==null);
      const w=w5 || w7 || row.cells.month.find(w=>w.fresh && w.remaining!==null);
      if (!w || w.remaining<=0) return null;
      return {label:row.label,pct:Math.round(w.remaining),approx:w.approximate,win:w5 ? '5 ч' : w7 ? 'нед.' : 'мес.'};
    }).filter(Boolean).sort((a,b)=>b.pct-a.pct).slice(0,2);
    if (!picks.length) return '';
    return '<p class="qmx-best"><b>Свободнее сейчас:</b> '+picks.map(p=>'<strong>'+esc(p.label)+'</strong> ('+(p.approx?'≈':'')+p.pct+'% · '+p.win+')').join(', ')+'</p>';
  }
  function render(sources,period='week',now=Date.now()) {
    const list=rows(sources,period,now);
    if (!list.length) return '<section class="quota-matrix"><p class="qmx-empty">Таблица появится после первого замера.</p></section>';
    const multi=sources.length>1;
    const body=list.map(row=>{
      const unobserved=row.cells.other.filter(w=>w.unobserved).length;
      const label='<th scope="row"><button class="qmx-name" type="button" data-quota-jump="'+esc(row.source)+'" data-provider="'+esc(row.provider)+'">'+esc(row.label)+'</button>'+(row.caption ? '<small>'+esc(row.caption)+'</small>' : '')+(multi ? '<small>'+esc(row.host)+'</small>' : '')+'<small class="qmx-source-state">'+esc(row.status)+'</small>'+(unobserved ? '<small class="qmx-source-state">Не подтверждено окон: '+unobserved+'</small>' : '')+'</th>';
      const standard=types.some(([key])=>row.cells[key].length),other=row.cells.other.filter(w=>!w.unobserved);
      const primary='<tr data-matrix-provider="'+esc(row.provider)+'">'+label+(standard ? types.map(([key,colLabel])=>'<td class="qmx-cell'+(row.cells[key].length>1?' qmx-multiple':'')+(row.cells[key].length?'':' qmx-empty-cell')+'" data-col-label="'+esc(colLabel)+'">'+(row.cells[key].length ? row.cells[key].map(w=>cell(w,row,row.cells[key].length>1)).join('') : '<span class="qmx-absent" aria-label="Такое окно не сообщено">—</span>')+'</td>').join('') : '<td class="qmx-cell qmx-other" colspan="3">'+(other.length ? other.map(w=>cell(w,row,true)).join('') : '<span class="qmx-no-data">Подтверждённого остатка нет</span>')+'</td>')+'</tr>';
      return primary+(standard && other.length ? '<tr class="qmx-extra"><th scope="row">'+esc(row.label)+'<small>другие окна</small></th><td colspan="3" class="qmx-cell qmx-other">'+other.map(w=>cell(w,row,true)).join('')+'</td></tr>' : '');
    }).join('');
    return '<section class="quota-matrix" aria-label="Таблица остатков по окнам">'+bestBanner(list)+nearest(list,now)+'<table class="qmx-table"><caption>Верхняя шкала — остаток лимита, нижняя — время до сброса.</caption><colgroup><col class="qmx-service-col"><col><col><col></colgroup><thead><tr><th scope="col">Сервис</th>'+types.map(([,label])=>'<th scope="col">'+label+'</th>').join('')+'</tr></thead><tbody>'+body+'</tbody></table><p class="qmx-legend">Нижняя шкала — оставшаяся доля времени окна; пунктир — нет точных данных. Подсветка — сброс в выбранном периоде. — окно не сообщено · ? нет процента · ≈ источник округляет. Остатки разных окон не складываются.</p></section>';
  }
  function readDisplay() {try{return localStorage.getItem('pult-quota-display')==='graph' ? 'graph' : 'table';}catch(_){return 'table';}}
  function saveDisplay(value) {try{localStorage.setItem('pult-quota-display',value==='graph'?'graph':'table');}catch(_) {}}
  window.PultQuotaMatrix={render,rows,columnOf,resetInfo,timeScale,readDisplay,saveDisplay};
})();
