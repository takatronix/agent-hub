"""The flow ledger's two pages (/flow, /settings), added to the single-page UI in ui.py.

Vanilla JS and inline SVG only - no library, no CDN. Everything that comes from the ledger (agent names,
caller names, routes) goes through esc() before it reaches the DOM, and nothing dynamic is put into an
inline handler: clicks are wired with data-* attributes.
"""
from . import ui

FLOW_CSS = r"""
:root{--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05;--s5:#e24d8b;--s6:#0aac23;--s7:#9887ef;--s8:#eb6263;--s0:#6b7280}
:root[data-theme="light"]{--s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600;--s5:#ee7fac;--s6:#008a17;--s7:#6a4ce2;--s8:#ec4647;--s0:#9aa3b5}
header .nav{color:var(--mut);font-size:13px;padding:4px 10px;border-radius:999px;border:1px solid transparent;white-space:nowrap}
header .nav:hover,header .nav.cur{color:var(--fg);border-color:var(--line)}
.ftiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:12px 0 4px}
.ftile{border:1px solid var(--line);border-radius:14px;padding:10px 14px;background:var(--bg2);min-width:0}
.ftile .k{font-size:11.5px;color:var(--mut)}.ftile .v{font-size:22px;font-weight:700;line-height:1.3;white-space:nowrap}.ftile .s{font-size:11.5px;color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.fhead{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.fhead h2{flex:1 1 160px}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:999px;overflow:hidden}.seg span{padding:5px 13px;font-size:12.5px;color:var(--mut);cursor:pointer;user-select:none}.seg span.cur{background:rgba(91,140,255,.16);color:var(--fg)}
.fstate{display:inline-flex;gap:6px;align-items:center;font-size:12px;padding:3px 10px;border-radius:999px;border:1px solid var(--line);color:var(--mut);white-space:nowrap}
.fstate.ok{color:var(--ok);border-color:rgba(34,197,94,.4)}.fstate.bad{color:var(--bad);border-color:rgba(239,68,68,.5);background:rgba(239,68,68,.08)}.fstate.warn{color:var(--warn);border-color:rgba(245,158,11,.4)}
#fgraph svg,#fseries svg{display:block;width:100%}
#fgraph text,#fseries text{font-family:var(--sans);fill:var(--mut);font-size:11px}#fgraph text.nm{fill:var(--fg);font-size:12px;font-weight:600}
#fgraph .ed{fill:none;opacity:.5;transition:opacity .15s}#fgraph .hit{fill:none;stroke:transparent;cursor:pointer}#fgraph g.e:hover .ed{opacity:.95}
#fgraph .relay{fill:none;stroke:var(--dim);stroke-dasharray:3 4;stroke-width:1.2;opacity:.8}
#ftip{position:fixed;z-index:20;pointer-events:none;background:var(--card2);border:1px solid var(--line);border-radius:10px;padding:8px 11px;font-size:12px;line-height:1.5;box-shadow:0 10px 30px rgba(0,0,0,.35);max-width:320px;display:none}
#ftip b{color:var(--fg)}#ftip .sw,.fleg .sw{display:inline-block;width:9px;height:9px;border-radius:3px;margin-right:6px}
.fleg{display:flex;gap:6px 14px;flex-wrap:wrap;font-size:12px;color:var(--mut);margin-top:8px}
.ftable{border-collapse:collapse;width:100%;font-size:12.5px}.ftable th{text-align:left;color:var(--mut);font-weight:500;padding:6px 8px;white-space:nowrap;border-bottom:1px solid var(--line)}
.ftable td{padding:6px 8px;border-top:1px solid var(--line);vertical-align:top}.ftable td.n,.ftable th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.ftable tr.clk{cursor:pointer}.ftable tr.clk:hover td{background:var(--card2)}
.fscroll{overflow-x:auto}
.fchip{display:inline-block;font-size:11px;padding:1px 8px;border-radius:999px;border:1px solid rgba(245,158,11,.45);color:var(--warn);background:rgba(245,158,11,.08);margin:0 4px 2px 0;white-space:nowrap}
.fchip.bf{border-color:var(--line);color:var(--dim);background:none}.fchip.un{border-color:var(--line);color:var(--mut);background:none}
.ffilters{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px}.ffilters select{width:auto;padding:6px 10px;font-size:12.5px;max-width:200px}.ffilters label{display:flex;gap:5px;align-items:center;font-size:12.5px;color:var(--mut);cursor:pointer}.ffilters input{width:auto}
.fflags{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px}.fflag{border:1px solid var(--line);border-radius:14px;padding:10px 14px;background:var(--bg2);cursor:pointer}.fflag:hover{border-color:var(--warn)}.fflag b{font-size:20px}.fflag .d{font-size:11.5px;color:var(--mut)}
.fdet{font-family:var(--mono);font-size:11.5px;color:var(--mut);white-space:pre-wrap;word-break:break-all;margin:4px 0}
.fset{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px 18px}.fset label{display:block}.fset .k{font-size:12.5px;font-weight:600}.fset .d{font-size:11.5px;color:var(--mut);margin-bottom:5px}
.fset label:not(.fswitch){display:flex;flex-direction:column}.fset .d{flex:1}.fset input[type=number]{max-width:170px}.fswitch{display:flex;gap:8px;align-items:center}.fswitch input{width:auto}
"""

