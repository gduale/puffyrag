'use strict';
const $ = id => document.getElementById(id);
const paths = {
  terminal:'M5 6l6 6-6 6m8 0h6',
  plus:'M5 12h14M12 5v14', x:'M6 6l12 12M6 18L18 6',
  search:'M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0M16 16l5 5',
  sliders:'M3 7h3m5 0h10M3 17h10m5 0h3M11 7a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0M18 17a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0',
  panel:'M5 4h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V6q0-2 2-2M9 4v16',
  moon:'M20 14A9 9 0 0 1 10 4a8.6 8.6 0 1 0 10 10Z',
  sun:'M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0M12 1v2m0 18v2M1 12h2m18 0h2M4 4l1 1m14 14 1 1m0-16-1 1M5 19l-1 1',
  layers:'M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5',
  down:'M6 9l6 6 6-6', up:'M12 20V4m-7 7 7-7 7 7', arrow:'M6 18 18 6M6 6h12v12',
  lock:'M6 10h12q2 0 2 2v7q0 2-2 2H6q-2 0-2-2v-7q0-2 2-2M8 10V7a4 4 0 0 1 8 0v3M12 14v3',
  chat:'M6 4h12q3 0 3 3v9q0 3-3 3H9l-6 3V7q0-3 3-3z',
  network:'M9 3h6v5H9zM3 16h6v5H3zM15 16h6v5h-6zM12 8v4m-6 4v-4h12v4',
  box:'M12 2l9 5v10l-9 5-9-5V7zM3 7l9 5 9-5m-9 5v10M7.5 4.5l9 5',
  drive:'M3 12l3-8h12l3 8v7H3zM3 12h18M7 15.5h.2M11 15.5h.2',
  mail:'M3 5h18v14H3zM3 6l9 7 9-7',
  spark:'M11 3c1 7 2 8 9 9-7 1-8 2-9 9-1-7-2-8-9-9 7-1 8-2 9-9zM19 2v5m-2.5-2.5h5'
};
function el(tag, text='', cls='') {
  const node=document.createElement(tag);
  node.className=cls;
  node.textContent=text;
  return node;
}
function icon(name) {
  const ns='http://www.w3.org/2000/svg', svg=document.createElementNS(ns,'svg');
  const path=document.createElementNS(ns,'path');
  for(const [attr,value] of Object.entries({viewBox:'0 0 24 24',fill:'none',stroke:'currentColor',
      'stroke-width':1.8,'stroke-linecap':'round','stroke-linejoin':'round','aria-hidden':true}))
    svg.setAttribute(attr,value);
  path.setAttribute('d',paths[name]);
  svg.append(path);
  return svg;
}
function button(label, cls, click) {
  const node=el('button',label,cls);
  node.type='button';
  node.onclick=click;
  return node;
}
document.querySelectorAll('[data-icon]').forEach(n=>n.append(icon(n.dataset.icon)));
document.querySelectorAll('[data-example]').forEach(b=>{
  const badge=el('i');
  b.dataset.original=b.textContent;
  badge.append(icon(b.dataset.example));
  b.replaceChildren(badge,el('span',b.dataset.original),icon('arrow'));
  b.onclick=()=>{ $('question').value=b.textContent; resize(); $('question').focus(); };
});
if (!navigator.platform.includes('Mac')) document.querySelector('kbd').textContent='Ctrl K';

