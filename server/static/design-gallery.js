(() => {
  'use strict';
  const state={surface:'usage',width:'390',variant:'clear'};
  const labels={usage:'Лимиты',control:'Управление',card:'Карточка'};
  function render() {
    document.querySelectorAll('.comparison-switch button').forEach(button=>button.setAttribute('aria-pressed',String(state[button.closest('[data-group]').dataset.group] === button.dataset.value)));
    document.querySelectorAll('.comparison-variants button').forEach(button=>button.setAttribute('aria-pressed',String(state.variant === button.dataset.variant)));
    for(const card of document.querySelectorAll('.comparison-card')) {
      const variant=card.dataset.variant;
      const path='/static/design-previews/'+variant+'-'+state.surface+'-'+state.width+'.png';
      card.dataset.active=String(state.variant === variant);
      const link=card.querySelector('.comparison-image'),img=link.querySelector('img');
      link.href=path;img.src=path;img.width=Number(state.width);img.height=950;
      img.alt=card.querySelector('h2').textContent+': '+labels[state.surface]+', '+(state.width==='390' ? 'телефон' : 'компьютер')+', учебные данные';
      card.querySelector('.comparison-apply').href='/?design='+variant+'#'+(state.surface === 'control' ? 'control' : state.surface === 'usage' ? 'usage' : 'all');
    }
  }
  document.addEventListener('click',ev=>{
    const surface=ev.target.closest('.comparison-switch button');
    if(surface) {state[surface.closest('[data-group]').dataset.group]=surface.dataset.value;render();}
    const variant=ev.target.closest('.comparison-variants button');
    if(variant) {state.variant=variant.dataset.variant;render();}
  });
  render();
})();