FLOW_JS = r"""
/* ---------------- flow ledger: /flow and /settings ---------------- */
let flowPeriod='24h',flowData=null,flowSeries='by_agent',flowTimer=0,flowOffset=0;
const flowF={src:'',dst:'',kind:'',failed:false,flagged:false};
const FKIND={'run.start':'ミッション開始','run.finish':'ミッション終了','task.create':'依頼','task.claim':'受け取り','task.finish':'結果','task.requeue':'回収','mcp.call':'MCP','message.post':'枠外の書き込み','artifact.add':'成果物','read.summary':'読み出し（まとめ）','auth.denied':'鍵違い','api.rejected':'断った','api.write':'記録の無い書き込み','agent.seen':'エージェント登場','agent.delete':'エージェント削除','schedule.change':'定期の変更','settings.change':'設定の変更','audit.prune':'古い行の整理','audit.alarm':'台帳の異変'};
const FFLAG={chain:['連鎖','エージェントが呼んだ先がまた別を呼んだ'],burst:['連打','同じ相手へ短い間に大量'],size:['大きい','いつもより桁違いに大きい'],night:['夜中','人の UI・定期以外からの夜中の呼び出し']};
const FOUT={ok:'成功',failed:'失敗',refused:'断った',cancelled:'中止',started:'開始',queued:'待機',claimed:'受取',requeued:'回収',alarm:'異変'};
const FSRC={'human-ui':['人の UI','var(--acc)'],cli:['CLI','var(--command)'],scheduler:['定期','var(--acc2)'],'mcp-client':['MCP の客','var(--api)'],client:['外の客','var(--kimi)'],runner:['ランナー','var(--hub)'],hub:['ハブ','var(--hub)'],unknown:['不明','var(--warn)'],agent:['エージェント','var(--claude)']};
const FSER={request:'依頼（行き）',result:'結果（帰り）',mcp:'MCP',read:'読み出し',other:'そのほか','(other)':'そのほか',hub:'ハブ（MCP・読み出し）'};
const fmtB=n=>{n=+n||0;if(n<1000)return n+' B';if(n<1e6)return(n/1e3).toFixed(n<1e4?1:0)+' KB';if(n<1e9)return(n/1e6).toFixed(n<1e7?1:0)+' MB';return(n/1e9).toFixed(1)+' GB'};
const fmtN=n=>{n=+n||0;if(n<1000)return''+n;if(n<1e6)return(n/1e3).toFixed(n<1e4?1:0)+'k';return(n/1e6).toFixed(1)+'M'};
const fmtMs=n=>n==null?'':n<1000?n+'ms':n<60000?(n/1000).toFixed(1)+'s':Math.round(n/60000)+'分';
const nodeColor=n=>n.kind==='agent'?`var(--${kindOf(n.id)==='hub'?'hub':kindOf(n.id)})`:(FSRC[n.kind]||FSRC.unknown)[1];
let flowSlots={};try{flowSlots=JSON.parse(localStorage.getItem('flow_slots')||'{}')||{}}catch(e){}
function slotOf(key,shown){if(key==='(other)')return 0;const fixed={request:1,result:2,mcp:3,read:4,other:5};if(flowSeries==='by_kind')return fixed[key]||0;if(flowSlots[key])return flowSlots[key];const used=new Set(Object.values(flowSlots));let s=0;for(let i=1;i<=8;i++)if(!used.has(i)){s=i;break}if(!s){for(const k of Object.keys(flowSlots))if(!shown.includes(k)){s=flowSlots[k];delete flowSlots[k];break}}if(!s)return 0;flowSlots[key]=s;try{localStorage.setItem('flow_slots',JSON.stringify(flowSlots))}catch(e){}return s}
function flowNav(){document.querySelectorAll('header .nav').forEach(a=>a.classList.toggle('cur',a.getAttribute('href')===location.pathname))}
window.flowRoute=function(){clearInterval(flowTimer);flowTimer=0;flowNav();const p=location.pathname;if(p!=='/flow'&&p!=='/settings')return false;if(typeof fleetViz!=='undefined')fleetViz.stop();if(es){es.close();es=null}$('#live').className='live';$('#live').innerHTML=p==='/flow'?'<b></b>30 秒ごとに更新':'';if(p==='/flow')showFlow();else showSettings();return true};
function tipShow(ev,html){const t=$('#ftip');t.innerHTML=html;t.style.display='block';const w=t.offsetWidth,h=t.offsetHeight;let x=ev.clientX+14,y=ev.clientY+14;if(x+w>innerWidth-8)x=ev.clientX-w-14;if(y+h>innerHeight-8)y=ev.clientY-h-14;t.style.left=Math.max(8,x)+'px';t.style.top=Math.max(8,y)+'px'}
function tipHide(){const t=$('#ftip');if(t)t.style.display='none'}
async function showFlow(){$('#crumb').innerHTML='/ 流れ';try{agents=(await api('/api/agents')).agents}catch(e){}
 $('#app').innerHTML=`<div id="ftip"></div>
 <div class="card"><div class="fhead"><h2>流れ <span class="tiny">誰から誰へ・どれだけ</span></h2><span id="frec"></span><span id="fchain"></span><div class="seg" id="fperiod">${[['1h','1 時間'],['24h','24 時間'],['7d','7 日'],['30d','30 日']].map(p=>`<span data-p="${p[0]}">${p[1]}</span>`).join('')}</div></div>
  <div class="ftiles" id="ftiles"></div></div>
 <div class="card"><h2>誰から誰へ</h2><div class="sub">点 = 呼んだ側（左）と受けた側（右）。線の太さ = 行きと帰りのデータ量。点線 = レシピの中で前の人の答えが渡った先（量は依頼の側に入る）。線を押すと下の一覧を絞る</div><div id="fgraph"></div></div>
 <div class="card"><h2>気になる動き <span class="tiny">印を付けるだけ。止めない</span></h2><div class="sub">しきい値は「設定」で変えられる</div><div class="fflags" id="fflags"></div></div>
 <div class="card"><div class="fhead"><h2>時間ごとの量</h2><div class="seg" id="fsermode"><span data-m="by_agent">エージェント別</span><span data-m="by_kind">種類別</span></div></div><div id="fseries"></div><div class="fleg" id="fleg"></div></div>
 <div class="card"><h2>相手ごとの表</h2><div class="sub">呼んだ側 × 受けた側。行を押すと一覧を絞る</div><div class="fscroll" id="fmatrix"></div></div>
 <div class="card"><h2>1 件ずつ <span class="tiny" id="fcount"></span></h2><div class="ffilters" id="ffilters"></div><div class="fscroll" id="fentries"></div><div style="margin-top:10px;display:flex;gap:10px;align-items:center"><button class="ghost" id="fprev" style="padding:5px 14px;font-size:12px">← 新しい方</button><button class="ghost" id="fnext" style="padding:5px 14px;font-size:12px">古い方 →</button></div></div>`;
 $('#fperiod').onclick=e=>{const p=e.target.dataset.p;if(p){flowPeriod=p;flowOffset=0;loadFlow()}};
 $('#fsermode').onclick=e=>{const m=e.target.dataset.m;if(m){flowSeries=m;renderSeries()}};
 $('#fprev').onclick=()=>{flowOffset=Math.max(0,flowOffset-50);loadEntries()};$('#fnext').onclick=()=>{flowOffset+=50;loadEntries()};
 await loadFlow();flowTimer=setInterval(()=>{if(!document.hidden&&location.pathname==='/flow')loadFlow(true)},30000);
 window.onresize=()=>{if(location.pathname==='/flow'&&flowData){renderGraph();renderSeries()}}}
async function loadFlow(quiet){try{flowData=await api('/api/audit/summary?period='+flowPeriod)}catch(e){if(!quiet)toast(e.message);return}if(location.pathname!=='/flow')return;
 document.querySelectorAll('#fperiod span').forEach(s=>s.classList.toggle('cur',s.dataset.p===flowPeriod));
 renderTiles();renderGraph();renderFlags();renderSeries();renderMatrix();loadEntries()}
function chainState(c){const v=c.last_verify,h=c.head;if(!v)return`<span class="fstate">鎖: まだ確かめていない · ${h.rows} 行</span>`;if(v.ok)return`<span class="fstate ok" title="最後に確かめた ${esc(fmtDt(v.checked_at))}">✔ 鎖は切れていない · ${v.rows} 行 · ${esc(fmtDt(v.checked_at))}</span>`;return`<span class="fstate bad">✖ 鎖がここで切れた: ${esc(v.broken_at)} 行目 · ${esc(fmtDt(v.checked_at))}</span>`}
function renderTiles(){const d=flowData,t=d.totals;$('#frec').innerHTML=(d.recording?'':'<span class="fstate warn">⏸ 記録は止めてある</span>')+(d.truncated?' <span class="fstate warn" title="30 日の行が一度に読む上限を超えた。古い分が入っていない">⚠ 行が多すぎて全部は数えていない（数字は少なめ）</span>':'');
 $('#fchain').innerHTML=chainState(d.chain)+(d.chain.alarms?` <span class="fstate bad">台帳の異変 ${d.chain.alarms}</span>`:'')+(d.chain.write_errors?` <span class="fstate bad">書けなかった行 ${d.chain.write_errors}</span>`:'');
 const tile=(k,v,s)=>`<div class="ftile"><div class="k">${k}</div><div class="v">${v}</div><div class="s">${s||'&nbsp;'}</div></div>`;
 $('#ftiles').innerHTML=tile('呼び出し',fmtN(t.calls),`ミッション ${fmtN(t.runs)} 件`)+tile('行き（依頼）',fmtB(t.req_bytes),`モデル入力 ${fmtN(t.req_tokens)} トークン`)+tile('帰り（結果）',fmtB(t.res_bytes),`出力 ${fmtN(t.res_tokens)} トークン`)+tile('費用',t.cost_usd?'$'+t.cost_usd.toFixed(2):'–','分かる分だけ')+tile('失敗・断った',fmtN(t.failed+t.refused),`失敗 ${t.failed} · 断った ${t.refused} · 中止 ${t.cancelled}`)+tile('印の付いた物',fmtN(t.flagged),t.unknown_caller?`呼んだ側が不明 ${t.unknown_caller} 件`:(t.backfilled?`後から作った行 ${t.backfilled}`:''))}
function renderGraph(){const d=flowData,el=$('#fgraph');if(!d.edges.length){el.innerHTML='<div class="empty">この期間の流れはまだありません</div>';return}
 const W=Math.max(300,el.clientWidth),narrow=W<620,pad=narrow?104:190,cut=narrow?13:24;
 const dsts=new Set(d.edges.map(e=>e.dst).concat(d.relays.map(r=>r.dst)).concat(d.relays.map(r=>r.src)));
 const left=d.nodes.filter(n=>!dsts.has(n.id)),right=d.nodes.filter(n=>dsts.has(n.id)).sort((a,b)=>(b.id==='hub')-(a.id==='hub'));
 const H=Math.max(left.length,right.length,2)*40+24,xL=pad,xR=W-pad,pos={};
 const place=(arr,x)=>arr.forEach((n,i)=>{pos[n.id]={x,y:12+(i+.5)*(H-24)/arr.length,n}});place(left,xL);place(right,xR);
 const maxE=Math.max(...d.edges.map(e=>e.req_bytes+e.res_bytes),1),maxN=Math.max(...d.nodes.map(n=>n.out_bytes+n.in_bytes),1);
 const short=s=>s.length>cut?s.slice(0,cut-1)+'…':s;
 let out=`<svg viewBox="0 0 ${W} ${H}" height="${H}" role="img" aria-label="誰から誰へどれだけ流れたかの図">`;
 d.relays.forEach(r=>{const a=pos[r.src],b=pos[r.dst];if(!a||!b||a===b)return;const bx=xR-40-Math.min(70,Math.abs(a.y-b.y)*.35);out+=`<path class="relay" d="M${a.x},${a.y} C${bx},${a.y} ${bx},${b.y} ${b.x},${b.y}"><title>${esc(r.src)} の答えが ${esc(r.dst)} へ（レシピの中継 ${r.calls} 回）</title></path>`});
 d.edges.forEach((e,i)=>{const a=pos[e.src],b=pos[e.dst];if(!a||!b)return;const w=1.5+12*Math.sqrt((e.req_bytes+e.res_bytes)/maxE);const col=nodeColor(a.n);let p;
  if(a.x===b.x){const bx=a.x-60-Math.min(90,Math.abs(a.y-b.y)*.4);p=a===b?`M${a.x},${a.y-5} C${a.x-46},${a.y-30} ${a.x-46},${a.y+30} ${a.x},${a.y+5}`:`M${a.x},${a.y} C${bx},${a.y} ${bx},${b.y} ${b.x},${b.y}`}
  else{const mx=(a.x+b.x)/2;p=`M${a.x},${a.y} C${mx},${a.y} ${mx},${b.y} ${b.x},${b.y}`}
  out+=`<g class="e" data-i="${i}"><path class="ed" d="${p}" stroke="${col}" stroke-width="${w.toFixed(1)}" stroke-linecap="round"/><path class="hit" d="${p}" stroke-width="${Math.max(16,w+6).toFixed(0)}"/></g>`});
 Object.values(pos).forEach(p=>{const n=p.n,r=5+8*Math.sqrt((n.out_bytes+n.in_bytes)/maxN),isL=p.x===xL;const kind=n.kind==='agent'?(KIND[kindOf(n.id)]||[kindOf(n.id)])[0]:(FSRC[n.kind]||FSRC.unknown)[0];
  out+=`<circle cx="${p.x}" cy="${p.y}" r="${r.toFixed(1)}" fill="${nodeColor(n)}" stroke="var(--card)" stroke-width="2"><title>${esc(n.id)}</title></circle><text class="nm" x="${isL?p.x-r-8:p.x+r+8}" y="${p.y-1}" text-anchor="${isL?'end':'start'}">${esc(short(n.id))}</text><text x="${isL?p.x-r-8:p.x+r+8}" y="${p.y+13}" text-anchor="${isL?'end':'start'}">${esc(narrow?short(kind):kind)}${n.host&&!narrow?' · '+esc(short(n.host)):''}</text>`});
 el.innerHTML=out+'</svg>';
 el.querySelectorAll('g.e').forEach(g=>{const e=d.edges[+g.dataset.i];g.onmousemove=ev=>tipShow(ev,`<b>${esc(e.src)}</b> → <b>${esc(e.dst)}</b><br>呼び出し ${e.calls} 回${e.reads?` · 読み出し ${e.reads} 回`:''}<br>行き ${fmtB(e.req_bytes)} · 帰り ${fmtB(e.res_bytes)}<br>トークン 入力 ${fmtN(e.req_tokens)} · 出力 ${fmtN(e.res_tokens)}${e.failed||e.refused?`<br>失敗 ${e.failed} · 断った ${e.refused}`:''}${e.flagged?`<br>印 ${e.flagged}`:''}`);g.onmouseleave=tipHide;g.onclick=()=>{flowF.src=e.src;flowF.dst=e.dst;flowOffset=0;loadEntries();$('#ffilters').scrollIntoView({behavior:'smooth',block:'start'})}})}
function renderFlags(){const f=flowData.flags;$('#fflags').innerHTML=Object.keys(FFLAG).map(k=>`<div class="fflag" data-f="${k}"><div><b>${f[k]||0}</b> <span class="fchip">${FFLAG[k][0]}</span></div><div class="d">${FFLAG[k][1]}</div></div>`).join('');
 $('#fflags').onclick=e=>{if(e.target.closest('.fflag')){flowF.flagged=true;flowOffset=0;loadEntries();$('#ffilters').scrollIntoView({behavior:'smooth',block:'start'})}}}
function renderSeries(){const d=flowData,el=$('#fseries');document.querySelectorAll('#fsermode span').forEach(s=>s.classList.toggle('cur',s.dataset.m===flowSeries));
 const g=d.series[flowSeries],keys=g.keys,nb=d.series.start.length;if(!keys.length){el.innerHTML='<div class="empty">この期間の量はまだありません</div>';$('#fleg').innerHTML='';return}
 const W=Math.max(300,el.clientWidth),H=230,pl=58,pr=8,pt=10,pb=26,pw=W-pl-pr,ph=H-pt-pb;
 const tot=Array.from({length:nb},(_,i)=>keys.reduce((s,k)=>s+g.data[k].bytes[i],0));const max=Math.max(...tot,1);
 const name=k=>FSER[k]&&(flowSeries==='by_kind'||k==='(other)'||k==='hub')?FSER[k]:k;const colr=k=>`var(--s${slotOf(k,keys)})`;
 let out=`<svg viewBox="0 0 ${W} ${H}" height="${H}" role="img" aria-label="時間ごとのデータ量">`;
 for(let i=0;i<=4;i++){const y=pt+ph-ph*i/4;out+=`<line x1="${pl}" x2="${W-pr}" y1="${y}" y2="${y}" stroke="var(--line)" stroke-width="1"/><text x="${pl-8}" y="${y+4}" text-anchor="end">${fmtB(max*i/4)}</text>`}
 const bw=pw/nb,gap=Math.min(4,bw*.25);const lab=t=>{const dt=new Date(t);return d.series.bucket_sec>=86400?`${p2(dt.getMonth()+1)}-${p2(dt.getDate())}`:d.series.bucket_sec>=21600?`${p2(dt.getMonth()+1)}-${p2(dt.getDate())} ${p2(dt.getHours())}時`:`${p2(dt.getHours())}:${p2(dt.getMinutes())}`};
 for(let i=0;i<nb;i++){let y=pt+ph;const x=pl+i*bw+gap/2;keys.forEach(k=>{const v=g.data[k].bytes[i];if(!v)return;const h=Math.max(1,ph*v/max);y-=h;out+=`<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${Math.max(1,bw-gap).toFixed(1)}" height="${Math.max(1,h-(h>3?2:0)).toFixed(1)}" rx="2" fill="${colr(k)}"/>`});
  out+=`<rect class="col" data-i="${i}" x="${(pl+i*bw).toFixed(1)}" y="${pt}" width="${bw.toFixed(1)}" height="${ph}" fill="transparent"/>`;
  if(i%Math.ceil(nb/(W<620?4:8))===0)out+=`<text x="${(x+(bw-gap)/2).toFixed(1)}" y="${H-8}" text-anchor="middle">${lab(d.series.start[i])}</text>`}
 el.innerHTML=out+'</svg>';
 el.querySelectorAll('rect.col').forEach(r=>{const i=+r.dataset.i;r.onmousemove=ev=>tipShow(ev,`<b>${esc(lab(d.series.start[i]))} から</b> · 計 ${fmtB(tot[i])}<br>`+keys.filter(k=>g.data[k].bytes[i]||g.data[k].calls[i]).map(k=>`<span class="sw" style="background:${colr(k)}"></span>${esc(name(k))}: ${fmtB(g.data[k].bytes[i])}${g.data[k].calls[i]?` · ${g.data[k].calls[i]} 回`:''}`).join('<br>'));r.onmouseleave=tipHide});
 $('#fleg').innerHTML=keys.map(k=>`<span><span class="sw" style="background:${colr(k)}"></span>${esc(name(k))} <span class="mono">${fmtB(g.data[k].bytes.reduce((a,b)=>a+b,0))}</span></span>`).join('')}
function renderMatrix(){const d=flowData;if(!d.edges.length){$('#fmatrix').innerHTML='<div class="empty">まだありません</div>';return}
 $('#fmatrix').innerHTML=`<table class="ftable"><thead><tr><th>呼んだ側</th><th>受けた側</th><th class="n">件数</th><th class="n">行き</th><th class="n">帰り</th><th class="n">入力トークン</th><th class="n">出力トークン</th><th class="n">費用</th><th class="n">失敗</th><th class="n">断った</th><th class="n">印</th></tr></thead><tbody>${d.edges.map((e,i)=>`<tr class="clk" data-i="${i}"><td>${esc(e.src)} <span class="tiny">${esc((FSRC[e.src_kind]||['?'])[0])}</span></td><td>${esc(e.dst)}</td><td class="n">${e.calls}${e.reads?` <span class="tiny">+読 ${fmtN(e.reads)}</span>`:''}</td><td class="n">${fmtB(e.req_bytes)}</td><td class="n">${fmtB(e.res_bytes)}</td><td class="n">${fmtN(e.req_tokens)}</td><td class="n">${fmtN(e.res_tokens)}</td><td class="n">${e.cost_usd?'$'+e.cost_usd.toFixed(3):'–'}</td><td class="n">${e.failed||'–'}</td><td class="n">${e.refused||'–'}</td><td class="n">${e.flagged||'–'}</td></tr>`).join('')}</tbody></table>`;
 $('#fmatrix').querySelectorAll('tr.clk').forEach(tr=>tr.onclick=()=>{const e=d.edges[+tr.dataset.i];flowF.src=e.src;flowF.dst=e.dst;flowOffset=0;loadEntries();$('#ffilters').scrollIntoView({behavior:'smooth',block:'start'})})}
async function loadEntries(){const q=new URLSearchParams({period:flowPeriod,limit:50,offset:flowOffset});for(const k of['src','dst','kind'])if(flowF[k])q.set(k,flowF[k]);if(flowF.failed)q.set('failed','1');if(flowF.flagged)q.set('flagged','1');
 let j;try{j=await api('/api/audit/entries?'+q)}catch(e){toast(e.message);return}if(location.pathname!=='/flow')return;
 const opt=(arr,cur,all,lab)=>`<option value="">${all}</option>`+arr.map(v=>`<option value="${esc(v)}" ${v===cur?'selected':''}>${esc(lab?lab(v):v)}</option>`).join('');
 $('#ffilters').innerHTML=`<select data-k="src" title="誰から">${opt(j.srcs,flowF.src,'誰から: 全部')}</select><select data-k="dst" title="誰へ">${opt(j.dsts,flowF.dst,'誰へ: 全部')}</select><select data-k="kind" title="種類">${opt(j.kinds,flowF.kind,'種類: 全部',v=>FKIND[v]||v)}</select><label><input type="checkbox" data-k="failed" ${flowF.failed?'checked':''}>失敗・断っただけ</label><label><input type="checkbox" data-k="flagged" ${flowF.flagged?'checked':''}>印の付いた物だけ</label>`;
 $('#ffilters').querySelectorAll('[data-k]').forEach(c=>c.onchange=()=>{flowF[c.dataset.k]=c.type==='checkbox'?c.checked:c.value;flowOffset=0;loadEntries()});
 $('#fcount').textContent=`${j.total} 件中 ${j.total?j.offset+1:0}–${Math.min(j.total,j.offset+j.entries.length)}`;$('#fprev').disabled=!j.offset;$('#fnext').disabled=j.offset+j.entries.length>=j.total;
 if(!j.entries.length){$('#fentries').innerHTML='<div class="empty">当てはまる行はありません</div>';return}
 const runLink=r=>r.run_id&&/^run_[0-9a-f]+$/.test(r.run_id)?`<a href="/runs/${r.run_id}" data-run="${r.run_id}">開く</a>`:'';
 const oc=o=>`<span class="pill ${o==='ok'?'done':(o==='failed'||o==='refused'||o==='alarm')?'failed':o==='cancelled'?'cancelled':''}">${esc(FOUT[o]||o)}</span>`;
 $('#fentries').innerHTML=`<table class="ftable"><thead><tr><th>時刻</th><th>種類</th><th>誰から → 誰へ</th><th class="n">行き</th><th class="n">帰り</th><th class="n">トークン</th><th class="n">時間</th><th>結果</th><th>印</th><th></th></tr></thead><tbody>${j.entries.map(r=>{const det={...r.detail};const extra=[r.recipe&&('レシピ '+r.recipe),r.step&&('段 '+r.step),r.via&&('道 '+r.via),r.cred&&('鍵 '+r.cred),r.remote&&('相手 '+r.remote),r.dst_host&&('マシン '+r.dst_host)].filter(Boolean).join(' · ');
  return`<tr><td class="mono" style="white-space:nowrap">${esc(fmtDt(r.ts))}<div class="tiny">${esc(fmtTs(r.ts))}</div></td><td>${esc(FKIND[r.kind]||r.kind)}${det.tool?`<div class="tiny mono">${esc(det.tool)}</div>`:''}</td><td>${esc(r.src)}${r.src_kind==='unknown'?' <span class="fchip un">不明</span>':''} → ${esc(r.dst)}<details><summary>くわしく</summary><div class="fdet">${esc(extra)}\n${esc(r.id)}${r.hash?' · 行のハッシュ '+esc(r.hash.slice(0,16))+'…':''}${r.req_sha256?'\n行きの SHA-256 '+esc(r.req_sha256):''}${r.res_sha256?'\n帰りの SHA-256 '+esc(r.res_sha256):''}\n${esc(JSON.stringify(det))}</div></details></td><td class="n">${r.req_bytes!=null?fmtB(r.req_bytes):''}</td><td class="n">${r.res_bytes!=null?fmtB(r.res_bytes):''}</td><td class="n">${r.req_tokens!=null||r.res_tokens!=null?fmtN(r.req_tokens)+' / '+fmtN(r.res_tokens):''}</td><td class="n">${fmtMs(r.duration_ms)}</td><td>${oc(r.outcome)}</td><td>${r.flags.map(f=>`<span class="fchip" title="${esc((FFLAG[f]||[f,''])[1])}">${esc((FFLAG[f]||[f])[0])}</span>`).join('')}${r.origin==='backfill'?'<span class="fchip bf" title="今の DB から後で作り直した行（鎖の外）">後から作った</span>':''}</td><td>${runLink(r)}</td></tr>`}).join('')}</tbody></table>`;
 $('#fentries').querySelectorAll('a[data-run]').forEach(a=>a.onclick=ev=>{ev.preventDefault();go('/runs/'+a.dataset.run)})}
/* ---- settings ---- */
const FSET=[['flag_chain_depth','連鎖の深さ','エージェントの呼び出しがこの段数以上つながったら印（2 = 呼んだ先がまた呼んだ）'],['flag_burst_count','連打の件数','同じ相手へ、下の秒数の間にこの件数以上で印'],['flag_burst_window_sec','連打を数える間（秒）',''],['flag_size_factor','大きさの倍率','その相手のいつもの大きさ（中央値）の何倍から印'],['flag_size_min_bytes','倍率で見る下限（バイト）','これより小さい物は倍率では印を付けない'],['flag_size_abs_bytes','無条件に印を付ける大きさ（バイト）',''],['flag_night_start','夜の始まり（時）','ハブのマシンの時計で'],['flag_night_end','夜の終わり（時）','この時刻の手前まで'],['retention_days','残す期間（日）','0 = 消さない。消す時は 30 日以上。消した事も台帳に残る'],['verify_interval_min','鎖を確かめる間隔（分）',''],['read_summary_min','読み出しをまとめる間隔（分）','GET は 1 件ずつでなく、客ごとにこの間隔で 1 行']];
let setData=null;
async function showSettings(){$('#crumb').innerHTML='/ 設定';let j;try{j=await api('/api/audit/settings')}catch(e){$('#app').innerHTML=`<div class="card"><div class="empty">${esc(e.message)}</div></div>`;return}setData=j;const s=j.settings,p=j.permissions;
 const yn=v=>v==null?'<span class="tiny">不明</span>':v===true?'あり':v===false?'なし':esc(v);
 $('#app').innerHTML=`<div class="card"><h2>記録と見張りの設定</h2><div class="sub">変えられるのは記録と印だけ。人の UI からだけ変えられ、変えた事は台帳に残る。エージェントの許可・鍵・sandbox はここからは変えられない</div>
  <div class="fset"><label class="fswitch"><input type="checkbox" id="set-recording" ${s.recording?'checked':''}><span><span class="k">流れを記録する</span><div class="d">止めても、設定の変更・鍵違い・断った呼び出しは残る</div></span></label>
  ${FSET.map(f=>`<label><div class="k">${f[1]}</div><div class="d">${f[2]||'&nbsp;'} <span class="mono">既定 ${esc(j.defaults[f[0]])}</span></div><input type="number" id="set-${f[0]}" value="${esc(s[f[0]])}"></label>`).join('')}</div>
  <div style="margin-top:16px;display:flex;gap:12px;align-items:center;flex-wrap:wrap">${j.admin_required?'<input type="password" id="set-admin" placeholder="管理の鍵（HUB_ADMIN_TOKEN）" autocomplete="off" style="max-width:300px">':''}<button id="set-save">保存</button><span class="tiny">${j.admin_required?'保存には管理の鍵が要る':'管理の鍵（HUB_ADMIN_TOKEN）が未設定: 書き込みの鍵を持つ者は誰でもこの設定を変えられる'}</span></div></div>
 <div class="card"><h2>台帳の鎖</h2><div class="sub">1 行ごとに前の行のハッシュを入れてある。書き換え・抜け・並べ替えがあると、ここで分かる</div><div id="set-chain"></div><div style="margin-top:12px"><button class="ghost" id="set-verify">今すぐ確かめる</button></div></div>
 <div class="card"><h2>誰が何をできるか <span class="tiny">見るだけ</span></h2><div class="sub">${p.open?'<b style="color:var(--bad)">鍵なし（HUB_TOKEN 未設定）: 誰でも全部できる</b> · ':''}ハブには「どのエージェントが誰を呼べるか」の個別の表は無い: 書き込みの鍵を持つ者は、どのエージェントにも仕事を送れる。下の表の「報告なし」= ランナーの設定に書いていない（アダプタの既定）か、まだ報告しない古いランナー</div>
  <div class="fscroll"><table class="ftable"><thead><tr><th>鍵</th><th>設定</th><th>届く範囲</th><th>誰が持つか</th></tr></thead><tbody>${p.keys.map(k=>`<tr><td class="mono">${esc(k.name)}</td><td>${k.set?'<span class="pill done">あり</span>':'<span class="pill">なし</span>'}</td><td>${esc(k.reach)}</td><td>${esc(k.shared_by)}</td></tr>`).join('')}</tbody></table></div>
  <div class="fscroll" style="margin-top:14px"><table class="ftable"><thead><tr><th>エージェント</th><th>種類</th><th>マシン</th><th>sandbox</th><th>sandbox を外す</th><th>許可の出し方</th><th>送ってよい remote（allow_remotes）</th></tr></thead><tbody>${p.agents.map(a=>`<tr><td>${esc(a.name)} ${a.online?'':'<span class="tiny">オフライン</span>'}</td><td>${esc(a.kind)}</td><td>${esc(a.host)}</td><td>${a.sandbox?esc(a.sandbox):'<span class="tiny">報告なし</span>'}</td><td>${a.bypass_sandbox?'<b style="color:var(--warn)">外している</b>':'–'}</td><td>${a.permission_mode?esc(a.permission_mode):'<span class="tiny">報告なし</span>'}</td><td class="mono">${a.allow_remotes.length?a.allow_remotes.map(esc).join('<br>'):'–'}</td></tr>`).join('')||'<tr><td colspan="7"><span class="tiny">エージェントがまだいません</span></td></tr>'}</tbody></table></div></div>`;
 const chain=async(post)=>{const v=post?await api('/api/audit/verify',{}):await api('/api/audit/verify');const r=v.verify;$('#set-chain').innerHTML=chainState({last_verify:r,head:v.head})+(r?`<div class="fdet">行の数 ${esc(r.rows)} · 先頭 ${esc(r.first_seq)} 〜 末尾 ${esc(r.last_seq)} · 末尾のハッシュ ${esc(String(r.head_hash).slice(0,24))}… · ${esc(r.ms)} ms${r.ok?'':'\n理由: '+esc(r.reason)}${r.anchor_seq!=null?'\n'+esc(r.anchor_seq)+' 行目までは残す期間を過ぎて整理済み':''}</div>`:'')};
 chain(false).catch(()=>{});$('#set-verify').onclick=()=>chain(true).then(()=>toast('確かめました')).catch(e=>toast(e.message));
 $('#set-save').onclick=async()=>{const ch={};const rec=$('#set-recording').checked;if(rec!==s.recording)ch.recording=rec;for(const f of FSET){const v=parseInt($('#set-'+f[0]).value,10);if(isNaN(v))return toast(f[1]+' は数字で');if(v!==s[f[0]])ch[f[0]]=v}if(!Object.keys(ch).length)return toast('変わった所はありません');
  const h={'Content-Type':'application/json','X-Hub-Client':'web-ui'};if(TOKEN)h['Authorization']='Bearer '+TOKEN;const ad=$('#set-admin');if(ad&&ad.value)h['X-Hub-Admin']=ad.value;
  try{const r=await fetch('/api/audit/settings',{method:'POST',headers:h,body:JSON.stringify({changes:ch})});const jj=await r.json();if(!r.ok)throw new Error(jj.error||r.status);toast('保存しました（台帳に残しました）');showSettings()}catch(e){toast(e.message)}}}
"""

_PAGE = None


def page() -> str:
    """ui.INDEX_HTML with the flow pages' CSS and JS added (built once)."""
    global _PAGE
    if _PAGE is None:
        html = ui.INDEX_HTML.replace("</style></head>", FLOW_CSS + "</style></head>", 1)
        # the flow script must be defined before the page's own script calls route() at its end
        _PAGE = html.replace("window.onpopstate=route;route();", FLOW_JS + "\nwindow.onpopstate=route;route();", 1)
    return _PAGE
