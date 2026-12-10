/* The selected visual alternative belongs to this browser, not the account. */
(() => {
  'use strict';
  const variants={clear:'Ясный · impeccable',signal:'Сигнал · frontend-design',claude:'Фокус · Claude'};
  const param=new URLSearchParams(location.search).get('design');
  let selected='clear';
  try {selected=localStorage.getItem('pult-design') || selected;} catch (_) { /* Private storage may be disabled. */ }
  if (Object.hasOwn(variants,param)) {
    selected=param;
    if (!document.documentElement.hasAttribute('data-design-demo')) try {localStorage.setItem('pult-design',selected);} catch (_) {}
  }
  if (!Object.hasOwn(variants,selected)) selected='clear';
  document.documentElement.dataset.design=selected;
  const themeIcons={
    dark:'<svg viewBox="0 0 20 20" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M16.5 11.8A6.8 6.8 0 0 1 8.2 3.5a6.8 6.8 0 1 0 8.3 8.3z"/></svg>',
    light:'<svg viewBox="0 0 20 20" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"><circle cx="10" cy="10" r="3.6"/><path d="M10 2.3v1.8M10 15.9v1.8M2.3 10h1.8M15.9 10h1.8M4.6 4.6l1.3 1.3M14.1 14.1l1.3 1.3M15.4 4.6l-1.3 1.3M5.9 14.1l-1.3 1.3"/></svg>'
  };
  function currentTheme() {
    const saved=document.documentElement.dataset.theme;
    if (saved==='light' || saved==='dark') return saved;
    return matchMedia('(prefers-color-scheme:dark)').matches ? 'dark' : 'light';
  }
  function applyTheme(t, persist) {
    if (t==='light' || t==='dark') {
      document.documentElement.dataset.theme=t;
      if (persist) try {localStorage.setItem('pult-theme',t);} catch (_) {}
    }
    const btn=document.getElementById('theme-toggle');
    if (btn) {
      const cur=currentTheme();
      btn.innerHTML=cur==='dark' ? themeIcons.light : themeIcons.dark;
      btn.title=cur==='dark' ? 'Включить светлую тему' : 'Включить тёмную тему';
      btn.setAttribute('aria-label', btn.title);
    }
  }
  try {
    const st=localStorage.getItem('pult-theme');
    if (st==='light' || st==='dark') document.documentElement.dataset.theme=st;
  } catch (_) {}
  const svg=paths=>'<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'+paths+'</svg>';
  const icons={today:svg('<path d="M3 10.5L12 3l9 7.5V20a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1v-9.5z"/>'),tasks:svg('<path d="M8 6h12M8 12h12M8 18h12M3 6h.01M3 12h.01M3 18h.01"/>'),control:svg('<path d="M4 7h16M4 17h16"/><circle cx="9" cy="7" r="3" fill="var(--surface)"/><circle cx="15" cy="17" r="3" fill="var(--surface)"/>'),usage:svg('<path d="M5 20V11M12 20V4M19 20v-6"/>'),menu:svg('<path d="M4 6h16M4 12h16M4 18h16"/>')};
  window.PultDesign={
    picker:()=>'<div class="design-tools"><label>Оформление<select class="inp" data-design-picker aria-label="Оформление Пульта">'+Object.entries(variants).map(([id,label])=>'<option value="'+id+'"'+(id===document.documentElement.dataset.design ? ' selected' : '')+'>'+label+'</option>').join('')+'</select></label><a class="design-compare" href="/static/designs.html">Сравнить три варианта</a></div>'
  };
  function install() {
    applyTheme(null, false);
    const tbtn=document.getElementById('theme-toggle');
    if (tbtn) tbtn.addEventListener('click',()=>applyTheme(currentTheme()==='dark' ? 'light' : 'dark', true));
    if (document.documentElement.hasAttribute('data-design-demo')) return;
    const nav=document.createElement('nav');
    nav.className='mobile-nav';nav.setAttribute('aria-label','Основные разделы');
    nav.innerHTML='<a href="#today">'+icons.today+'<span>Сегодня</span></a><a href="#control">'+icons.control+'<span>ИИ</span></a><a href="#usage">'+icons.usage+'<span>Лимиты</span></a><button type="button" class="mobile-menu-toggle" aria-controls="side" aria-expanded="false">'+icons.menu+'<span>Ещё</span></button>';
    document.body.append(nav);
    const menu=nav.querySelector('button'),side=document.getElementById('side');
    const closeMenu=(focus=false)=>{
      document.body.classList.remove('mobile-menu-open');menu.setAttribute('aria-expanded','false');
      for (const el of document.querySelectorAll('#main,.appbar')) el.inert=false;
      if (focus) menu.focus();
    };
    menu.addEventListener('click',()=>{
      if (document.body.classList.contains('mobile-menu-open')) return closeMenu(true);
      document.body.classList.add('mobile-menu-open');menu.setAttribute('aria-expanded','true');
      for (const el of document.querySelectorAll('#main,.appbar')) el.inert=true;
      side.querySelector('button,a,select')?.focus();
    });
    document.addEventListener('click',ev=>{if(ev.target.closest('#side [data-nav],#side a')) closeMenu();});
    nav.querySelectorAll('a').forEach(link=>link.addEventListener('click',()=>closeMenu()));
    document.addEventListener('click',ev=>{
      const jump=ev.target.closest('[data-control-jump]');
      if (!jump) return;
      const group=[...document.querySelectorAll('[data-control-group]')].find(el=>el.dataset.controlGroup === jump.dataset.controlJump);
      if (group) {group.tabIndex=-1;group.focus({preventScroll:true});group.scrollIntoView({block:'start',behavior:matchMedia('(prefers-reduced-motion:reduce)').matches ? 'instant' : 'smooth'});}
    });
    document.addEventListener('keydown',ev=>{if(ev.key === 'Escape' && document.body.classList.contains('mobile-menu-open')) {ev.preventDefault();closeMenu(true);}});
    matchMedia('(min-width:761px)').addEventListener('change',ev=>{if(ev.matches) closeMenu();});
    const update=()=>{
      const view=(location.hash.slice(1).split(/[=&]/)[0] || 'all');
      const current=view === 'control' ? '#control' : view === 'usage' ? '#usage' : '#today';
      nav.querySelectorAll('a').forEach(a=>{if(a.hash === current) a.setAttribute('aria-current','page');else a.removeAttribute('aria-current');});
      closeMenu();
    };
    addEventListener('hashchange',update);update();
  }
  document.addEventListener('change',ev=>{
    if(ev.target.matches('[data-design-picker]') && Object.hasOwn(variants,ev.target.value)) {
      document.documentElement.dataset.design=ev.target.value;
      try {localStorage.setItem('pult-design',ev.target.value);} catch (_) {}
    }
    const form=ev.target.closest('[data-control-form]');
    if (form && ev.target.name === 'action') {
      const labels={message:'Передать уточнение',continue:'Продолжить работу',checkpoint:'Сохранить состояние',stop:'Остановить',pause:'Поставить на паузу',resume:'Снять паузу'};
      form.querySelector('button[type="submit"]').textContent=labels[ev.target.value] || 'Передать';
    }
  });
  if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded',install);else install();
})();