function load(key, fallback) {
  try {return JSON.parse(localStorage.getItem('obsd.'+key)) ?? fallback;} catch {return fallback;}
}
function save(key, value) {
  try {localStorage.setItem('obsd.'+key,JSON.stringify(value));}
  catch {notice('Could not save data in this browser.');}
}
async function request(path, data) {
  const resp=await fetch('/api/'+path,data ? {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)} : {});
  const result=await resp.json();
  if(!resp.ok) throw Error(result.error || 'Local server error.');
  return result;
}
const fmt=n=>n.toLocaleString('en-US');
let sessions=load('history',[]), current=null, info=null, scope=null, view='home', revision=0, readerVersion=0;
function notice(message='') {
  $('notice').textContent=message;
  $('notice').hidden=!message;
}
function setTheme(dark) {
  document.documentElement.classList.toggle('dark',dark);
  $('theme').replaceChildren(icon(dark?'sun':'moon'));
  save('dark',dark);
}
setTheme(load('dark',false));
$('theme').onclick=()=>setTheme(!document.documentElement.classList.contains('dark'));
$('panel').onclick=()=>document.body.classList.toggle(matchMedia('(max-width:800px)').matches?'open':'closed');
const hideMenu=()=>document.body.classList.remove('open');
$('veil').onclick=hideMenu;
$('top').value=load('top','3');
$('top').onchange=()=>save('top',$('top').value);
$('settings').onclick=$('status').onclick=()=>{ hideMenu(); $('prefs').showModal(); refresh(); };
$('refresh').onclick=refresh;
document.querySelectorAll('.close').forEach(b=>b.onclick=()=>b.closest('dialog').close());
$('clear').onclick=()=>{
  if(sessions.length && !confirm('Clear all chats in this browser?')) return;
  sessions=[]; save('history',sessions); $('prefs').close(); reset();
};
function picks(){
  for (const id of ['mode','list']) $(id+'Name').textContent=$(id).selectedOptions[0]?.textContent || '';
  document.querySelectorAll('#lists button').forEach(n=>n.classList.toggle('active',n.dataset.list===$('list').value));
}
function emptySubtitle(){
  const n=info?.lists.reduce((a,b)=>a+b.messages,0) || 0;
  $('subtitle').textContent=n?'Explore '+fmt(n)+' messages from the OpenBSD mailing lists.':'No indexed messages. Run python3 ingest.py and then python3 threads.py.';
}
async function refresh(){
  try {
    info=await request('status');
    let messages=0, threads=0;
    const value=$('list').value;
    $('lists').replaceChildren();
    $('list').replaceChildren(new Option('All lists',''));
    for (const list of info.lists) {
      messages+=list.messages; threads+=list.threads;
      const b=button(list.name+'@','nav',()=>browse(list.name));
      b.dataset.list=list.name;
      b.prepend(icon('mail'));
      b.append(el('span',fmt(list.messages),'count'));
      $('lists').append(b);
      $('list').add(new Option(list.name+'@',list.name));
    }
    $('list').value=info.lists.some(l=>l.name===value)?value:'';
    picks();
    const label=info.model==='qwen3:4b-instruct'?'Qwen3 4B':info.model;
    $('model').textContent=info.ready?label:info.online?'Model missing':'Ollama offline';
    $('status').classList.toggle('online',info.ready);
    const warning=info.dirty.length?'Update threads with python3 threads.py.':
      !info.online?'Start Ollama with ollama serve.':
      !info.ready?'Run ollama pull '+info.model:'';
    const lines=[fmt(messages)+' messages · '+fmt(threads)+' threads','Answer model · '+info.model];
    if(info.online)lines.push('EmbeddingGemma · '+fmt(info.embedded)+' indexed messages');
    if(warning)lines.push(warning);
    $('summary').textContent=lines.join('\n');
    if(view==='home'){
      emptySubtitle();
      notice(warning);
    }
  } catch(e) {notice(e.message);$('summary').textContent=e.message;}
}
function drawHistory(){
  $('history').replaceChildren();
  if(!sessions.length)$('history').append(el('p','Your chats will appear here.'));
  for(const s of sessions){
    const row=el('div','','hist'), b=button('','nav',()=>restore(s));
    b.classList.toggle('active',s===current);
    b.title=s.turns[0].question;
    b.append(icon('chat'),el('span',b.title));
    const remove=button('','square',()=>{
      sessions=sessions.filter(old=>old!==s);save('history',sessions);
      if(s===current)reset();else drawHistory();
    });
    remove.title='Delete chat';remove.setAttribute('aria-label',remove.title);remove.append(icon('x'));
    row.append(b,remove);$('history').append(row);
  }
}
function resize(){
  const q=$('question');
  q.style.height='auto';
  q.style.height=Math.min(160,q.scrollHeight)+'px';
}
function setScope(value){
  scope=value;
  const prompts=['What problem does this thread describe?', 'What solutions were suggested?', 'Did anyone confirm a fix?'];
  document.querySelectorAll('[data-example]').forEach((b,i)=>{
    b.querySelector('span').textContent=scope?prompts[i]:b.dataset.original;
  });
  if(view==='home') {
    $('question').placeholder=scope?'Ask about this thread…':'Ask a question about OpenBSD…';
    document.querySelector('h1').textContent=scope?'Ask about this thread':'Ask the archives';
    if(scope)$('subtitle').textContent='Answers will only use messages from this thread.';
    else if(info)emptySubtitle();
  }
  $('scope').hidden=!scope;
  $('scope').querySelector('span').textContent=scope?'Thread · '+scope.subject:'';
  document.querySelectorAll('.picker').forEach(n=>n.hidden=!!scope);
  if(scope){$('list').value=scope.list;picks();}
}
$('scope').querySelector('button').onclick=()=>{setScope(null);$('question').focus();};
function reset(next='home'){
  revision++;
  current=null;
  view=next;
  hideMenu();
  document.body.classList.toggle('browse',view==='browse');
  document.body.classList.toggle('chat',view==='chat');
  $('find').classList.toggle('active',view==='browse');
  $('title').textContent=view==='browse'?'Search':'Assistant';
  document.querySelector('h1').textContent=view==='browse'?'Search the archives':'Ask the archives';
  $('question').placeholder=view==='browse'?'Search threads…':'Ask a question about OpenBSD…';
  $('question').value='';
  $('question').rows=view==='home'?2:1;
  $('feed').replaceChildren();$('results').replaceChildren();
  $('list').value=''; $('mode').value='hybrid';
  $('send').replaceChildren(icon(view==='browse'?'search':'up'));
  $('send').disabled=false;
  setScope(null); notice(); picks(); drawHistory();resize();
  $('scroll').scrollTop=0;
  if(view==='home' && info) emptySubtitle();
}
function goHome(){
  reset();
  $('question').focus();
}
$('home').onclick=goHome;
$('new').onclick=goHome;
$('find').onclick=()=>browse('');
document.addEventListener('keydown',e=>{
  if(e.key==='Escape')hideMenu();
  if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==='k' && !document.querySelector('dialog[open]')){
    e.preventDefault();browse('');
  }
});
$('question').oninput=resize;
$('question').onkeydown=e=>{
  if(e.key==='Enter' && !e.shiftKey && !e.isComposing){
    e.preventDefault();if(!$('send').disabled)$('form').requestSubmit();
  }
};
function options(){
  return {list:$('list').value,mode:$('mode').value,top:Number($('top').value)};
}
function showResults(rows, heading){
  $('results').replaceChildren(el('h2',rows.length?heading:'No results.'));
  for(const r of rows){
    const b=button('','result',()=>read(r));
    b.append(el('strong',r.subject||'No subject'),el('small',[r.list+'@',r.author,r.date,r.messages+' msg'].join(' · ')),el('span',r.excerpt));
    $('results').append(b);
  }
}
async function browse(name){
  reset('browse');
  $('list').value=name;picks();
  $('question').focus();
  if(name) await latest(name);
  else $('subtitle').textContent='Search for a topic or select a mailing list to read recent threads.';
}
async function latest(name){
  const token=++revision;
  $('subtitle').textContent='Latest threads on '+name+'@';
  $('results').replaceChildren();
  notice('Loading…');
  try{
    const rows=await request('recent',{list:name});
    if(token===revision){notice();showResults(rows,'Recent threads');}
  } catch(e){if(token===revision)notice(e.message);}
}
$('mode').onchange=picks;
$('list').onchange=()=>{
  picks();
  if(view==='browse' && !$('question').value.trim()) browse($('list').value);
};
async function read(source){
  const token=++readerVersion;
  $('messages').replaceChildren(el('p','Loading…'));
  $('readerTitle').textContent='Discussion thread';
  $('focusThread').disabled=true;
  $('reader').showModal();
  try{
    const rows=await request('thread',{mid:source.mail_id});
    if(token!==readerVersion)return;
    $('readerTitle').textContent=rows[0].list+'@ · '+rows.length+' message'+(rows.length===1?'':'s');
    $('messages').replaceChildren();
    for(const row of rows){
      const article=el('article');
      const parent=rows.find(p=>p.mail_id===row.parent);
      const ref=row.article?'#'+row.article:'mail '+row.mail_id;
      article.classList.toggle('selected',row.mail_id===source.mail_id);
      article.append(el('div',[ref,row.author,row.date,parent?.article?'In reply to #'+parent.article:''].filter(Boolean).join(' · '),'meta'),
                     el('strong',row.subject),el('pre',row.body||'No readable text.'));
      $('messages').append(article);
    }
    $('messages').querySelector('.selected')?.scrollIntoView({block:'start'});
    $('focusThread').disabled=false;
    $('focusThread').onclick=()=>{
      $('reader').close();reset();
      setScope({mid:source.mail_id,list:source.list,subject:source.subject});
      $('question').focus();
    };
  }catch(e){$('messages').replaceChildren(el('p',e.message));}
}
function startTurn(question){
  const user=el('div',question,'user'), bot=el('div','','bot');
  const title=el('strong','Reading the archives…');
  title.prepend(el('span','','loading'));bot.append(title);
  $('feed').append(user,bot);
  user.scrollIntoView({block:'start'});
  return bot;
}
function render(bot,turn){
  const title=el('strong','Assistant');title.prepend(icon('spark'));
  bot.replaceChildren(title);
  const p=el('p');
  for(const part of turn.answer.split(/(\[\d+\])/)){
    const source=turn.sources.find(s=>'['+s.id+']'===part);
    if(source){
      const cite=button(source.id,'cite',()=>read(source));cite.title=source.subject;p.append(cite);
    }else p.append(part);
  }
  bot.append(p);
  if(turn.sources.length)bot.append(el('h2','Sources'));
  for(const source of turn.sources){
    const b=button('','source',()=>read(source));
    b.append(el('span',source.id,'cite'),el('span',source.subject||'No subject'),
             el('small',[source.list+'@',source.article?'#'+source.article:'',source.date].join(' ')),icon('arrow'));
    b.title=source.author+' · '+source.subject;
    bot.append(b);
  }
}
function restore(s){
  reset('chat');current=s;
  $('list').value=s.list;$('mode').value=({hybride:'hybrid',texte:'text',semantique:'semantic'})[s.mode] ?? s.mode;setScope(s.scope);picks();
  for(const t of s.turns)render(startTurn(t.question),t);
  drawHistory();$('scroll').scrollTop=$('scroll').scrollHeight;
}
$('form').onsubmit=async e=>{
  e.preventDefault();
  const question=$('question').value.trim();
  if(!question || $('send').disabled)return;
  const opts=options(), token=++revision;
  $('send').disabled=true;notice();
  let bot;
  try{
    if(view==='browse'){
      notice('Searching…');$('results').replaceChildren();
      const rows=await request('search',{question,...opts});
      if(token!==revision)return;
      $('subtitle').textContent='Results for “'+question+'”';
      notice(rows.length && opts.mode==='hybrid' && !rows.some(r=>r.semantic_rank)?'Keyword results only.':'');
      showResults(rows,rows.length+' thread'+(rows.length>1?'s':''));
      return;
    }
    view='chat';document.body.classList.add('chat');
    $('question').value='';$('question').rows=1;resize();
    bot=startTurn(question);
    const previous=current?.turns.at(-1)?.question||'';
    const result=await request('ask',{question,previous,mid:scope?.mid,...opts});
    if(token!==revision)return;
    const turn={question,answer:result.answer,sources:result.sources.map(({excerpt,...metadata})=>metadata)};
    render(bot,turn);
    if(!current)current={turns:[]};
    Object.assign(current,opts,{scope});current.turns.push(turn);
    sessions=[current,...sessions.filter(s=>s!==current)].slice(0,20);
    save('history',sessions);drawHistory();
    $('question').placeholder='Ask a follow-up question…';
    bot.scrollIntoView({block:'start'});
  } catch(err){
    if(token!==revision)return;
    if(bot){ bot.replaceChildren(el('p',err.message,'error')); if(!$('question').value)$('question').value=question;resize(); }
    else notice(err.message);
  } finally {if(token===revision)$('send').disabled=false;}
};
drawHistory();
refresh();
