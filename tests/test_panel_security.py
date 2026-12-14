"""Render the actual panel JavaScript with a tiny DOM sink harness (Node optional)."""
import ast
import json
import shutil
import subprocess
from pathlib import Path


def main():
    node = shutil.which("node")
    if not node:
        print("SKIP panel JavaScript execution: Node.js is not installed")
        return
    tree = ast.parse((Path(__file__).resolve().parent.parent / "rotator.py").read_text())
    panel = next(ast.literal_eval(n.value) for n in tree.body
                 if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "PANEL_HTML" for t in n.targets))
    split_end = panel.index("</section>", panel.index('<section class="split">'))
    assert 'id="events"' not in panel[panel.index('<section class="split">'):split_end]
    assert panel[split_end:].replace("</section>\n", "", 1).startswith(
        '<section class="card"><h2>Recent switches</h2><div class="timeline" id="events">')
    script = panel.split("<script>", 1)[1].split("</script>", 1)[0]
    harness = r'''
const vm = require('node:vm');
const assert = require('node:assert/strict');
const script = JSON.parse(process.argv[1]), panel = JSON.parse(process.argv[2]);
const value = '<mark data-audit="marker">&\'"</mark>';
const elements = {}, urls = [], replaced = [];
const usage = {requests:1,input_tokens:1,output_tokens:1,cache_read:0,cache_write:0,cost_usd:1};
const stats = {devices:{[value]:{last_model:value,last_account:value,key_suffix:value}},alerts:[{level:'warn',text:value}],by_device:{[value]:usage},by_model:{[value]:usage},by_account:{[value]:usage},model_devices:{[value]:{[value]:{...usage,requests:3,cost_usd:2},[value+'-2']:{...usage,requests:7,cost_usd:1}},only:{[value]:{...usage,requests:5}}},periods:{since:value,account_since:value,'7d':{device:{[value]:usage},model:{[value]:usage},account:{[value]:usage}},'30d':{device:{[value]:usage},model:{[value]:usage},account:{[value]:usage}},all:{device:{[value]:usage,[value+'-gone']:usage},model:{[value]:usage},account:{[value]:usage}},trend:{[value]:[0,1,2]}}};
const status = {version:{version:value,revision:'0123456789abcdef0123456789abcdef01234567'},accounts:{[value]:{priority:100,private_to:[value,value+"-2"],reset_5h:1793883600,reset_7d:1793883600,reset_5h_in_min:30,reset_7d_in_h:50}},active_account:value,strategy:value,switch_threshold:.8,switch_threshold_7d:.98,recent_events:[{ts:value,from:value,to:value,reason:value}],weekly:{series:[[0,0,100],[3600,10,100]],projection:[[3600,10,100],[7200,100,100]],rate_per_day:5,eta:7200,back:9000,back_account:value,capacity:200,rate_calc:{recent_days:7,older_weight:value,history_days:14,min_h:1,history_h:336,recent_h:168,older_h:168,recent_rise:60,older_rise:42},demand:{week_pct:410.4,capacity_pct:400,accounts_needed:value,shortfall_pct:10.4,note:null}}};
const makeStorage=(init)=>{const m=new Map(Object.entries(init||{}));return {m,getItem:k=>m.has(k)?m.get(k):null,setItem:(k,v)=>{m.set(k,String(v))},removeItem:k=>{m.delete(k)}}};
const makeContext=(search,storage,code)=>{
  const els={}, calls=[], repl=[];
  const ctx=vm.createContext({URL,URLSearchParams,location:{search,href:'http://proxy/rotate/panel'+search},history:{replaceState:(_a,_b,url)=>repl.push(url)},sessionStorage:storage,document:{getElementById:id=>els[id]??=( {innerHTML:'',textContent:''} )},setInterval:()=>{},fetch:async(url,opts)=>{calls.push({url,opts});return {status:code,json:async()=>url.includes('/status')?status:stats}}});
  return {ctx,els,calls,repl};
};
const boot=async(search,storage,code=200)=>{const c=makeContext(search,storage,code);vm.runInContext(script,c.ctx,{timeout:1000});await vm.runInContext('refresh()',c.ctx,{timeout:1000});return c};
const bearers=c=>c.calls.map(({opts})=>opts.headers.Authorization);
const context = vm.createContext({URL,URLSearchParams,location:{search:'?key=fake-viewer-key',href:'http://proxy/rotate/panel?key=fake-viewer-key'},history:{replaceState:(_a,_b,url)=>replaced.push(url)},sessionStorage:makeStorage(),document:{getElementById:id=>elements[id]??=( {innerHTML:'',textContent:''} )},setInterval:()=>{},fetch:async(url,opts)=>{urls.push({url,opts});return {json:async()=>url.includes('/status')?status:stats}}});
(async()=>{
  vm.runInContext(script,context,{timeout:1000});
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert.equal(context.sessionStorage.getItem('claude-rotate-key'),'fake-viewer-key','first load must store the key');
  assert(replaced.every(url=>!url.includes('key=')));
  assert(urls.every(({url,opts})=>!url.includes('key=')&&opts.headers.Authorization==='Bearer fake-viewer-key'));
  assert(elements.weekly.innerHTML.includes('class="hit"'),'shortfall band not drawn');
  assert(elements.devices.innerHTML.includes('removed'),'removed device not listed');
  assert(elements.weekly.innerHTML.includes('At that rate a week needs 410% of one weekly quota: &lt;mark data-audit=&quot;marker&quot;&gt;&amp;&#39;&quot;&lt;/mark&gt; weight-1 accounts; you have 400%.'),'demand line missing or unescaped');
  assert(!elements.weekly.innerHTML.includes('58.5') && !elements.weekly.innerHTML.includes('per week') && elements.weekly.innerHTML.split('At the current rate').length===2,'the demand line must print no second rate');
  const E='&lt;mark data-audit=&quot;marker&quot;&gt;&amp;&#39;&quot;&lt;/mark&gt;', rcalc=()=>elements['rate-calc'].innerHTML;
  assert(panel.includes('popovertarget="rate-calc"') && panel.includes('id="rate-calc" popover'),'the How button or the popover is missing');
  // the weekly card has the two-line header: a .card-head (h2 and .seg), then a .card-sub
  assert(panel.includes('<div class="card-head"><h2>Weekly quota, all accounts</h2><span class="seg" id="wk-period"></span></div>'),'.card-head with the h2 and selector missing for wk-period');
  assert(/<div class="card-sub"><span id="wk-head">[^<]*<\/span>\s*<span class="legend">[\s\S]*?<button class="linkbtn" id="tbl">Table<\/button><\/div>/.test(panel),'the weekly .card-sub must hold wk-head, the legend and the Table button');
  // By model and By account keep one h2 line: title, the since note, then the selector, with no card-head or card-sub
  for(const [title,since,seg] of [['By model','model-since','period'],['By account','acct-since','acct-period']]){
    assert(panel.includes(`<div class="card"><h2>${title} <span id="${since}" class="muted"></span><span class="seg" id="${seg}"></span></h2>`),title+' must keep its one-line h2 with the since note beside the title');
    assert(!new RegExp(`<div class="card-(head|sub)"[^>]*>(?:(?!</div>)[\\s\\S])*(<h2>${title}|id="${since}")`).test(panel),title+' must not use a card-head or card-sub');
  }
  assert(!panel.includes('.card-sub:empty'),'the .card-sub:empty rule must be gone');
  for(const line of ['<p><b>Burn rate working</b></p>',
    '<p>Window: the last 14 days, 14 days of history measured.</p>',
    '<p>Last 7 days, weight 1: 168 h with an account available; usage rose 60%.</p>',
    `<p>Older, weight ${E}: 168 h; usage rose 42%.</p>`,
    `<p>Rate = (60 + ${E} x 42) / (168 + ${E} x 168) h x 24 = 5% of a weekly quota per day (inputs rounded).</p>`,
    '<p>Counts only time when an account was under its allowance and hard limit.</p>',
    `<p>Demand: 7 x 5 = 410.4% a week; / 100 per weight-1 account, rounded up = ${E}.</p>`])
    assert(rcalc().includes(line),'working line missing or unescaped: '+line);
  assert(!rcalc().includes('<mark') && !rcalc().includes('A rate needs'),'the working holds raw markup or a note line with a rate');
  status.weekly.demand=null;
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(!rcalc().includes('Demand:') && !rcalc().includes('<mark'),'a null demand must leave the Demand line out');
  const keepRate=status.weekly.rate_per_day;
  Object.assign(status.weekly,{rate_per_day:null,note:value});
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(rcalc().includes(`<p>${E}</p><p>A rate needs 1 h with an account available.</p>`) && !rcalc().includes('Rate =') && !rcalc().includes('<mark'),'the note and the minimum are missing or unescaped');
  assert(rcalc().includes('<p>Last 7 days, weight 1:'),'the inputs stay shown with a note');
  status.weekly.rate_per_day=keepRate; delete status.weekly.note;
  status.weekly.demand={week_pct:null,capacity_pct:null,accounts_needed:null,shortfall_pct:null,note:value};
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(elements.weekly.innerHTML.includes('<div class="sentence">&lt;mark') && !elements.weekly.innerHTML.includes('<mark'),'demand note missing or unescaped');
  assert(!elements.weekly.innerHTML.includes('weight-1'),'null demand must show the note only');
  const monthHtml=()=>elements.weekly.innerHTML;
  assert(!monthHtml().includes('Last 30') && !monthHtml().includes('At 5h limit'),'no weekly.month must render no month summary');
  status.weekly.month=null;
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(!monthHtml().includes('days: used') && !monthHtml().includes('At 5h limit'),'a null weekly.month must render nothing');
  status.weekly.month={spent_pct:260,capacity_pct:642.9,all_spent_h:120,days:30,accounts:{[value]:{spent_pct:170,limited_7d_h:120,limited_5h_h:48,known_5h_h:720}}};
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(monthHtml().includes(`<div class="sentence">Last 30 days: used 260% of 642.9% weekly quota available; every account spent for 120 h.</div>`),'the month sentence is missing');
  assert(monthHtml().includes(`<tr><td>${E}</td><td>170%</td><td>120 h</td><td>48 h</td></tr>`) && !monthHtml().includes('recorded'),'the month table row is missing or unescaped');
  status.weekly.month.accounts[value].known_5h_h=240;
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(monthHtml().includes('<td>48 h of 240 h recorded</td>') && !monthHtml().includes('<mark'),'short 5h data must show of K h recorded');
  status.weekly.month.accounts={};
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(monthHtml().includes('Last 30 days: used') && !monthHtml().includes('<th>Account</th>'),'no accounts must show the sentence only');
  delete status.weekly.month;
  assert(!monthHtml().includes('Without each account') && !monthHtml().includes('Demand unserved'),'an absent weekly.without must render nothing');
  status.weekly.without={note:value};
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(monthHtml().includes(`<div class="sentence">${E}</div>`) && !monthHtml().includes('Demand unserved') && !monthHtml().includes('<mark'),'a note-only weekly.without must show the escaped note and no table');
  status.weekly.without={baseline:{all_spent_h:12.5,unserved_pct:3.2},accounts:{[value]:{all_spent_h:40,unserved_pct:21.4},b:{all_spent_h:20,unserved_pct:9}},days:30,no_5h:[value,'b']};
  await vm.runInContext('refresh()',context,{timeout:1000});
  const wo=monthHtml(), base=wo.indexOf('<td>All accounts</td><td>12.5 h</td><td>3.2%</td>');
  assert(base>0 && wo.indexOf(`<td>Without ${E}</td><td>40 h</td><td>21.4%</td>`)>base && wo.indexOf('<td>Without b</td><td>20 h</td><td>9%</td>')>base,'the baseline row must come first, then each account with escaped names');
  assert(wo.includes('<th>Every account spent</th><th>Demand unserved</th>') && wo.includes('the last 30 days replayed'),'the table header or caption is missing');
  assert(wo.includes(`${E}, b have too little 5h data and are modelled on weekly quota only.`) && !wo.includes('<mark'),'the no_5h names must be escaped in the limits sentence');
  status.weekly.without.no_5h=[];
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(!monthHtml().includes('too little 5h data') && monthHtml().includes('30-min samples'),'no no_5h names must drop that clause only');
  delete status.weekly.without;
  for(const id of ['pills','accounts','weekly','alerts','devices','models','by-account','events','model-pie','account-pie','ver','model-since']){
    assert(!elements[id].innerHTML.includes('<mark'),id+' contains raw markup');
    assert(elements[id].innerHTML.includes('&lt;mark'),id+' lost escaped text');
  }
  assert(!elements.models.innerHTML.includes('from '),'7 d must list no devices per model');
  assert(!/\.session\b|session_id|"session"/.test(script),'the panel must not read a session id');
  assert(elements.ver.innerHTML.includes('claude-rotate &lt;mark') && elements.ver.innerHTML.endsWith('&middot; 0123456'),'footer must show the escaped version and 7 revision characters');
  assert(!elements.ver.innerHTML.includes('0123456789'),'revision not cut to 7 characters');
  assert(elements.accounts.innerHTML.includes('private to &lt;mark') && elements.accounts.innerHTML.includes('&lt;/mark&gt;-2'),'private badge missing or unescaped');
  const slices=id=>(elements[id].innerHTML.match(/class="slice"/g)||[]).length;
  assert(slices('model-pie')===1 && slices('account-pie')===1 && elements['model-pie'].innerHTML.includes('<svg'),'one row must draw one slice');
  assert(elements['model-pie'].innerHTML.includes('100%'),'single slice legend must read 100%');
  const keepStats={by_model:stats.by_model,by_account:stats.by_account,m7:stats.periods['7d'].model};
  const many={}; for(let i=0;i<8;i++) many['m'+i]={...usage,cost_usd:10-i};
  stats.periods['7d'].model=many; stats.by_model={only:usage};
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert.equal(slices('model-pie'),7,'8 models must draw 6 named slices plus other');
  assert(elements['model-pie'].innerHTML.includes('<span>other</span>') && elements['model-pie'].innerHTML.includes('<span>m5</span>') && !elements['model-pie'].innerHTML.includes('<span>m6</span>'),'other legend entry wrong');
  elements.period.onclick({target:{dataset:{p:'24 h'}}}); await vm.runInContext('refresh()',context,{timeout:1000});
  assert.equal(slices('model-pie'),1,'the 24 h period must redraw the model pie');
  assert.equal(elements['model-since'].innerHTML,'','24 h must show no since note on By model');
  stats.by_model={[value]:usage,only:usage};
  await vm.runInContext('refresh()',context,{timeout:1000});
  const mt=()=>elements.models.innerHTML;
  assert(mt().includes(`<tr data-m="${E}"><td>&#9656; ${E}</td>`),'a two-device model must show the collapsed marker and data-m');
  assert(!mt().includes('class="dev"'),'models must start collapsed');
  assert(!mt().includes('data-m="only"') && mt().includes('<td>only</td>') && !mt().includes('&#9656; only'),'a one-device model must show no marker');
  assert(!mt().includes('from '),'no from line may remain');
  const tr=(m)=>({dataset:{m}});
  elements.models.onclick({target:{closest:sel=>{assert.equal(sel,'tr[data-m]'); return tr(value)}}});
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(mt().includes(`<tr data-m="${E}"><td>&#9662; ${E}</td>`),'a clicked model must show the expanded marker');
  const devRows=mt().split('<tr').filter(r=>r.startsWith(' class="dev"'));
  assert.equal(devRows.length,2,'an expanded two-device model must list two device rows');
  assert(devRows[0].includes(`<td>${E}</td><td>3</td>`) && devRows[1].includes(`<td>${E}-2</td><td>7</td>`),'device rows must hold escaped names and their own requests, sorted by cost');
  assert(!mt().includes('<mark'),'device rows hold raw markup');
  elements.period.onclick({target:{dataset:{p:'7 d'}}}); await vm.runInContext('refresh()',context,{timeout:1000});
  assert(!mt().includes('class="dev"') && !mt().includes('data-m='),'7 d must show no device rows or markers');
  elements.period.onclick({target:{dataset:{p:'24 h'}}}); await vm.runInContext('refresh()',context,{timeout:1000});
  assert.equal(mt().split('class="dev"').length-1,2,'the expanded set must survive a period switch');
  elements.models.onclick({target:{closest:()=>tr(value)}});
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(!mt().includes('class="dev"') && mt().includes('&#9656;'),'a second click must collapse the model');
  elements.models.onclick({target:{closest:()=>null}});
  stats.by_model={only:usage};
  elements.period.onclick({target:{dataset:{p:'7 d'}}}); await vm.runInContext('refresh()',context,{timeout:1000});
  assert.equal(slices('model-pie'),7,'the 7 d period must redraw the model pie');
  for(const [sel,el,name] of [['period','model-since','By model'],['acct-period','acct-since','By account']]){
    elements[sel].onclick({target:{dataset:{p:'All time'}}}); await vm.runInContext('refresh()',context,{timeout:1000});
    assert(elements[el].innerHTML.includes('since &lt;mark') && !elements[el].innerHTML.includes('<mark'),'All time must show the escaped since note on '+name);
  }
  // 7 d and 30 d show the since note only when the data starts after the range's first day (7 d from 6 days back, 30 d from 29); 24 h never does
  const isoAgo=n=>{const d=new Date(vm.runInContext('Date.now()',context)-n*86400000);return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0')};
  for(const [sel,el,key] of [['period','model-since','since'],['acct-period','acct-since','account_since']]) for(const [p,ago,show] of [['7 d',10,false],['30 d',10,true],['30 d',40,false],['24 h',10,false]]){
    stats.periods[key]=isoAgo(ago);
    elements[sel].onclick({target:{dataset:{p}}}); await vm.runInContext('refresh()',context,{timeout:1000});
    assert.equal(elements[el].innerHTML,show?'since '+isoAgo(ago):'',`${el} at ${p} with history ${ago} days back`);
  }
  stats.periods.since=value; stats.periods.account_since=value;
  elements.period.onclick({target:{dataset:{p:'7 d'}}}); await vm.runInContext('refresh()',context,{timeout:1000});
  assert(!elements['acct-since'].innerHTML,'24 h must show no since note');
  const acct7=stats.periods['7d'].account, manyAcct={}; for(let i=0;i<8;i++) manyAcct['a'+i]={...usage,cost_usd:10-i};
  stats.periods['7d'].account=manyAcct;
  elements['acct-period'].onclick({target:{dataset:{p:'7 d'}}}); await vm.runInContext('refresh()',context,{timeout:1000});
  assert.equal(slices('account-pie'),7,'the 7 d period must redraw the account pie');
  assert(elements['by-account'].innerHTML.includes('<td>a5</td>'),'the 7 d period must redraw the account table');
  assert.equal(slices('model-pie'),7,'the account toggle must leave the model pie alone');
  assert(elements['acct-since'].innerHTML.includes('since &lt;mark') && !elements['acct-since'].innerHTML.includes('<mark'),'since note missing or unescaped');
  assert(elements['acct-period'].innerHTML.includes('data-p="7 d" class="on"'),'7 d button not marked');
  elements['acct-period'].onclick({target:{dataset:{p:'24 h'}}}); await vm.runInContext('refresh()',context,{timeout:1000});
  assert.equal(slices('account-pie'),1,'the 24 h period must go back to by_account');
  stats.periods['7d'].account=acct7;
  assert(panel.includes('.accounts>.card:last-child:nth-child(odd){grid-column:1/-1;justify-self:center'),'odd last card rule missing');
  assert(/\.pie\{[^}]*justify-content:center/.test(panel),'pie not centred');
  stats.by_model={}; stats.periods['7d'].model={}; stats.by_account={x:{...usage,cost_usd:0}};
  await vm.runInContext('refresh()',context,{timeout:1000});
  for(const id of ['model-pie','account-pie']) assert(elements[id].innerHTML.includes('no usage') && !elements[id].innerHTML.includes('<svg'),id+' must show no usage');
  stats.by_model=keepStats.by_model; stats.by_account=keepStats.by_account; stats.periods['7d'].model=keepStats.m7;
  await vm.runInContext('refresh()',context,{timeout:1000});
  const titles=elements.accounts.innerHTML.match(/title="[^"]*2026-11-05 13:00 UTC"/g)||[];
  assert.equal(titles.length,2,'5h and 7d reset spans need a UTC title');
  const acct=(extra)=>{status.accounts={flat:Object.assign({priority:100},extra)};return vm.runInContext('refresh()',context,{timeout:1000}).then(()=>elements.accounts.innerHTML)};
  const noBadge=(h,m)=>assert(!h.includes('class="badge">weekly cap') && !h.includes('class="badge">paced'),m+': header badge still drawn');
  const capLine=(p)=>`<span class="cap" style="left:${p}%" title="weekly cap ${p}%: the hatched part is not available"></span>`;
  let html=await acct({weekly_cap:.5,weekly_pacing:false,weekly_allowance:.5,effective_util_7d:.2});
  assert(html.includes('<span class="hatch" style="left:50%"></span>') && html.includes(capLine(50)) && html.includes('aria-label="7d usage 20%, weekly cap 50%"'),'flat cap marks wrong');
  assert(html.includes('<span class="hatch" style="left:50%"></span><i style='),'hatch must precede the fill');
  assert(!html.includes('class="pace') && !html.includes('tagged') && !html.includes('reached') && !html.includes('paced'),'flat cap shows pacing or reached');
  noBadge(html,'flat');
  html=await acct({weekly_cap:.5,weekly_pacing:true,weekly_allowance:.1071,effective_util_7d:.05});
  assert(html.includes('<span class="pace" style="left:10.71%" title="paced allowance 11% of 50% limit"><b>11%</b></span>') && html.includes('class="meter tagged"') && html.includes(capLine(50)) && !html.includes('reached'),'paced cap marks wrong');
  assert(html.includes('aria-label="7d usage 5%, paced allowance 11% of 50% limit"'),'paced aria-label wrong');
  assert(!html.includes('now of'),'old paced wording still drawn (cap)');
  assert(html.includes('<span class="hatch" style="left:50%"></span><i style='),'hatch must precede the fill (paced)');
  noBadge(html,'paced');
  html=await acct({weekly_cap:null,weekly_pacing:true,weekly_allowance:.1071,effective_util_7d:.05});
  assert(html.includes('title="paced allowance 11% of 100% limit"><b>11%</b></span>') && !html.includes('class="cap"') && !html.includes('class="hatch"'),'paced without a cap wrong');
  assert(!html.includes('now of'),'old paced wording still drawn (no cap)');
  noBadge(html,'paced no cap');
  for(const [al,cls] of [[.03,'pace lo'],[.97,'pace hi'],[.5,'pace']]){
    html=await acct({weekly_cap:null,weekly_pacing:true,weekly_allowance:al,effective_util_7d:0});
    assert(html.includes(`class="${cls}" style=`),'tag placement wrong for '+al);
  }
  html=await acct({weekly_cap:.5,weekly_pacing:true,weekly_allowance:.1071,effective_util_7d:.2});
  assert(html.includes('paced allowance reached') && html.includes(', reached"'),'paced reached missing');
  noBadge(html,'paced reached');
  html=await acct({weekly_cap:.5,weekly_pacing:false,weekly_allowance:.5,effective_util_7d:.6});
  assert(html.includes('weekly cap reached'),'flat reached missing');
  html=await acct({weekly_cap:.5,weekly_pacing:false,weekly_allowance:.5,effective_util_7d:1});
  assert(html.includes('limit reached') && !html.includes('weekly cap reached'),'full use must say limit reached');
  // 5h meter over the 0.8 switch point: reserve about to expire says so, otherwise "past switch point"
  html=await acct({effective_util_5h:.96,reserve_spendable:true});
  assert(html.includes('spending reserve before reset') && !html.includes('past switch point'),'reserve_spendable 5h label missing');
  html=await acct({effective_util_5h:.96,reserve_spendable:false});
  assert(html.includes('past switch point') && !html.includes('spending reserve'),'non-reserve 5h label wrong');
  html=await acct({effective_util_5h:.5,reserve_spendable:true});
  assert(!html.includes('past switch point') && !html.includes('spending reserve'),'under the threshold must show no label');
  html=await acct({effective_util_5h:1,reserve_spendable:true});
  assert(html.includes('limit reached') && !html.includes('spending reserve'),'limit reached must win over the reserve label');
  html=await acct({weekly_cap:0,weekly_pacing:false,weekly_allowance:0,effective_util_7d:0});
  assert(html.includes('<span class="hatch" style="left:0%"></span>'),'zero cap must hatch everything');
  html=await acct({weekly_cap:null,weekly_pacing:false,weekly_allowance:null,effective_util_7d:.2});
  for(const s of ['class="hatch"','class="cap"','class="pace"','tagged','role="img"','weekly cap','paced'])assert(!html.includes(s),'unexpected '+s+' without cap or pacing');
  noBadge(html,'no limits');
  // card order: priority ascending, enabled before disabled, then config order
  status.accounts={spare:{priority:2},bench:{priority:1,disabled:true},'main-b':{priority:1},default:{priority:100},'main-a':{priority:1}};
  await vm.runInContext('refresh()',context,{timeout:1000});
  const pos=['main-b','main-a','bench','spare','default'].map(n=>elements.accounts.innerHTML.indexOf(`<b>${n}</b>`));
  assert(pos[0]>=0 && pos.every((p,i)=>i===0||p>pos[i-1]),'cards must read main-b, main-a, bench, spare, default: '+pos);
  // weekly chart fit: 14 days of history (every 6 h) ending at now, plus a 7.5-day projection
  const D=86400, t0=1000000, now14=t0+14*D, keepWeekly=status.weekly, series14=[], proj14=[[now14,50,100],[now14+7.5*D,100,100]];
  for(let t=t0;t<=now14;t+=6*3600) series14.push([t,50,100]);
  status.weekly={...keepWeekly,series:series14,projection:proj14,eta:null,demand:null,note:null};
  const scrollWidth=h=>Number(h.match(/<svg width="(\d+)" height="\d+"><rect/)[1]);
  // The span is 14 + 7.5 = 21.5 days. L=48 and R=12, so the plot area is cw-60 px.
  // cw=1094: (1094-60)/21.5 = 48.1 px per day, 40 or more, so it fits: pps=1034/21.5, and the scroll svg is
  // ceil(1034+12) = 1046 = cw-L wide, exactly the room beside the axis svg, so nothing scrolls.
  elements.weekly.clientWidth=1094;
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert.equal(scrollWidth(elements.weekly.innerHTML),1046,'14 days must fit a 1094 px card with no overflow');
  // cw=700: (700-60)/21.5 = 29.8 px per day, under 40, so the 15-day view (2 x 7.5) stays: pps=640/15=42.7,
  // and the scroll svg is ceil(21.5*42.7+12) = 930 px, wider than cw-L = 652, so it still scrolls.
  elements.weekly.clientWidth=700;
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(scrollWidth(elements.weekly.innerHTML)>652,'a narrow card must keep the scrolling chart');
  delete elements.weekly.clientWidth; status.weekly=keepWeekly;
  await vm.runInContext('refresh()',context,{timeout:1000});
  // weekly range selector: 7 d, 30 d and All time, 7 d on, the chart's rate only
  const wkBase={...keepWeekly,demand:{week_pct:410.4,capacity_pct:400,accounts_needed:3,shortfall_pct:10.4,note:null}};
  status.weekly=wkBase;
  const lastStatus=()=>urls.filter(u=>u.url.includes('/status')).pop().url, heroNow=elements.hero.textContent;
  const wkb=elements['wk-period'].innerHTML;
  assert(wkb.match(/<button /g).length===3 && wkb.includes('data-p="7 d" class="on"') && wkb.includes('data-p="30 d" class=""') && wkb.includes('>All time</button>'),'the weekly card must render 7 d, 30 d and All time with 7 d on: '+wkb);
  assert(lastStatus().endsWith('/rotate/status') && elements['wk-head'].innerHTML.includes('7 days + 7.5-day projection'),'7 d must fetch the plain status and say 7 days');
  assert(elements.weekly.innerHTML.includes('At the current rate (5%') && !elements.weekly.innerHTML.includes('30-day rate'),'7 d must say the current rate');
  const rng=(over)=>({range:'30d',since:1000,series:[[1000,33,100],[3600,10,100]],projection:[[3600,10,100],[7200,100,100]],rate_per_day:3,eta:null,back:null,back_account:null,capacity:200,note:null,...over});
  status.weekly={...wkBase,range:rng({})};
  elements['wk-period'].onclick({target:{dataset:{p:'30 d'}}}); await vm.runInContext('refresh()',context,{timeout:1000});
  assert(lastStatus().endsWith('/rotate/status?weekly_range=30d'),'30 d must fetch weekly_range=30d: '+lastStatus());
  assert(elements['wk-period'].innerHTML.includes('data-p="30 d" class="on"') && elements['wk-head'].innerHTML.includes('30 days + 7.5-day projection'),'30 d header wrong');
  assert(elements.weekly.innerHTML.includes('At the 30-day rate (3% of a weekly quota per day), no shortfall in the next 7.5 days.') && !elements.weekly.innerHTML.includes('At the current rate'),'30 d sentence wrong');
  assert(elements.weekly.innerHTML.includes('At that rate a week needs 410% of one weekly quota'),'the demand line must keep reading weekly');
  assert.equal(elements['k-rate'].textContent,'5%','the Burn rate tile must keep the 7 d rate');
  assert.equal(elements.hero.textContent,heroNow,'the hero must keep reading weekly');
  assert(elements['rate-calc'].innerHTML.includes('= 5% of a weekly quota per day'),'the Burn rate How popup must keep the 7 d rate');
  elements.tbl.onclick(); await vm.runInContext('refresh()',context,{timeout:1000});
  assert(elements.weekly.innerHTML.includes('<td>33%</td>') && !elements.weekly.innerHTML.includes('<td>0%</td><td>100%</td><td>100%</td>'),'the 30 d table must hold weekly.range.series, not weekly.series');
  elements.tbl.onclick(); await vm.runInContext('refresh()',context,{timeout:1000});
  // 30 d fit: 30 days of history ending at now plus the 7.5-day projection, 37.5 days in all (60 px of margins)
  const nowF=t0+365*D, fitSeries=(days)=>{const a=[];for(let t=nowF-days*D;t<=nowF;t+=6*3600)a.push([t,50,100]);return a};
  const fitRange=(range,days)=>({...wkBase,range:rng({range,since:nowF-days*D,series:fitSeries(days),projection:[[nowF,50,100],[nowF+7.5*D,100,100]]})});
  const labelXs=h=>[...h.matchAll(/<text x="([\d.]+)" y="262" text-anchor="middle">/g)].map(m=>Number(m[1]));
  status.weekly=fitRange('30d',30);
  elements.weekly.clientWidth=1094;
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert.equal(scrollWidth(elements.weekly.innerHTML),1046,'30 d must fit a 1094 px card with no overflow');
  let xs=labelXs(elements.weekly.innerHTML), ppd=(1094-60)/37.5;
  assert(xs.length>5 && xs.slice(1).every((x,i)=>Math.abs(x-xs[i]-2*ppd)<0.5),'a fitted 30 d chart at 1094 px must label every 2 days: '+xs);
  elements.weekly.clientWidth=700;
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert.equal(scrollWidth(elements.weekly.innerHTML),652,'30 d must fit a 700 px card with no overflow');
  xs=labelXs(elements.weekly.innerHTML); ppd=(700-60)/37.5;
  assert(xs.length>3 && xs.slice(1).every((x,i)=>Math.abs(x-xs[i]-7*ppd)<0.5),'a fitted 30 d chart at 700 px must label every 7 days: '+xs);
  elements.weekly.clientWidth=320;
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(scrollWidth(elements.weekly.innerHTML)>272,'a phone must keep the scrolling 30 d chart');
  status.weekly=fitRange('all',365);
  elements['wk-period'].onclick({target:{dataset:{p:'All time'}}});
  elements.weekly.clientWidth=1094;
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(scrollWidth(elements.weekly.innerHTML)>1046,'All time must keep the scrolling chart on a wide card');
  delete elements.weekly.clientWidth;
  // weekly header: 7 d and 30 d name the first day only when the history starts over a day after the range's first day
  const nowS=vm.runInContext('Date.now()',context)/1000, dayOf=ts=>new Date(ts*1000).toLocaleDateString([],{month:'short',day:'numeric'});
  elements['wk-period'].onclick({target:{dataset:{p:'30 d'}}});
  status.weekly={...wkBase,range:rng({since:nowS-30*D})};
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert.equal(elements['wk-head'].innerHTML,'summed weekly usage &middot; 30 days + 7.5-day projection','a full 30 d history must show no since');
  status.weekly={...wkBase,range:rng({since:nowS-10*D})};
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert.equal(elements['wk-head'].innerHTML,'summed weekly usage &middot; 30 days since '+dayOf(nowS-10*D)+' + 7.5-day projection','a short 30 d history must name its first day');
  elements['wk-period'].onclick({target:{dataset:{p:'7 d'}}});
  status.weekly={...wkBase,since:nowS-3*D};
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert.equal(elements['wk-head'].innerHTML,'summed weekly usage &middot; 7 days since '+dayOf(nowS-3*D)+' + 7.5-day projection','a short 7 d history must name its first day');
  status.weekly={...wkBase,since:nowS-7*D};
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert.equal(elements['wk-head'].innerHTML,'summed weekly usage &middot; 7 days + 7.5-day projection','a full 7 d history must show no since');
  elements['wk-period'].onclick({target:{dataset:{p:'All time'}}});
  status.weekly={...wkBase,range:rng({range:'all',since:value,note:value,rate_per_day:null,eta:null})};
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(lastStatus().endsWith('/rotate/status?weekly_range=all'),'All time must fetch weekly_range=all: '+lastStatus());
  assert(elements['wk-head'].innerHTML.includes('all time since Invalid Date + 7.5-day projection') && !elements['wk-head'].innerHTML.includes('<mark'),'All time header must show an escaped since');
  assert(elements.weekly.innerHTML.includes(`<div class="sentence">${E}</div>`) && !elements.weekly.innerHTML.includes('<mark'),'the range note must be escaped');
  assert.equal(elements['k-rate'].textContent,'5%','All time must keep the 7 d rate on the tile');
  status.weekly={...wkBase,range:rng({range:'all',since:1000,rate_per_day:4})};
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(elements['wk-head'].innerHTML.includes('all time since ') && elements['wk-head'].innerHTML.includes('7.5-day projection') && !elements['wk-head'].innerHTML.includes('Invalid'),'All time header must name the first day');
  assert(elements.weekly.innerHTML.includes('At the all-time rate (4%') && elements.weekly.innerHTML.includes('At that rate a week needs 410%') && elements.hero.textContent===heroNow,'All time sentence or headline wrong');
  elements['wk-period'].onclick({target:{dataset:{p:'7 d'}}});
  status.weekly=keepWeekly;
  await vm.runInContext('refresh()',context,{timeout:1000});
  assert(lastStatus().endsWith('/rotate/status') && elements['wk-head'].innerHTML.includes('7 days + 7.5-day projection'),'7 d must return to the plain status');
  // reload: a fresh context, the stub carried over, no ?key= in the URL
  let reload=await boot('',context.sessionStorage);
  assert(bearers(reload).length>=2 && bearers(reload).every(b=>b==='Bearer fake-viewer-key'),'reload must send the stored key');
  // a pre-filled stub with no ?key=
  let pre=await boot('',makeStorage({'claude-rotate-key':'stored-key'}));
  assert(bearers(pre).every(b=>b==='Bearer stored-key'),'stored key not sent');
  // the URL wins over the stored key, and replaces it
  const over=makeStorage({'claude-rotate-key':'stored-key'});
  let win=await boot('?key=new-key',over);
  assert(bearers(win).every(b=>b==='Bearer new-key') && over.getItem('claude-rotate-key')==='new-key','URL key must win and be stored');
  // no key anywhere and a 401: one banner, the stored key forgotten, nothing thrown
  const none=makeStorage({'claude-rotate-key':'stale-key'});
  let bad=await boot('',none,401);
  assert(bad.els.alerts.innerHTML.includes('open the panel link with ?key='),'401 banner missing');
  assert.equal(none.getItem('claude-rotate-key'),null,'401 must forget the stored key');
  assert(bad.els.pills===undefined || bad.els.pills.innerHTML==='','401 must render nothing else');
  // blocked storage: the URL key still works
  const blocked={getItem(){throw new Error('blocked')},setItem(){throw new Error('blocked')},removeItem(){throw new Error('blocked')}};
  let blk=await boot('?key=url-key',blocked);
  assert(bearers(blk).every(b=>b==='Bearer url-key'),'blocked storage must fall back to the URL key');
  console.log('panel JavaScript security checks passed');
})().catch(error=>{console.error(error);process.exitCode=1});
'''
    subprocess.run([node, "-e", harness, json.dumps(script), json.dumps(panel)], check=True)


if __name__ == "__main__":
    main()
