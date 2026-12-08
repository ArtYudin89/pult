/* Task-local live view. Existing task editing and runner UI remain owned by app.js. */
(() => {
  "use strict";
  const mounted = new WeakSet(), views = new Map();
  const esc = value => String(value == null ? "" : value).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const labels = {starting:"запускается", working:"работает", ready:"ожидает сообщения", observing:"наблюдение",
    permission:"нужно разрешение", asked:"ждёт ответа", paused:"пауза подтверждена", pausing:"сохраняет состояние для паузы",
    done:"завершено", ended:"процесс завершён", stopped:"остановлено", failed:"ошибка", awaiting_answer:"есть вопрос",
    checkpoint:"состояние сохранено", review_required:"нужна проверка",attention:"нужно проверить экран запуска",stopping:"проверяется остановка"};
  const kinds = {proposal:"Предложение",objection:"Возражение",decision:"Решение",ack:"Подтверждение",summary:"Сводка рассуждений",
    tool:"Вызов инструмента",message:"Сообщение",question:"Вопрос",progress:"Ход работы",review:"Проверка",terminal:"Вывод клиента",
    agent:"Участник",task:"Поручение",control:"Уточнение",checkpoint:"Сохранение",finish:"Итог",error:"Ошибка",recovery:"Восстановление"};
  const roles = {leader:"ведущий",review:"проверка",research:"исследование",implement:"реализация"};
  const profileOrigins = {request:"заявка",task:"карточка",project:"проект",area:"раздел",pult:"Пульт",configured:"координатор",registry:"участник",legacy_request:"прежняя заявка"};
  const actions = {message:"Уточнение",key:"Клавиша",interrupt:"Прерывание",pause:"Пауза",resume:"Продолжение",checkpoint:"Сохранение",usage_refresh:"Обновление лимитов"};
  async function api(method, path, body) {
    const opt = {method, credentials:"same-origin", cache:"no-store", headers:{"X-Pult":"1"}};
    if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
    const r = await fetch(path, opt);
    const data = await r.json();
    if (!r.ok) throw new Error(data.error || "Пульт ответил ошибкой " + r.status);
    return data;
  }
  function who(snapshot, id) {
    const a = (snapshot.agents || []).find(x => x.id === id);
    return a ? a.provider + " · " + (roles[a.role] || a.role) + " · " + a.id.slice(0,8) : (id || "координатор");
  }
  function agentHTML(a, can, live, waiting, runStatus) {
    const status = !live && !['done','ended','stopped','failed'].includes(a.status) ?
      (['stopped','cancelled'].includes(runStatus) ? 'stopped' : 'ended') : a.status;
    const gate = live && ['permission','attention'].includes(status);
    const guardedGate = gate && /^[0-9a-f]{64}$/.test(a.screen_sha);
    const disabled = waiting ? ' disabled' : '';
    const buttons = can && live ? '<div class="orch-keybar"><button type="button" class="btn small" data-orch-interrupt="'+esc(a.id)+'">Прервать ход</button>' +
      (guardedGate ? ['up','down','tab','enter','escape'].map(k => '<button type="button" class="btn small" data-orch-key="'+k+'" data-agent="'+esc(a.id)+'" data-screen="'+esc(a.screen_sha)+'"'+disabled+'>'+({up:"↑",down:"↓",tab:"Tab",enter:"Enter — выбранное действие",escape:"Esc — отмена"}[k])+'</button>').join("") : "") + '</div>' : "";
    return '<details class="orch-agent" data-agent-id="'+esc(a.id)+'"><summary><b>'+esc(a.provider)+' · '+esc(roles[a.role] || a.role)+'</b> — '+esc(labels[status] || status)+
      '<span class="orch-meta">'+esc(a.model)+' · '+esc(a.effort || "усилие по умолчанию")+' · '+esc(a.id.slice(0,8))+'</span></summary>'+
      '<p class="hint">Источник модели: '+esc(profileOrigins[(a.profile_sources || {}).model] || "не сохранён")+' · усилия: '+esc(profileOrigins[(a.profile_sources || {}).effort] || "не сохранён")+'</p>'+
      (guardedGate ? '<p class="hint">Ниже снимок экрана клиента. Выбирайте пункт стрелками под снимком, затем нажмите Enter. Следующая клавиша станет доступна после подтверждения и обновления экрана.</p>' :
       gate ? '<p class="hint">Защищённая отправка клавиш недоступна. Запрос можно открыть в терминале клиента.</p>' : '')+
      '<details data-section="terminal-'+esc(a.id)+'"><summary>'+(live ? 'Вывод клиента: вызовы и результаты' : 'Последний снимок вывода клиента')+'</summary><pre class="orch-terminal">'+esc(a.terminal || "Вывод не сохранён.")+'</pre></details>'+buttons+
      (waiting ? '<p class="hint" role="status">Клавиша передаётся на ПК; ожидаю подтверждение и новый снимок…</p>' : '')+
      '<p class="notes">'+esc(a.summary || "Сводка появится после первого сообщения участника.")+'</p>'+
      '<details data-section="task-'+esc(a.id)+'"><summary>Поручение участнику</summary><p class="notes">'+esc(a.task)+'</p></details></details>';
  }
  function usageTime(value) {
    if (!value) return "нет данных";
    const date = new Date(value);
    return Number.isFinite(date.getTime()) ? date.toLocaleString() : "нет данных";
  }
  function usageMetric(value, approximate = false) {
    if (value == null || value.value == null) return "нет данных";
    const ratio = value.unit === "ratio", number = ratio ? value.value * 100 : value.value;
    // Rounding must not invent an exact zero or a fully used window.
    const format = x => Number(x).toLocaleString(undefined,{maximumFractionDigits:2});
    const formatted = number > 0 && number < 0.01 ? '<'+format(0.01) :
      number > 99.99 && number < 100 ? '>'+format(99.99) : format(number);
    return (approximate ? '≈' : '')+esc(formatted)+(value.unit === "percent" || ratio ? "%" : " "+esc(value.unit))+
      ' <span class="orch-basis">('+esc(value.basis === "derived" ? "вычислено" : "источник")+
      (ratio ? "; из доли 0–1" : "")+')</span>';
  }
  function usageReset(window) {
    const parts = [window.reset_at ? 'Сброс: '+usageTime(window.reset_at) :
      window.reset_text || window.reset_range ? 'Точное время сброса не сообщено.' : 'Сброс: нет данных'];
    if (window.reset_text) parts.push('При чтении: '+window.reset_text);
    if (window.reset_range) parts.push('Диапазон сброса: '+usageTime(window.reset_range.earliest)+' — '+usageTime(window.reset_range.latest));
    return '<p class="hint orch-reset">'+parts.map(esc).join('<br>')+'</p>';
  }
  function usageHTML(v, snap, live) {
    const usage = snap.usage;
    if (!usage) return '<section class="orch-usage"><h4>Лимиты и расход</h4><p class="hint">Снимок лимитов ещё не получен.</p></section>';
    const names = {codex:"Codex",kimi:"Kimi",qwen:"Qwen",factory:"Factory",claude:"Claude",google:"Google / Antigravity",zai:"z.ai (GLM)"};
    const states = {ok:"данные получены",stale:"устарело",error:"ошибка чтения",exhausted:"лимит исчерпан",unavailable:"недоступно",unsupported:"источник не подтверждён"};
    const providers = (usage.providers || []).map(item => {
      if (v.page && window.PultQuota) return window.PultQuota.renderProvider(item,usage);
      const at = Date.parse(item.source_at || item.fetched_at), age = Number.isFinite(at) ? Math.max(0,(Date.now()-at)/1000) : null;
      const stale = item.stale || (age !== null && age > (usage.stale_seconds || 600));
      const previous = stale || item.status === "error";
      const windows = (item.windows || []).map(w => '<div class="orch-window"><b>'+esc(w.label || w.id)+'</b>'+
        (w.window_minutes != null ? '<span class="orch-meta">Окно: '+esc(w.window_minutes)+' мин</span>' : '')+
        '<dl><dt>Осталось</dt><dd class="orch-remaining">'+usageMetric(w.remaining, item.source_kind === 'factory_native_limits')+'</dd><dt>Использовано</dt><dd>'+usageMetric(w.used, item.source_kind === 'factory_native_limits')+'</dd></dl>'+
        usageReset(w)+'</div>').join('');
      const credits = item.credits == null ? '' : '<div class="orch-credits"><b>Кредиты — отдельно от подписки</b>'+item.credits.map(c =>
        '<p>'+esc(c.label)+': '+(c.unlimited === true ? 'без ограничений' : c.balance == null ? 'нет данных' : esc(c.balance)+' credits')+'</p>').join('')+'</div>';
      const session = item.session_usage == null ? '' : '<div class="orch-session"><b>Токены сеанса — отдельно от подписки</b>'+Object.entries(item.session_usage).map(([key,value]) => '<p>'+esc(key)+': '+esc(value == null ? 'нет данных' : value)+'</p>').join('')+'</div>';
      const heading = v.page ? 'h3' : 'h5';
      return '<article class="orch-provider" data-usage-provider="'+esc(item.provider)+'"><'+heading+'>'+esc(names[item.provider] || item.provider)+'</'+heading+'>'+
        '<p class="orch-usage-state">'+esc(states[item.status] || item.status)+(stale && item.status !== 'stale' ? ' · устарело' : '')+'</p>'+
        (previous && item.fetched_at ? '<p class="orch-last-known">Последнее известное значение</p>' : '')+
        '<p class="hint">Аккаунт: '+esc(item.account_label || 'не указан')+'</p>'+
        (v.page ? '<p class="hint">Источник подписки: '+esc(item.pool_ref || 'не указан')+' · учётная запись не проверена</p>' : '')+
        (item.model ? '<p class="hint">Модель: '+esc(item.model)+' · усилие: '+esc(item.effort || 'по умолчанию')+'<br>Источник модели: '+esc(item.metadata_source || 'не указан')+'</p>' : '')+
        (item.error ? '<p class="orch-usage-error">'+esc(item.error)+'</p>' : '')+
        (item.note ? '<p class="hint">'+esc(item.note)+'</p>' : '')+windows+credits+session+
        '<details data-section="usage-'+esc(item.provider)+'"><summary>Источник и время</summary><p>'+esc(item.source_kind || 'источник не подтверждён')+' · '+esc(item.source_detail || 'нет данных')+'</p>'+
        '<p>Получено: '+esc(usageTime(item.fetched_at))+'<br>Время источника: '+esc(usageTime(item.source_at))+'<br>Последняя попытка: '+esc(usageTime(item.attempted_at))+'</p></details>'+
        '<p class="hint orch-age">'+(age == null ? 'Возраст данных неизвестен' : 'Возраст данных: '+esc(Math.floor(age/60))+' мин')+'</p></article>';
    }).join('');
    if (v.page) return '<div class="orch-usage-grid">'+providers+'</div>';
    return '<section class="orch-usage"><div class="orch-usage-head"><h4>Лимиты и расход</h4>'+
      (v.can && live ? '<button class="btn small" type="button" data-orch-action="usage_refresh"'+(usage.collecting || v.usageRequest ? ' disabled' : '')+'>Обновить лимиты</button>' : '')+'</div>'+
      '<p class="hint">'+(usage.collecting ? 'Чтение выполняется. ' : '')+(v.usageRequest ? 'Запрос передаётся координатору. ' : '')+
      'Окна и аккаунты показаны отдельно. Авточтение: '+esc(usage.auto_seconds)+' с; ручное — не чаще '+esc(usage.manual_seconds)+' с. '+(!live ? 'Сохранённый снимок завершённого запуска.' : '')+'</p>'+
      '<div class="orch-usage-grid">'+providers+'</div><p class="hint">'+esc(usage.task_usage_note || 'Расход задачи не измерен: подписка общая, возможна параллельная работа.')+'</p></section>';
  }
  function render(v) {
    const d = v.data, snap = d.snapshot || {}, agents = snap.agents || [], live = ["started","working","blocked"].includes(d.run.status);
    const open = [...v.el.querySelectorAll("details[open]")].map(el => el.dataset.agentId || el.dataset.section).filter(Boolean);
    const positions = new Map([...v.el.querySelectorAll('details[data-section] pre')].map(el => [el.parentElement.dataset.section,[el.scrollTop,el.scrollLeft]]));
    const draft = v.el.querySelector("textarea");
    if (draft) v.draft = draft.value;
    const selected = v.el.querySelector('select[name="agent"]');
    if (selected) v.selected = selected.value;
    const focus = document.activeElement;
    if (focus && v.el.contains(focus) && /^(TEXTAREA|SELECT)$/.test(focus.tagName)) return;
    const questions = (snap.questions || []).map(q => '<div class="orch-question"><b>'+(!live ? 'Сохранённый вопрос: ' : '')+esc(who(snap,q.agent))+'</b><p>'+esc(q.text)+'</p></div>').join("");
    const permissions = (live ? agents : []).filter(a => ['permission','attention'].includes(a.status)).map(a => '<div class="orch-question"><b>Нужно ваше действие: '+esc(a.provider)+'</b><p>Клиент ожидает разрешения. Проверьте запрос на снимке перед подтверждением.</p><button class="btn small" type="button" data-orch-show="'+esc(a.id)+'">Показать запрос и кнопки управления</button></div>').join('');
    const opts = agents.map(a => '<option value="'+esc(a.id)+'"'+((v.selected || snap.leader) === a.id ? ' selected' : '')+'>'+esc(who(snap,a.id))+'</option>').join("");
    const controls = v.can && live && agents.length ? '<form class="orch-control"><label class="f"><span>Кому ответить или передать уточнение</span><select class="sel" name="agent">'+opts+'</select></label>'+
      '<textarea class="ta short" maxlength="4000" name="text" aria-label="Ответ или уточнение оркестру" placeholder="Ответ на вопрос или изменение задачи">'+esc(v.draft || "")+'</textarea>'+
      '<div class="actions"><button class="btn small primary" type="submit">Передать</button><button class="btn small" type="button" data-orch-action="checkpoint">Сохранить состояние</button>'+
      '<button class="btn small" type="button" data-orch-action="'+(snap.phase === "paused" ? 'resume' : 'pause')+'">'+(snap.phase === "paused" ? 'Продолжить' : 'Запросить паузу')+'</button></div>'+
      '<p class="hint">Уточнения получит вся команда; адресат ответит первым. Во время операции сообщение ждёт готовности ввода. Разрешения инструментов подтверждаются отдельно на показанном экране. Немедленная остановка всей команды — кнопкой «Остановить» карточки.</p></form>' : "";
    const list = (v.events || []).filter(e => !v.filter || e.agent === v.filter);
    const history = list.slice(-150).map(e => '<li><details data-section="event-'+e.id+'"><summary>'+esc(kinds[e.kind] || e.kind)+' · '+esc(who(snap,e.agent))+' · '+esc(new Date(e.at).toLocaleTimeString())+'</summary><pre>'+esc(e.text)+'</pre></details></li>').join("");
    const pending = (d.controls || []).slice(0,8).map(c => '<li>'+esc(actions[c.kind] || c.kind)+' — '+esc({pending:"в очереди",claimed:"передаётся",delivered:"передано",failed:"не передано"}[c.status] || c.status)+(c.result ? ': '+esc(c.result) : '')+'</li>').join("");
    const final = !live ? '<div class="orch-question orch-outcome" role="status"><b>Запуск завершён: '+esc(labels[d.run.status] || d.run.status)+'</b>'+
      (d.run.reason ? '<p>'+esc(d.run.reason)+'</p>' : '')+'<p class="notes">'+esc(d.run.result || snap.checkpoint || 'Подтверждённый итог задачи не сохранён. См. последние сообщения участников.')+'</p></div>' : '';
    const notice = (d.notices || [])[0];
    const delivery = notice ? '<p class="hint orch-delivery" role="status">'+esc(notice.status === 'sent' ?
      'Уведомление отправлено в Telegram '+new Date(notice.delivered_at).toLocaleString() :
      notice.status === 'retry' ? 'Уведомление пока не доставлено; Пульт повторит отправку. '+notice.last_error :
      'Уведомление сохранено и ожидает отправки в Telegram.')+'</p>' : '';
    v.el.innerHTML = '<div class="orch-head"><h3>Оркестр</h3><span class="pill">'+esc(!live ? (labels[d.run.status] || d.run.status) : (labels[snap.phase] || labels[d.run.status] || snap.phase || "Ожидает координатора"))+'</span></div>'+
      '<p class="hint">'+esc(d.updated_at ? 'Обновлено '+new Date(d.updated_at).toLocaleString() : 'Участники появятся после запуска координатора.')+'</p>'+final+delivery+
      (snap.summary ? '<p class="orch-question" role="alert">'+esc(snap.summary)+'</p>' : '')+questions+permissions+
      '<div class="orch-agents">'+agents.map(a => agentHTML(a,v.can,live,(v.keys || {})[a.id],d.run.status)).join("")+'</div>'+
      leaderHTML(v.id,d.leader_control)+controls+'<ul class="orch-pending">'+pending+'</ul>'+
      '<p class="hint">'+esc(snap.budget_note || "")+'</p><a class="linkbtn" href="http://127.0.0.1:8080/" target="_blank" rel="noopener noreferrer">Открыть терминалы Reeves на этом ПК</a>'+
      '<details data-section="events"><summary>История вызовов, сообщений и сводок · '+(v.events || []).length+'</summary>'+ (v.more ? '<button class="btn small" type="button" data-orch-older>Раньше</button>' : '')+
      '<label class="f"><span>Участник</span><select class="sel" data-orch-filter><option value="">Вся команда</option>'+agents.map(a => '<option value="'+esc(a.id)+'"'+(v.filter === a.id?' selected':'')+'>'+esc(who(snap,a.id))+'</option>').join("")+'</select></label><ol class="orch-events">'+history+'</ol></details><p class="orch-error" role="status">'+esc(v.error || "")+'</p>';
    v.el.querySelectorAll("details").forEach(el => { if (open.includes(el.dataset.agentId || el.dataset.section)) el.open = true; });
    v.el.querySelectorAll('details[data-section] pre').forEach(el => { const pos=positions.get(el.parentElement.dataset.section); if(pos) { el.scrollTop=pos[0]; el.scrollLeft=pos[1]; } });
  }
  async function refresh(v, older=false) {
    if (!v.el.isConnected || v.loading) return;
    v.loading = true;
    try {
      const path = '/api/run/'+v.id+'/orchestra'+(v.events && v.events.length ?
        (older ? '?before='+v.events[0].id : '?after='+v.events[v.events.length-1].id) : '');
      const d = await api("GET",path);
      const merged = new Map((v.events || []).map(e => [e.id,e]));
      d.events.forEach(e => merged.set(e.id,e));
      v.events = [...merged.values()].sort((a,b) => a.id-b.id);
      v.more = !!(v.events.length && d.first_event && v.events[0].id > d.first_event);
      v.data = d; v.error = "";
      if (v.usageRequest) {
        const command=(d.controls || []).find(c => c.id === v.usageRequest);
        if (command && ['delivered','failed'].includes(command.status)) delete v.usageRequest;
      }
      Object.entries(v.keys || {}).forEach(([agent,key]) => {
        const c=(d.controls || []).find(c => c.id === key.id), a=(d.snapshot.agents || []).find(a => a.id === agent);
        if (c && ['delivered','failed'].includes(c.status)) {
          if (c.status === 'failed' || !a || a.screen_sha !== key.before || (key.settled && key.settled !== d.updated_at)) delete v.keys[agent];
          else key.settled=d.updated_at;
        }
      });
      render(v);
    } catch(e) { v.error = e.message; if (v.data) render(v); else v.el.textContent = 'Оркестр: '+e.message; }
    finally { v.loading = false; if(Object.keys(v.keys || {}).length) setTimeout(() => refresh(v),1000); }
  }
  async function control(v, body) {
    if(body.kind === 'usage_refresh') {
      if(v.usageRequest) return;
      v.usageRequest = true;
      render(v);
    }
    if(body.kind === 'key') {
      v.keys=v.keys || {};
      if(v.keys[body.agent]) return;
      v.keys[body.agent]={before:body.screen_sha};
      render(v);
    }
    try {
      const accepted=await api("POST",'/api/run/'+v.id+'/control',body);
      if(body.kind === 'usage_refresh') v.usageRequest=accepted.id;
      if(body.kind === 'key') v.keys[body.agent].id=accepted.id;
      if (body.kind === 'message') {
        v.draft = "";
        const input = v.el.querySelector('textarea');
        if (input) { input.value = ""; input.blur(); }
      }
      await refresh(v);
    } catch(e) { if(body.kind === 'key') delete v.keys[body.agent]; if(body.kind === 'usage_refresh') delete v.usageRequest; v.error = e.message; render(v); }
  }
  function mount(el) {
    if (mounted.has(el)) return;
    mounted.add(el);
    const id = el.dataset.orchestraRun;
    const old = views.get(id) || {};
    const v = Object.assign(old,{id,el,can:el.dataset.canControl==='1',loading:false});
    views.set(id,v);
    el.addEventListener('submit',ev => {
      if (!ev.target.matches('.orch-control')) return;
      ev.preventDefault(); ev.stopPropagation();
      const text = ev.target.elements.text.value.trim();
      if (text) control(v,{kind:'message',agent:ev.target.elements.agent.value,text});
    });
    el.addEventListener('click',ev => {
      const b = ev.target.closest('button'); if (!b) return;
      if (b.dataset.orchShow) {
        const agent=[...v.el.querySelectorAll('[data-agent-id]')].find(el => el.dataset.agentId === b.dataset.orchShow);
        if(agent) { agent.open=true; agent.querySelector('[data-section^="terminal-"]').open=true; agent.scrollIntoView({block:'start'}); }
        return;
      }
      if (b.hasAttribute('data-orch-older')) return void refresh(v,true);
      if (b.dataset.orchAction) control(v,{kind:b.dataset.orchAction});
      if (b.dataset.orchInterrupt) control(v,{kind:'interrupt',agent:b.dataset.orchInterrupt});
      if (b.dataset.orchKey) control(v,{kind:'key',agent:b.dataset.agent,key:b.dataset.orchKey,screen_sha:b.dataset.screen});
    });
    el.addEventListener('change',ev => { if (ev.target.hasAttribute('data-orch-filter')) { v.filter=ev.target.value; render(v); } });
    refresh(v);
  }
  function leaderHTML(id, data) {
    if (!data) return "";
    const state = data.change?.status;
    const labels = {preparing:"Ожидаем контрольную точку ведущего", waiting_accept:"Ожидаем ACK нового ведущего",
      accepted:"ACK получен, ожидаем координатор", applied:"Ведущий сменён", cancelled:"Смена ведущего отменена"};
    const status = labels[state] ? '<p class="hint" role="status">'+esc(labels[state])+'</p>' : "";
    if (["preparing","waiting_accept","accepted"].includes(state)) return status;
    if (!data.candidates.length || !data.decision_sha) {
      return status+'<p class="hint">Для смены ведущего нужны решение и ещё один участник с подтверждённой доставкой.</p>';
    }
    return status+'<form class="owner-lead-form" data-owner-lead="'+esc(id)+'" data-version="'+esc(data.task_version)+
      '" data-from="'+esc(data.from_agent)+'" data-sha="'+esc(data.decision_sha)+'">'+
      '<label class="f"><span>Новый ведущий</span><select class="sel" name="member" required><option value="">Выберите участника</option>'+
      data.candidates.map(a=>'<option value="'+esc(a.id)+'">'+esc([a.provider,a.model].filter(Boolean).join(" · ")+" · "+a.id.slice(0,8))+'</option>').join("")+
      '</select></label><button type="submit" class="btn small">Сменить ведущего</button><p class="hint" role="status"></p></form>';
  }

  const leaderRequests = new Map();
  document.addEventListener("submit", async ev => {
    const form = ev.target.closest("[data-owner-lead]");
    if (!form) return;
    ev.preventDefault();
    const id = form.dataset.ownerLead, member = form.elements.member.value;
    if (!member) return;
    const button = form.querySelector("button");
    if (button.disabled) return;
    const key = [id,form.dataset.version,form.dataset.from,member,form.dataset.sha].join("/");
    const operation = leaderRequests.get(key) || crypto.randomUUID();
    leaderRequests.set(key,operation);
    button.disabled = true;
    try {
      await api("POST", "/api/run/"+id+"/owner-leader", {operation_id:operation,
        task_version:Number(form.dataset.version),from_agent:form.dataset.from,to_agent:member,decision_sha:form.dataset.sha});
      leaderRequests.delete(key);
      form.querySelector('[role="status"]').textContent = "Запрос принят. Ожидаем контрольную точку.";
      if (views.has(id)) await refresh(views.get(id));
    } catch (error) {
      form.querySelector('[role="status"]').textContent = error.message;
      button.disabled = false;
    }
  });

  function mountRights(details) {
    if (mounted.has(details)) return;
    mounted.add(details);
    const panel = details.querySelector("[data-owner-rights-panel]");
    const path = "/api/task/"+encodeURIComponent(details.dataset.ownerRightsTask)+"/owner-rights";
    const labels = {delegate:"Передать подзадачу",handoff:"Передать карточку",leader:"Сменить ведущего"};
    let data, selected;
    function renderRights(message = "") {
      const model = data.models.find(m=>m.id===selected);
      panel.innerHTML = data.models.length ? '<form class="owner-rights-form">'+
        '<label class="f"><span>Модель</span><select class="sel" name="model"><option value="">Выберите модель</option>'+
        data.models.map(m=>'<option value="'+esc(m.id)+'"'+(m.id===selected?' selected':'')+'>'+esc(m.name)+'</option>').join("")+
        '</select></label>'+(model ? '<fieldset><legend>Разрешённые операции</legend>'+Object.entries(labels).map(([op,label])=>
          '<label><input type="checkbox" name="operation" value="'+op+'"'+(model.operations.includes(op)?" checked":model.can_add?"":" disabled")+
          '> '+label+' <code>'+op+'</code></label>').join("")+'</fieldset><button type="submit" class="btn small">Сохранить права</button>':"")+
        '<p role="status" class="hint">'+esc(message)+'</p></form>' : '<p class="hint">Нет моделей с доступом к карточке.</p>';
    }
    details.addEventListener("toggle", async () => {
      if (!details.open) return;
      try { data = await api("GET",path); renderRights(); }
      catch(error) { panel.textContent = error.message; }
    });
    panel.addEventListener("change", ev => {
      if (ev.target.name === "model") { selected = ev.target.value; renderRights(); panel.querySelector('select').focus(); }
    });
    panel.addEventListener("submit", async ev => {
      ev.preventDefault();
      const form = ev.target, submit = form.querySelector("button");
      const model = data.models.find(m=>m.id===selected);
      if (!model || submit.disabled) return;
      const chosen = new FormData(form).getAll("operation");
      submit.disabled = true;
      try {
        data = await api("PATCH",path,{actor:model.id,version:data.version,
          add:chosen.filter(x=>!model.operations.includes(x)),remove:model.operations.filter(x=>!chosen.includes(x))});
        renderRights("Права сохранены.");
      } catch(error) { form.querySelector('[role="status"]').textContent=error.message; submit.disabled=false; }
    });
  }

  window.PultOwnerLead = {render:leaderHTML};
  window.PultUsage = {render: snapshot => usageHTML({page:true}, {usage:snapshot}, true)};
  const scan = () => {
    document.querySelectorAll('[data-orchestra-run]').forEach(mount);
    document.querySelectorAll('[data-owner-rights-task]').forEach(mountRights);
  };
  new MutationObserver(scan).observe(document.body,{subtree:true,childList:true});
  scan();
  setInterval(() => { if (document.visibilityState === 'visible') views.forEach(v => refresh(v)); },5000);
})();
