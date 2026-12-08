const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const sandbox={window:{},Date,Map,Number,String,Object};
for(const name of ['quota-ui.js','quota-timeline.js','quota-matrix.js'])vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../server/static',name),'utf8'),sandbox);
const m=sandbox.window.PultQuotaMatrix,now=Date.now(),hour=3600000,iso=offset=>new Date(now+offset*hour).toISOString();
const w=(id,label,value,h,minutes=null)=>({id,label,window_minutes:minutes,remaining:value===null?null:{value,unit:'percent'},reset_at:h===null?null:iso(h)});
const p=(provider,windows,extra={})=>({provider,status:'ok',fetched_at:iso(0),windows,...extra});
const source=providers=>({id:'pc',host:'fixture',online:true,observation:{snapshot:{providers,stale_seconds:600}}});
assert.equal(m.columnOf(w('codex:primary','codex · primary',20,5,10080)),'week');
assert.equal(m.columnOf(w('codex:secondary','codex · secondary',null,null)),'other');
assert.equal(m.columnOf(w('daily','Сутки',50,3,1440)),'other');
assert.equal(m.columnOf(w('strange','Месяц',50,3,600)),'other'); // Declared native duration wins.
assert.equal(m.columnOf(w('monthCode','Месяц · код',50,3)),'month');
assert.equal(m.columnOf(w('google','Gemini · Неделя',50,3)),'week');
const providers=[
 p('codex',[w('codex:primary','codex · primary',18,120,10080),w('codex:secondary','codex · secondary',null,null)]),
 p('kimi',[w('five','5 часов',92,2,300),w('monthTotal','Месяц · всего',68,432),w('monthCode','Месяц · код',42,432)]),
 p('factory',[{...w('five','5 часов',0,null,300),reset_text:'2 hours'}],{source_kind:'factory_native_limits'}),
 p('google',[w('gemini','Gemini · Неделя',88,120,10080),w('claude','Claude · Неделя',7,72,10080)]),
 p('qwen',[{...w('quota','Подписка',45,null),reset_range:{earliest:iso(115),latest:iso(125)}}]),
 p('claude',[w('week','Неделя',54,72,10080)],{stale:true})
];
const sources=[source(providers)],rows=m.rows(sources,'week',now);
assert.equal(rows.length,7);
assert.equal(rows[0].cells.week[0].remaining,18);
assert.equal(rows[0].cells.other.length,1);
assert.equal(rows[1].cells.month.length,2);
assert.equal(rows[1].cells.month[0].caption,'всего');
assert.equal(rows[1].cells.month[1].caption,'код');
assert.equal(rows[2].cells.short[0].reset.kind,'unknown');
assert.equal(rows[3].label,'Gemini');
assert.equal(rows[4].label,'Claude');
assert.equal(rows[5].cells.other[0].reset.kind,'range');
assert.equal(rows[6].cells.week[0].fresh,false);
assert.equal(m.resetInfo(w('week','Неделя',80,-1,10080),'week',now).passed,true);
assert.equal(m.resetInfo(w('week','Неделя',80,48,10080),'day',now).inside,false);
assert.equal(m.resetInfo(w('week','Неделя',80,48,10080),'week',now).inside,true);
assert.equal(m.rows([{...source([providers[0]]),online:false}],'week',now)[0].cells.week[0].tone,'unknown');
const time=w('five','5 часов',43,4,300),reset=m.resetInfo(time,'day',now);
assert.equal(m.timeScale(time,reset,true,now).max,80); // Four hours left in a five-hour window.
assert.equal(m.timeScale(time,reset,true,now+hour).max,60);
assert.equal(m.timeScale({...time,window_minutes:null},reset,true,now).kind,'unknown');
assert.equal(m.timeScale(time,reset,false,now).kind,'unknown');
assert.equal(m.timeScale(time,m.resetInfo(w('five','5 часов',43,6,300),'day',now),true,now).kind,'unknown');
const ranged={...time,reset_at:null,reset_range:{earliest:iso(1),latest:iso(2)}};
const rangedTime=m.timeScale(ranged,m.resetInfo(ranged,'day',now),true,now);
assert.equal(rangedTime.kind,'range');assert.equal(rangedTime.min,20);assert.equal(rangedTime.max,40);
const startedRange={...ranged,reset_range:{earliest:iso(-1),latest:iso(2)}};
assert.equal(m.timeScale(startedRange,m.resetInfo(startedRange,'day',now),true,now).min,0);
const pair=m.render([source([p('kimi',[time])])],'day',now);
assert.match(pair,/value="43"[^>]*aria-label="[^\"]*осталось 43%/);
assert.match(pair,/data-scale-kind="exact"[^>]*value="80"/);
assert.ok(pair.indexOf('class="quota-track"')<pair.indexOf('class="qmx-reset"'));
assert.ok(pair.indexOf('class="qmx-reset"')<pair.indexOf('class="qmx-time-scale"'));
assert.match(m.render([source([p('qwen',[ranged])])],'day',now),/data-scale-kind="range"/);
assert.match(m.render([source([p('kimi',[{...time,window_minutes:null}])])],'day',now),/Длительность окна неизвестна/);
assert.match(m.render([source([p('kimi',[{...time,remaining:null}])])],'day',now),/data-scale-kind="exact"/);
const missing=[source([p('codex',[w('codex:primary','codex · primary',18,120,10080),{...w('codex:secondary','codex · secondary',null,null),raw_presence:'unknown'}])])];
assert.match(m.render(missing,'week',now),/Не подтверждено окон: 1/);
assert.doesNotMatch(m.render(missing,'week',now),/class="qmx-extra"/);
const html=m.render(sources,'week',now);
assert.match(html,/Ближайший известный сброс:<\/b> Kimi/);
assert.match(html,/≈0%/);
assert.match(html,/Сброс неизвестен/);
assert.match(html,/другие окна/);
assert.match(html,/последнее известное/);
assert.doesNotMatch(html,/ style=/);
const stale=m.render([source([providers[5]])],'week',now);
assert.doesNotMatch(stale,/<meter /);
assert.match(stale,/Свежего времени сброса пока нет/);
const past=m.render([source([p('codex',[w('week','Неделя',90,-1,10080)])])],'week',now);
assert.doesNotMatch(past,/<meter /);
assert.match(past,/Нужен новый замер/);
assert.match(m.render([]),/Таблица появится после первого замера/);
assert.match(m.render([source([p('qwen',[w('x','<img src=x>',null,null)])])]),/&lt;img/);
assert.doesNotMatch(m.render([source([p('qwen',[w('x','<img src=x>',null,null)])])]),/<img /);
assert.equal(m.readDisplay(),'table');
m.saveDisplay('graph');
console.log('Quota matrix: passed native grouping, dual quota/time scales, exact/range/missing duration, Google separation, two monthly windows, stale/past/rounded values, nearest reset, horizons, XSS and CSP.');
