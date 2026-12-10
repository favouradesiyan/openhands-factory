'use strict';
const view = document.querySelector('#view');
const el = (tag, text, parent) => {const n=document.createElement(tag); if(text!==undefined)n.textContent=text??'—'; if(parent)parent.append(n); return n;};
const time = value => value ? new Date(value*1000).toLocaleString() : '—';
const seconds = value => value == null ? '—' : `${Math.floor(value)}s`;
function link(parent, text, url) {if(!url)return;try{const u=new URL(url,location.origin);if(!['http:','https:'].includes(u.protocol))return;const a=el('a',text,parent);a.href=u.href;}catch{}}
function table(parent, columns, rows) {const box=el('div',undefined,parent);box.className='scroll';const t=el('table',undefined,box);const h=el('tr',undefined,el('thead',undefined,t));columns.forEach(c=>el('th',c,h));const b=el('tbody',undefined,t);rows.forEach(row=>{const tr=el('tr',undefined,b);row.forEach(v=>{const td=el('td',undefined,tr);if(typeof v==='function')v(td);else td.textContent=v??'—';});});}
const json = async path => {const r=await fetch(path,{cache:'no-store'});if(!r.ok)throw Error(`Dashboard request failed (${r.status})`);return r.json();};
function disclosure(parent, title, content) {const d=el('details',undefined,parent);el('summary',title,d);el('pre',typeof content==='string'?content:JSON.stringify(content,null,2),d);}
async function refresh(){
 const route=location.hash.slice(1);const root=el('section');
 try{
 if(route==='agents'){
  const data=await json('/api/agents');el('h2','Agents and models',root);
  table(root,['Profile','Kind','Provider','Configured model','Readiness'],data.profiles.map(p=>[p.name,p.kind,p.provider,p.model,p.ready?'ready':`${p.error_code}: ${p.error}`]));
  Object.entries(data.projects).forEach(([name,roles])=>{el('h3',name,root);table(root,['Role','Profile','Configured model'],Object.entries(roles).map(([r,a])=>[r,a.profile,a.model]));});
 }else if(route.startsWith('run=')){
  const id=decodeURIComponent(route.slice(4)),query=`id=${encodeURIComponent(id)}`;const r=await json(`/api/run?${query}`);
  el('h2',`${r.project} / ${r.job_id}`,root);el('p',`${r.status} · ${r.current_stage??'—'} · elapsed ${seconds(r.elapsed_seconds)} · last activity ${time(r.last_activity)}`,root);
  link(root,'Source',r.source.ref);el('p',r.error?`${r.error_code}: ${r.error}`:'',root);link(root,'Draft PR / MR',r.draft_url);link(root,` Branch: ${r.branch??'—'}`,r.branch_url);
  if(r.checks)disclosure(root,'Checks',r.checks);
  for(const s of r.stages){
   const a=el('article',undefined,root);el('h3',`${s.stage} · ${s.status}`,a).className=s.status;
   const dl=el('dl',undefined,a);Object.entries({'Role':s.role,'Profile':s.profile,'Effective model':s.model,'Attempts':s.attempts,'Conversation':s.conversation_id,'Evidence':s.evidence_id,'Duration':seconds(s.duration_seconds),'Tokens':JSON.stringify(s.tokens),'Cost (USD)':s.cost,'Error':s.error?`${s.error_code}: ${s.error}`:null}).forEach(([k,v])=>{el('dt',k,dl);el('dd',v,dl);});
   disclosure(a,'Stage output',s.output);disclosure(a,'Attempt history and evidence',s.attempt_history);disclosure(a,'Stage events',s.events);
   const d=el('details',undefined,a);el('summary','Log tail (last 200 SDK events)',d);d.open=s.status==='running';
   // Fetch tails only when needed; open disclosures are restored across refreshes below.
   const key=`log-${s.stage_key}`;d.dataset.key=key;
   async function tail(){try{const log=await json(`/api/log?${query}&stage=${encodeURIComponent(s.stage_key)}`);d.querySelector('pre')?.remove();el('pre',log.available?log.events.map(e=>e.text).join('\n'):'No captured events available.',d);}catch(e){el('pre',e.message,d);}}
   d.addEventListener('toggle',()=>{if(d.open)tail();});if(d.open)await tail();
  }
 }else{
  const runs=await json('/api/runs');el('h2',`${runs.length} runs`,root);
  table(root,['Run / Project','Source / Parent','Status / Stage','Started','Last activity','Elapsed','Branch / Draft','Blocked reason'],runs.map(r=>[
   td=>{const a=el('a',`${r.job_id} / ${r.project}`,td);a.href=`#run=${encodeURIComponent(r.run_key)}`;},
   td=>{el('span',r.source.kind,td);link(td,' source',r.source.ref);if(r.source.parent)el('p',r.source.parent,td);},
   td=>el('span',`${r.status} / ${r.current_stage??'—'}`,td).className=r.status,time(r.started_at),time(r.last_activity),seconds(r.elapsed_seconds),
   td=>{link(td,r.branch,r.branch_url);link(td,' Draft',r.draft_url);},r.error?`${r.error_code}: ${r.error}`:null]));
 }
 const open=[...view.querySelectorAll('details')].map((d,i)=>d.open?i:-1);
 view.replaceChildren(root);[...view.querySelectorAll('details')].forEach((d,i)=>{if(open.includes(i))d.open=true;});
 document.querySelector('#error').textContent='';
 }catch(e){document.querySelector('#error').textContent=e.message;}
}
let busy=false;async function update(){if(busy)return;busy=true;try{await refresh();}finally{busy=false;}}
window.addEventListener('hashchange',update);update();setInterval(update,3000);
