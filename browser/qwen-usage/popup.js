'use strict';
chrome.storage.local.get(['status','remaining','at']).then(s=>{
  document.querySelector('#state').textContent=(s.status||'Ожидается страница использования.')+
    (s.remaining!=null?' Осталось '+s.remaining+'%.':'')+(s.at?' '+new Date(s.at).toLocaleString():'');
});
document.querySelector('#open').onclick=()=>chrome.tabs.create({url:'https://chat.qwen.ai/settings/usage-billing'});
document.querySelector('#refresh').onclick=()=>chrome.runtime.sendMessage({type:'refresh_qwen'});
