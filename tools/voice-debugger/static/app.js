const $ = selector => document.querySelector(selector);
const webuiPath = document.body.dataset.webuiPath;
let recordings = [], current = null, generation = 0;
const date = ms => new Date(ms).toLocaleString(undefined, {month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit'});
let resizeObservers=[];
const seconds = n => `${Math.max(0,n).toFixed(1)}s`;
function node(tag, cls, text) { const el=document.createElement(tag);if(cls)el.className=cls;if(text!==undefined)el.textContent=text;return el; }
async function api(url, options) {
 const res=await fetch(url, options); if(res.status===401){$('#login').hidden=false;$('#workspace').hidden=true;$('#empty').hidden=true;throw Error('Sign in to view recordings.');}
 if(!res.ok)throw Error(await res.text());return res.json();
}
function notice(text){$('#notice').textContent=text;}
let refreshing=false,groupDeleting=false;
function recordingURL(id, replace=false){
 const url=new URL(location.href);
 url.pathname=new URL(id?`recordings/${id}`:'./',document.baseURI).pathname;
 url.searchParams.delete('recording');
 if(url.href!==location.href)history[replace?'replaceState':'pushState'](null,'',url);
}
async function openRecordingURL(){
 const path=location.pathname.slice(new URL(document.baseURI).pathname.length);
 const id=path.startsWith('recordings/')?path.slice('recordings/'.length):new URL(location.href).searchParams.get('recording');
 if(!id){clearSelection(false);renderList();return;}
 await select(id,false);
 if(current?.id===id)recordingURL(id,true);
}
function clearSelection(updateURL=true){
 if(updateURL)recordingURL(null,true);
 ++generation;current=null;resizeObservers.forEach(o=>o.disconnect());resizeObservers=[];observer.disconnect();
 document.querySelectorAll('audio').forEach(a=>{a.pause();a.removeAttribute('src');a.load();});
 $('#conversation').replaceChildren();$('#window-audio').replaceChildren();$('#events').textContent='';
 $('#workspace').hidden=true;$('#empty').hidden=false;$('#title').textContent='Listen closer.';
 $('#subtitle').textContent='Conversation, microphone signal, and reply audio in one place.';
}
async function refresh(quiet=false){
 if(refreshing||groupDeleting)return;refreshing=true;
 try{
  const next=await api('api/recordings');$('#login').hidden=true;
  if(groupDeleting)return;
  if(JSON.stringify(next)!==JSON.stringify(recordings)){recordings=next;renderList();}
  if(current&&!recordings.some(r=>r.id===current.id)){clearSelection();renderList();}
  if(!quiet)notice(recordings.length?'':'No recordings yet. Enable server recording and connect a microphone.');
 }
 catch(e){if(!quiet)notice(e.message);}
 finally{refreshing=false;}
}
function recordingGroups(items){
 const days=new Map();
 const ordered=[...items].sort((a,b)=>(b.end||b.start)-(a.end||a.start)||b.start-a.start||a.id.localeCompare(b.id));
 for(const r of ordered){
  const d=new Date(r.end||r.start);
  const day=`${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;
  if(!days.has(day))days.set(day,{key:day,time:d.getTime(),devices:new Map()});
  const devices=days.get(day).devices;
  if(!devices.has(r.device))devices.set(r.device,[]);
  devices.get(r.device).push(r);
 }
 return [...days.values()].map(day=>({...day,devices:[...day.devices].sort(([a],[b])=>a.localeCompare(b))}));
}
async function deleteGroup(items){
 if(groupDeleting)return;
 groupDeleting=true;renderList();
 try{
  const result=await api('api/recordings/delete',{method:'POST',headers:{'Content-Type':'application/json','X-Requested-With':'XMLHttpRequest'},body:JSON.stringify({ids:items.map(r=>r.id)})});
  const deleted=new Set(result.deleted);
  if(current&&deleted.has(current.id))clearSelection();
  recordings=recordings.filter(r=>!deleted.has(r.id));
  notice(result.failed.length?`${deleted.size} recordings moved to deleted; ${result.failed.length} could not be moved. Try again.`:`${deleted.size} recordings moved to deleted.`);
 }catch(e){notice(e.message);}
 finally{groupDeleting=false;renderList();await refresh(true);}
}
function renderList(){
 const list=$('#sessions'),filter=$('#filter').value.toLowerCase();
 const existing=new Map([...list.querySelectorAll('.session')].map(b=>[b.dataset.id,b]));
 const visible=recordings.filter(r=>`${r.device} ${r.session_id} ${r.id}`.toLowerCase().includes(filter));
 const allDays=new Map(recordingGroups(recordings).map(day=>[day.key,day]));
 const retained=new Set();
 const positions=new Map();
 function place(parent,el){
  const i=positions.get(parent)??(parent===list?0:1);
  if(parent.children[i]!==el)parent.insertBefore(el,parent.children[i]||null);
  positions.set(parent,i+1);
 }
 function group(parent,key,label,cls,items){
  let el=[...parent.children].find(e=>e.dataset.group===key);
  if(!el){
   el=node('details',cls);el.dataset.group=key;el.open=true;
   const summary=node('summary'),text=node('span'),trash=node('button','group-trash','🗑');
   trash.type='button';summary.append(text,trash);el.append(summary);
  }
  const summary=el.firstElementChild,text=summary.firstElementChild,trash=summary.lastElementChild;
  if(text.textContent!==label)text.textContent=label;
  trash.title=`Move all ${items.length} recordings in ${label} to deleted`;
  trash.setAttribute('aria-label',trash.title);trash.disabled=groupDeleting;
  trash.onclick=e=>{e.preventDefault();e.stopPropagation();deleteGroup(items);};
  place(parent,el);retained.add(el);return el;
 }
 for(const day of recordingGroups(visible)){
  const label=new Date(day.time).toLocaleDateString(undefined,{weekday:'short',year:'numeric',month:'short',day:'numeric'});
  const allDay=allDays.get(day.key);
  const dayEl=group(list,day.key,label,'session-day',allDay.devices.flatMap(([,items])=>items));
  for(const [device,items] of day.devices){
   const allItems=allDay.devices.find(([name])=>name===device)[1];
   const deviceEl=group(dayEl,device,`${device} · ${items.length}`,'session-device',allItems);
   for(const r of items){
  let b=existing.get(r.id);
  if(!b){b=node('button','session');b.dataset.id=r.id;b.append(node('strong'),node('small'),node('small'));b.onclick=()=>select(r.id);}
  b.classList.toggle('active',current?.id===r.id);
  const texts=[`Last activity ${date(r.end||r.start)}`,`Started ${date(r.start)}`,`${r.turn_count} exchanges · ${seconds((r.end-r.start)/1000)} · ${r.completion_reason||'Active'}`];
  texts.forEach((text,j)=>{if(b.children[j].textContent!==text)b.children[j].textContent=text;});
   place(deviceEl,b);retained.add(b);
   }
  }
 }
 for(const el of list.querySelectorAll('details,.session'))if(!retained.has(el))el.remove();
 if(!visible.length)list.replaceChildren(node('p','helper',recordings.length?'No matching recordings.':'No recordings yet.'));
 else for(const el of list.querySelectorAll(':scope > .helper'))el.remove();
}
async function select(id, updateURL=true){
 if(!/^input-[a-f0-9]{32}$/.test(id)){clearSelection(false);notice('Invalid recording link.');return;}
 const gen=++generation;resizeObservers.forEach(o=>o.disconnect());resizeObservers=[];observer.disconnect();document.querySelectorAll('audio').forEach(a=>a.pause());notice('Loading interaction…');
 try{
  const r=await api(`api/recordings/${id}`);if(gen!==generation)return;current=r;if(updateURL)recordingURL(id);renderList();$('#workspace').hidden=false;$('#empty').hidden=true;$('#events').textContent='';$('#window-audio').replaceChildren();
  $('#title').textContent=r.device;$('#subtitle').textContent=`${date(r.start)} · ${r.session_id || r.id}`;
  const info=$('#summary');info.replaceChildren();
  for(const [label,value] of [['Exchanges',r.turns.length],['Microphone',`${r.rate/1000} kHz`],['Reply',`${r.output_rate/1000} kHz`],['Detector',r.detector||'Unknown'],['Recording',r.completion_reason||'Active'],['Duration',seconds((r.end-r.start)/1000)]]){const d=node('div');d.append(node('small','',label),node('strong','',value));info.append(d);}
  renderDiagnostics(r,gen);
  const conversation=$('#conversation');conversation.replaceChildren();
  for(const t of r.turns){
   const userEnd=t.user_end || t.speaking || t.end;
   const userStart=Math.max(t.start,userEnd-120000);
   if(t.user || userEnd>userStart){
    const b=bubble('user',t.user,userEnd,t.id);
    if(t.outcome)b.append(node('p','helper',`Outcome: ${t.outcome} · next action: ${t.next_action}`));
    if(t.activation) b.append(node('p','helper',`${t.activation.kind==='wake_word'||t.activation.kind==='wake'?'Wake word':'Activation'}: ${t.activation.wake_word || t.activation.kind} · ${t.activation.claim_id || ''}`));b.append(node('p','helper','Microphone context before the reply; may include silence or the preceding reply.'));
    b.append(audioPanel(r,'input',userStart,userEnd,'Microphone',gen));conversation.append(b);
   }
   if(t.speaking!==null || t.assistant){
    const start=t.speaking || t.user_end || t.start;const end=Math.max(start+100,t.end);
    const b=bubble('assistant',t.assistant,start,t.id,t.interrupted);
    b.append(audioPanel(r,'output',start-250,end,'Reply audio',gen,t.id));
    const mic=node('details');mic.append(node('summary','','Microphone during this reply · AEC comparison'));
    mic.addEventListener('toggle',()=>{if(mic.open&&!mic.dataset.loaded){mic.dataset.loaded='1';mic.append(audioPanel(r,'input',start-250,t.playback_end || end,'Microphone during reply',gen));}});
    b.append(mic);conversation.append(b);
   }
  }
  if(!r.turns.length){conversation.append(node('p','helper','No reply turn was created. Inspect the activation and capture diagnostics above, or listen to the captured microphone audio.'));}
  notice('');
 }catch(e){if(gen===generation){clearSelection(false);renderList();notice(e.message);}}
}
function renderDiagnostics(r,gen){
 const section=$('#diagnostics');section.replaceChildren();
 if(r.incomplete)section.append(node('p','capture-warning',r.recording_stopped?`Recording stopped: ${r.recording_stopped}. Later server activity may be missing.`:'Incomplete capture: the server log shows activity after this recording stopped. Missing exchanges here do not mean the server rejected the audio.'));
 if(r.elections?.length){
  section.append(node('h2','','Wake arbitration'));
  for(const election of r.elections){
   const box=node('div','inspector');
   box.append(node('p','helper',`${election.source}${election.policy?` · ${election.policy}`:''}${election.window_ms!=null?` · ${election.window_ms} ms window`:''}${election.decided_by?` · Decided by ${election.decided_by}`:''}`));
   if(election.note)box.append(node('p','helper',election.note));
   const scored=election.confidence_bonus_db!=null;
   if(election.policy==='wake_signal')box.append(node('p','helper',scored?`Score = adjusted microphone dBFS + ${election.confidence_bonus_db} × confidence. Equal scores use detection time, then arrival. Missing volume uses confidence only after measured-volume claims.`:'Ranking: confidence, then volume, then detection time, then arrival order.'));
   const table=node('table','claims');
   const head=node('tr');for(const text of ['Device','Confidence','Volume',...(scored?['Level dBFS','Offset dB','Adjusted dBFS','Confidence dB','Score']:[]),'Heard at','Arrival','Decision'])head.append(node('th','',text));table.append(head);
   for(const c of election.claims||[]){const row=node('tr');for(const text of [c.device_name||c['session.id'],c['wake.confidence']?.toFixed(4)??'—',c['wake.volume']?.toFixed(5)??'—',...(scored?['wake.volume_db','wake.volume_offset_db','wake.calibrated_volume_db','wake.confidence_bonus_db','wake.score'].map(key=>c[key]?.toFixed(2)??'—'):[]),c['wake.heard_at']?new Date(c['wake.heard_at']).toLocaleTimeString(undefined,{hour:'2-digit',minute:'2-digit',second:'2-digit',fractionalSecondDigits:3}):'—',c['claim.arrival']??'—',c['claim.outcome']])row.append(node('td','',text));table.append(row);}
   box.append(table);section.append(box);
  }
 }
 if(r.vad?.blocks){section.append(node('p','helper',`VAD: ${r.vad.blocks} blocks · ${r.vad.accepted} onsets accepted · peak speech probability ${r.vad.max_probability.toFixed(3)} · longest speech run ${r.vad.max_speech_ms} ms`));section.append(node('p','helper',Object.entries(r.vad.reasons).map(([reason,count])=>`${reason}: ${count}`).join(' · ')));}
 if(r.activity?.length){
  section.append(node('h2','','Capture and transcription'));
  const list=node('div','inspector');for(const event of r.activity){const line=node('p','helper');line.append(node('strong','',`${date(event.time)} · ${event.stage} · ${event.source}`),node('br'),node('span','',typeof event.detail==='string'?event.detail:JSON.stringify(event.detail)));list.append(line);}section.append(list);
 }
 if(!r.turns.length&&r.activations?.length){
  section.append(node('h2','','Activations without conversation frames'));
  for(const activation of r.activations){const card=node('article','bubble user');card.append(node('strong','',`${activation.claim.wake_word||'Activation'} · ${activation.decision||'No decision recorded'}`),node('p','helper',date(activation.time)));card.append(audioPanel(r,'input',activation.time-500,Math.max(activation.time+100,activation.end),'Captured microphone',gen));section.append(card);}
 }
}

function bubble(role,text,t,id,interrupted=false){
 const b=node('article',`bubble ${role}`),identity=node('div','identity');identity.append(node('strong','',role==='user'?'Microphone / You':`Assistant${interrupted?' · interrupted':''}`),node('time','',date(t)));b.append(identity);if(text)b.append(node('div','text',text));b.title=`Turn ${id}`;return b;
}
const observer=new IntersectionObserver(entries=>{for(const e of entries)if(e.isIntersecting){observer.unobserve(e.target);e.target.load();}},{rootMargin:'150px'});
function audioPanel(r,direction,start,end,label,gen,turnId=null){
 const panel=node('div','audio-panel');const head=node('div','audio-heading');head.append(node('strong','',label),node('span','',`${seconds((start-r.start)/1000)} – ${seconds((Math.min(end,start+120000)-r.start)/1000)} from start`));panel.append(head);
 const status=node('p','helper','Loading audio analysis…');panel.append(status);
 let loaded=false;
 panel.load=async()=>{
  if(loaded||gen!==generation)return;loaded=true;
  const params=new URLSearchParams({direction,start:String(start),end:String(end)});if(turnId)params.set('turn_id',turnId);const url=`api/recordings/${r.id}/audio?${params}`;
  try{
   const data=await api(`${url}&view=analysis`);if(gen!==generation)return;status.remove();
   if(!data.duration){panel.append(node('p','helper','No audio was captured in this window.'));return;}
   const player=document.createElement('audio');player.controls=true;player.preload='none';player.src=url;player.setAttribute('aria-label',`${label} playback`);panel.append(player);
   const level=plot(panel,'levels','0 dB','−100'),spec=plot(panel,'spectrogram',`${(data.rate/2000).toFixed(0)} kHz`,'0 Hz');
   const labels=node('div','x-labels');labels.append(node('span','','0s'),node('span','',seconds(data.duration)));panel.append(labels);
   const stats=node('div','stats');stats.append(node('span','legend',`RMS ${data.rms_db} dBFS`),node('span','peak',`Peak ${data.peak_db} dBFS`),node('span','',`Clipped ${data.clipped_percent}%`),node('span','',`${seconds(data.duration)} PCM`));panel.append(stats);
   function draw(){
    drawLevels(level,data);drawSpectrogram(spec,data);
    for(const c of [level,spec]){const ctx=c.getContext('2d', {willReadFrequently:true});c.base=ctx.getImageData(0,0,c.width,c.height);}
    cursor();
   }
   function cursor(){for(const c of [level,spec]){if(!c.base)continue;const ctx=c.getContext('2d', {willReadFrequently:true});ctx.putImageData(c.base,0,0);ctx.fillStyle='#fff';ctx.fillRect(player.currentTime/data.duration*c.width,0,2,c.height);}}
   for(const c of [level,spec])c.onclick=e=>{player.currentTime=(e.clientX-c.getBoundingClientRect().left)/c.getBoundingClientRect().width*data.duration;cursor();};
   player.ontimeupdate=cursor;player.onplay=()=>{document.querySelectorAll('audio').forEach(a=>{if(a!==player)a.pause();});};
   requestAnimationFrame(draw);const resize=new ResizeObserver(draw);resize.observe(panel);resizeObservers.push(resize);
  }catch(e){status.textContent=e.message;}
 };
 observer.observe(panel);return panel;
}
function plot(panel,cls,top,bottom){const wrap=node('div',`plot-wrap ${cls}`),canvas=node('canvas');canvas.setAttribute('aria-label',cls==='levels'?'RMS and peak level graph; click to seek':'Spectrogram; click to seek');wrap.append(node('span','y-label',top),node('span','y-label bottom',bottom),canvas);panel.append(wrap);return canvas;}
function size(canvas){const ratio=window.devicePixelRatio||1;canvas.width=Math.max(1,Math.round(canvas.clientWidth*ratio));canvas.height=Math.max(1,Math.round(canvas.clientHeight*ratio));return canvas.getContext('2d', {willReadFrequently:true});}
function drawLevels(canvas,data){const ctx=size(canvas),w=canvas.width,h=canvas.height;ctx.fillStyle='#10151c';ctx.fillRect(0,0,w,h);ctx.strokeStyle='#27313e';ctx.lineWidth=1;for(let d=0;d<=100;d+=20){ctx.beginPath();ctx.moveTo(0,d/100*h);ctx.lineTo(w,d/100*h);ctx.stroke();}for(const [index,color] of [[2,'#bba5ff'],[1,'#77e2c4']]){ctx.beginPath();ctx.strokeStyle=color;ctx.lineWidth=1.5*(window.devicePixelRatio||1);data.levels.forEach((p,i)=>{const x=p[0]/data.duration*w,y=Math.min(100,-p[index])/100*h;i?ctx.lineTo(x,y):ctx.moveTo(x,y);});ctx.stroke();}}
function drawSpectrogram(canvas,data){const ctx=size(canvas),cols=data.spectrum.length,bins=data.fft_size/2+1;const tmp=document.createElement('canvas');tmp.width=cols;tmp.height=bins;const t=tmp.getContext('2d'),img=t.createImageData(cols,bins);for(let x=0;x<cols;x++)for(let b=0;b<bins;b++){const v=data.spectrum[x][b]/255,i=((bins-1-b)*cols+x)*4;img.data[i]=Math.round(12+Math.max(0,v-.4)*390);img.data[i+1]=Math.round(17+v*v*215);img.data[i+2]=Math.round(30+Math.sin(v*Math.PI)*150);img.data[i+3]=255;}t.putImageData(img,0,0);ctx.drawImage(tmp,0,0,canvas.width,canvas.height);}
$('#refresh').onclick=()=>refresh();$('#filter').oninput=renderList;$('#check-login').onclick=async()=>{await refresh();await openRecordingURL();};
$('#delete-recording').onclick=async()=>{
 if(!current)return;
 const target=current;
 const button=$('#delete-recording');button.disabled=true;
 try{
  await api(`api/recordings/${target.id}`,{method:'DELETE',headers:{'X-Requested-With':'XMLHttpRequest'}});
  if(current?.id===target.id)clearSelection();
  recordings=recordings.filter(r=>r.id!==target.id);renderList();notice('Recording deleted.');
  await refresh(true);
 }catch(e){notice(e.message);}finally{button.disabled=false;}
};
async function liveUpdates(){
 if(!document.hidden)await refresh(true);
 setTimeout(liveUpdates,2000);
}
document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh(true);});
setTimeout(liveUpdates,2000);
$('#login-form').onsubmit=async e=>{e.preventDefault();const form=e.target;const button=form.querySelector('button');button.disabled=true;$('#login-error').textContent='';try{const res=await fetch(`${webuiPath}/api/auth/login`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:form.password.value})});if(!res.ok)throw Error(res.status===429?'Too many attempts. Try again in a minute.':'Invalid WebUI password.');form.reset();await refresh();await openRecordingURL();}catch(err){$('#login-error').textContent=err.message;}finally{button.disabled=false;}};
$('#window-form').onsubmit=e=>{e.preventDefault();if(!current)return;const start=current.start+Number($('#window-start').value)*1000,end=start+Math.min(120,Number($('#window-length').value))*1000;$('#window-audio').replaceChildren(audioPanel(current,'input',start,end,'Microphone inspection',generation));};
$('#load-events').onclick=async()=>{if(!current)return;try{$('#events').textContent=(await api(`api/recordings/${current.id}/events`)).map(e=>JSON.stringify(e)).join('\n');}catch(e){notice(e.message);}};
window.addEventListener('popstate',openRecordingURL);
refresh().then(openRecordingURL);
