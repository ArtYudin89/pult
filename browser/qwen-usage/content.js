/* Isolated content script: visible quota only, no requests or login state. */
(() => {
  'use strict';
  const PAGE='https://chat.qwen.ai/settings/usage-billing';
  function readVisible(doc=document, href=location.href, now=Date.now()) {
    if(href.split(/[?#]/)[0]!==PAGE) return {status:'unavailable',error:'quota_not_visible'};
    const headings=[...doc.querySelectorAll('h1,h2,h3,h4,strong,div,span,p')].filter(el=>
      el.getClientRects().length && /^(?:Недельный лимит|Weekly (?:usage )?limit)$/i.test(el.textContent.replace(/\s+/g,' ').trim()));
    for(const heading of headings) {
      let el=heading;
      for(let depth=0;el && depth<7;depth++,el=el.parentElement) {
        const text=el.innerText;
        if(!text || text.length>1800) continue;
        const hit=text.match(/(?:Осталось|Remaining)\s*(\d+(?:[.,]\d+)?)\s*%/i) || text.match(/(\d+(?:[.,]\d+)?)\s*%\s*(?:remaining|left)/i);
        if(!hit) continue;
        const remaining=Number(hit[1].replace(',','.'));
        if(!Number.isFinite(remaining)||remaining<0||remaining>100) return {status:'unavailable',error:'invalid_quota'};
        const labels=[...el.querySelectorAll('span,p')].filter(n=>n.getClientRects().length).map(n=>n.innerText.trim());
        const reset=[...labels,...text.split('\n').map(s=>s.trim())].find(s=>/^(?:Сброс|Сбросится|Resets?)/i.test(s)) || '';
        let seconds=0,resolution=Infinity;
        for(const match of reset.matchAll(/(\d+)\s*(дней|дня|день|дн\.?|days?|d|часов|часа|час|ч\.?|hours?|hrs?|h|минуты|минут|минута|мин\.?|minutes?|mins?|m)/giu)) {
          const unit=match[2].toLowerCase(), scale=/^(?:д|d)/.test(unit)?86400:/^(?:ч|h)/.test(unit)?3600:60;
          seconds+=Number(match[1])*scale;resolution=Math.min(resolution,scale);
        }
        const range=Number.isFinite(resolution)?{
          earliest:new Date(now+Math.max(0,seconds-resolution)*1000).toISOString(),
          latest:new Date(now+(seconds+resolution)*1000).toISOString()}:null;
        return {status:'ok',source_url:PAGE,remaining_percent:remaining,reset_text:reset,
          reset_range:range,fetched_at:new Date(now).toISOString()};
      }
    }
    return {status:'unavailable',error:'quota_not_visible'};
  }
  globalThis.PultQwenVisible={read:readVisible};
  if(!globalThis.chrome?.runtime?.sendMessage) return;
  let last=0,lastValue='',timer,interval,observer,stopped=false;
  function stop() {
    stopped=true;clearTimeout(timer);clearInterval(interval);observer?.disconnect();
  }
  function publish() {
    if(stopped)return;
    try {
      if(!chrome.runtime?.id)return stop();
      const payload=readVisible(),value=payload.status+':'+payload.remaining_percent;
      if(value===lastValue && Date.now()-last<55000)return;
      last=Date.now();lastValue=value;
      chrome.runtime.sendMessage({type:'qwen_visible_quota',payload}).catch(()=>{
        if(!chrome.runtime?.id)stop();
      });
    } catch {stop();}
  }
  observer=new MutationObserver(()=>{clearTimeout(timer);timer=setTimeout(publish,250);});
  observer.observe(document.body,{childList:true,subtree:true,characterData:true});
  interval=setInterval(publish,60000);publish();
})();
