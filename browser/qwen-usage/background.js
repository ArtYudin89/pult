'use strict';
const PAGE='https://chat.qwen.ai/settings/usage-billing';
let config;
async function bridge(payload) {
  config ||= await (await fetch('bridge-config.json')).json();
  const response=await fetch('http://127.0.0.1:47450/qwen/usage',{
    method:'POST',headers:{'Content-Type':'application/json','X-Pult-Qwen-Bridge':config.key},
    body:JSON.stringify(payload),signal:AbortSignal.timeout(5000)});
  if(!response.ok)throw new Error('Локальный Пульт не принял данные.');
  return response.json();
}
async function refresh() {
  const tabs=await chrome.tabs.query({url:PAGE+'*'});
  for(const tab of tabs)if(tab.url?.split(/[?#]/)[0]===PAGE)await chrome.tabs.reload(tab.id);
}
chrome.runtime.onMessage.addListener((message,sender,reply)=>{
  if(message.type==='qwen_visible_quota' && sender.url?.split(/[?#]/)[0]===PAGE) {
    bridge(message.payload).then(async()=>{
      await chrome.storage.local.set({status:message.payload.status==='ok'?'Данные переданы в Пульт.':'Откройте вкладку Agent на странице использования.',
        remaining:message.payload.remaining_percent??null,at:new Date().toISOString(),readable:message.payload.status==='ok'});
      reply({ok:true});
    }).catch(async()=>{await chrome.storage.local.set({status:'Локальный сборщик Пульта недоступен.',readable:false});reply({ok:false});});
    return true;
  }
  if(message.type==='refresh_qwen' && sender.id===chrome.runtime.id && !sender.tab) {
    refresh().then(()=>reply({ok:true}));return true;
  }
});
chrome.runtime.onInstalled.addListener(()=>chrome.alarms.create('qwen_visible_refresh',{periodInMinutes:1}));
chrome.runtime.onStartup.addListener(()=>chrome.alarms.create('qwen_visible_refresh',{periodInMinutes:1}));
chrome.alarms.onAlarm.addListener(async alarm=>{
  if(alarm.name!=='qwen_visible_refresh')return;
  const state=await chrome.storage.local.get('readable');
  if(state.readable)await refresh();
});
