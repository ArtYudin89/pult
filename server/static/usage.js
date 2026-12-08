/* Page lifecycle only; account reads run on the authenticated producer. */
(() => {
  'use strict';
  let view = null;
  const terminal = ['received','unavailable','interrupted'];
  const eligible = s => s.refreshable ?? (s.manual_after === 0 && (!s.request || terminal.includes(s.request.status)));
  const states = {requested:'Запрошено',collecting:'Собирается',received:'Получено',unavailable:'Источник недоступен',interrupted:'Сбор прерван; можно повторить'};
  const head = '<header class="mhead usage-head"><h1>Лимиты подписок</h1></header>';
  function workspace(v) {
    const periods={day:'День',week:'Неделя',month:'Месяц'};
    return '<div class="quota-workspace" data-display="'+v.display+'"><div class="quota-workspace-tools"><select class="quota-display" data-quota-display aria-label="Вид лимитов"><option value="table"'+(v.display==='table'?' selected':'')+'>Таблица</option><option value="graph"'+(v.display==='graph'?' selected':'')+'>График</option></select>'+
      (v.display==='table' ? '<div class="qtl-periods" role="group" aria-label="Горизонт сбросов">'+Object.entries(periods).map(([id,label])=>'<button type="button" data-quota-period="'+id+'" aria-pressed="'+(id===v.period)+'">'+label+'</button>').join('')+'</div>' : '')+'</div>'+
      (v.display==='table' ? window.PultQuotaMatrix.render(v.data.sources,v.period) : window.PultQuotaTimeline.render(v.data.sources,v.period))+'</div>';
  }

  async function refresh(v) {
    if (v.loading || !v.el.isConnected) return;
    v.loading = true;
    const {api, esc, stamp, actorName} = v.helpers;
    try {
      const data = await api('GET','/api/usage');
      if (!v.el.isConnected) return;
      v.data = data;
      if (v.requests) {
        const results=v.requests.map(r => {
          const s=data.sources.find(source => source.id === r.source_id);
          return s && s.request && s.request.id === r.id ? s.request.status : 'changed';
        });
        const count=status => results.filter(s => s === status).length;
        const pending=count('requested')+count('collecting');
        const parts=[['received','Получено'],['requested','Запрошено'],['collecting','Собирается'],['unavailable','Источник недоступен'],['interrupted','Сбор прерван'],['changed','Источник изменился или доступ отозван']].filter(([status]) => count(status)).map(([status,label]) => label+': '+count(status));
        v.note=!pending && count('received') === results.length ? 'Лимиты обновлены.' : parts.join(' · ')+'.';
        if (!pending) v.requests=null;
      }
      const sectionKey = el => (el.closest('[data-usage-source]')?.dataset.usageSource || 'page')+':'+el.dataset.section;
      const opened = new Set([...v.el.querySelectorAll('details[open]')].map(sectionKey));
      const focused = document.activeElement && document.activeElement.hasAttribute('data-usage-refresh');
      const focusedPeriod = document.activeElement?.dataset.quotaPeriod;
      const focusedDisplay = document.activeElement?.hasAttribute('data-quota-display');
      const groups = data.sources.map(s => {
        const o=s.observation, snap=o.snapshot, request=s.request;
        return '<section class="usage-source" data-usage-source="'+esc(s.id)+'"><h2>'+esc(s.producer_name)+' · '+esc(s.host)+'</h2>'+
          '<p class="usage-source-state">'+(s.online ? 'Сборщик на связи' : 'Нет связи со сборщиком')+(snap.collecting ? ' · Собирается' : request ? ' · '+esc(states[request.status] || request.status) : ' · Снимок получен')+'</p>'+
          '<p class="hint">Владелец: '+esc(actorName(s.owner))+' · Наблюдение: '+esc(stamp(o.observed_at))+' · Получено Пультом: '+esc(stamp(s.received_at))+'</p>'+
          (s.manual_after ? '<p class="hint">Следующее ручное чтение — через '+s.manual_after+' с.</p>' : '')+
          window.PultUsage.render({...snap,source_online:s.online})+'</section>';
      }).join('');
      const beats = data.heartbeats.map(r => '<li><b>'+esc(r.producer_name)+'</b> · '+esc(r.host || 'хост не указан')+' · '+esc(r.engine || 'клиент не указан')+' · '+(r.online ? 'на связи' : 'нет свежей связи')+
        '<br>Неделя использована: '+esc(r.week == null ? 'нет данных' : r.week+'%')+' · 5 часов: '+esc(r.five == null ? 'нет данных' : r.five+'%')+
        ' · Время замера: '+esc(r.usage_at == null ? 'неизвестно' : stamp(new Date(r.usage_at*1000).toISOString()))+'</li>').join('');
      v.el.innerHTML = '<header class="mhead usage-head"><h1>Лимиты подписок</h1>'+(data.can_refresh ? '<button class="btn primary" type="button" data-usage-refresh'+(!data.sources.some(eligible) || v.refreshing ? ' disabled' : '')+'>'+(v.refreshing ? 'Передаю…' : 'Обновить')+'</button>' : '')+'</header><div class="usage-actions">'+
        '<p class="hint" role="status" id="usage-note">'+esc(v.note || (data.can_refresh ? 'Остатки на момент замера.' : 'Для обновления нужно делегирование владельца.'))+'</p></div>'+
        workspace(v)+
        (data.sources.length && window.PultQuota ? '<details class="quota-advice" data-section="advice"><summary>Подсказки по распределению работы</summary>'+window.PultQuota.renderOverview(data.sources)+'</details>' : '')+
        (groups || '<p class="empty-main">Общих снимков пока нет. Подключённый сборщик передаст их при следующем опросе; активная задача для этого не нужна.</p>')+
        '<details class="usage-heartbeats" data-section="heartbeats"><summary>Сведения исполнителей и обновление</summary><p class="hint">Автообновление — раз в 55 минут, ручное — не чаще раза в минуту. Замеры исполнителей не заменяют окна подписок выше.</p>'+(beats ? '<ul>'+beats+'</ul>' : '<p class="hint">Исполнители ещё не передавали сведения.</p>')+'</details>';
      v.el.querySelectorAll('details').forEach(el => {if(opened.has(sectionKey(el))) el.open=true;});
      if (focused) v.el.querySelector('[data-usage-refresh]')?.focus();
      if (focusedPeriod) v.el.querySelector('[data-quota-period="'+focusedPeriod+'"]')?.focus({preventScroll:true});
      if (focusedDisplay) v.el.querySelector('[data-quota-display]')?.focus({preventScroll:true});
    } catch(e) {
      if (!v.el.isConnected) return;
      const note=v.el.querySelector('#usage-note');
      if (note) {note.textContent=e.message;note.setAttribute('role','alert');}
      else v.el.innerHTML=head+'<p class="control-error" role="alert">'+esc(e.message)+'</p><button class="btn" type="button" data-usage-retry>Повторить загрузку</button>';
    } finally {v.loading=false;}
  }

  function mount(main, helpers) {
    main.innerHTML='<div class="usage-page">'+head+'<p class="hint" role="status">Получаю сохранённые снимки…</p></div>';
    const v=view={el:main.firstElementChild,helpers,data:null,loading:false,refreshing:false,operation:null,requests:null,note:'',period:window.PultQuotaTimeline?.readPeriod() || 'week',display:window.PultQuotaMatrix.readDisplay()};
    v.el.addEventListener('change',ev=>{
      if (!ev.target.matches('[data-quota-display]') || !v.data) return;
      v.display=ev.target.value==='graph' ? 'graph' : 'table';
      window.PultQuotaMatrix.saveDisplay(v.display);
      v.el.querySelector('.quota-workspace').outerHTML=workspace(v);
      v.el.querySelector('[data-quota-display]')?.focus({preventScroll:true});
    });
    v.el.addEventListener('click',async ev => {
      const period=ev.target.closest('[data-quota-period]');
      if (period && v.data && window.PultQuotaTimeline) {
        v.period=period.dataset.quotaPeriod;
        window.PultQuotaTimeline.savePeriod(v.period);
        v.el.querySelector('.quota-workspace').outerHTML=workspace(v);
        v.el.querySelector('[data-quota-period="'+v.period+'"]')?.focus({preventScroll:true});
        return;
      }
      const jump=ev.target.closest('[data-quota-jump]');
      if (jump) {
        const source=[...v.el.querySelectorAll('[data-usage-source]')].find(el=>el.dataset.usageSource === jump.dataset.quotaJump);
        const provider=source && [...source.querySelectorAll('[data-usage-provider]')].find(el=>el.dataset.usageProvider === jump.dataset.provider);
        if (provider) {provider.tabIndex=-1;provider.focus({preventScroll:true});provider.scrollIntoView({block:'center',behavior:matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth'});}
        return;
      }
      if (ev.target.closest('[data-usage-retry]')) return void refresh(v);
      const button=ev.target.closest('[data-usage-refresh]');
      if (!button || v.refreshing || !v.data) return;
      v.refreshing=true;button.disabled=true;
      v.requests=null;
      if (!v.operation) v.operation={operation_id:crypto.randomUUID(),sources:v.data.sources.filter(eligible).map(s => s.id)};
      try {
        const receipt=await helpers.api('POST','/api/usage/refresh',v.operation);
        v.requests=receipt.requests.map(r => ({source_id:r.source_id,id:r.id}));
        v.operation=null;v.note='Запрошено. Ожидаю сборщик и результат чтения.';
      } catch(e) {v.note=e.message;if(e.status) v.operation=null;}
      finally {v.refreshing=false;refresh(v);}
    });
    refresh(v);
  }
  window.PultUsagePage={mount};
  setInterval(() => {if (view && view.el.isConnected && document.visibilityState === 'visible') refresh(view);},5000);
})();
