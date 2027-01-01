'use strict';
const $ = id => document.getElementById(id);
function el(tag, text, cls) {
  const n = document.createElement(tag);
  if (text != null) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}
const box = (cls, ...items) => {
  const n = el('div', null, cls);
  n.append(...items);
  return n;
};
const small = s => el('small', s);
const fmt = v => v == null ? '—' : v.toLocaleString('zh-CN');
const duration = n => n == null ? '—' : n >= 1000 ? (n / 1000).toFixed(1)+' s' : Math.round(n)+' ms';
const time = t => new Date(t).toLocaleString('sv-SE',{timeZone:'Asia/Shanghai'}).slice(5);
const badge = (s,cls='') => el('span',s,'pill '+cls);
const kind = x => ({group:'群聊',private:'私聊',chat_agent:'聊天',memory_planner:'记忆整理',weather:'天气',stickers:'表情'})[x] || x || '其他';
const toolName = name => name?.replace(/^mcp__qq__/,'') || '工具';
const title = r => r.question || r.answer || kind(r.component)+' · 后台调用';
const status = r => r.bad ? badge('异常','bad') : r.sent ? badge('已发送','good') : badge(r.sent === 0 ? '未见发送' : '无发送记录');
const json = value => {
  if (typeof value === 'string') { try { value = JSON.parse(value); } catch {} }
  return el('pre',typeof value === 'string' ? value : JSON.stringify(value,null,2),'json');
};
let rounds=[], selected, detail, tab='overview', seq=0, refreshing=false;
async function get(endpoint) {
  const res = await fetch('/api/'+endpoint,{headers:{'X-Shennai-Read':'1'},cache:'no-store',signal:AbortSignal.timeout(24000)});
  if (!res.ok) throw Error(({404:'记录已轮换，请刷新列表。',429:'已有查询在进行，请稍后重试。'})[res.status] || '无法读取服务器记录，请检查 SSH 连接。');
  return res.json();
}
function warn(text) {
  $('error').hidden = !text;
  $('error').textContent = text;
}
function list() {
  const type = $('component').value, f = $('filter').value, q = $('search').value.trim().toLowerCase();
  const shown = rounds.filter(r => (type==='all' || r.component===type || r.kind===type || (type==='aux' && r.component!=='chat_agent'))
    && (f==='all' || f==='bad' && r.bad || f==='tools' && r.tools.length ||
        f==='images' && r.tools.includes('send_images') || f==='web' && r.tools.includes('web_search'))
    && [r.question,r.answer,r.id,...r.tools].join(' ').toLowerCase().includes(q));
  $('total').textContent = shown.length+' / '+rounds.length;
  $('list').replaceChildren(...shown.map(r=>{
    const b=el('button',null,'record'+(selected?.id===r.id?' active':''));
    b.dataset.id=r.id;
    b.append(box('between',small(time(r.created)),status(r)),el('strong',title(r)),
      box('between',small(kind(r.kind || r.component)+' · '+r.calls+' 次调用'),small(duration(r.ms))));
    b.onclick=()=>openRound(r);
    return b;
  }));
  if (!shown.length) {
    $('list').append(box('empty','没有匹配的轮次'));
    ++seq; selected=detail=null;
    $('detail').replaceChildren(box('empty','试试其他搜索词或筛选条件'));
  } else if (!shown.some(r=>r.id===selected?.id)) openRound(shown[0]);
}
async function openRound(r, keep=false) {
  const request=++seq;
  selected=r;
  detail=null;
  warn('');
  for (const item of $('list').children) item.classList.toggle('active',item.dataset.id===r.id);
  if (!keep) { tab='overview'; $('detail').scrollTop=0; }
  $('detail').replaceChildren(box('empty','正在读取本轮调用与事件…'));
  try {
    const data=await get('round/'+r.id);
    if (seq!==request) return;
    detail=data;
    render();
  } catch(e) {
    if (seq===request) $('detail').replaceChildren(box('empty',e.message+' 点击该轮重试。'));
  }
}
async function refresh(auto=false) {
  if (refreshing) return;
  refreshing=true;
  $('refresh').disabled=true;
  try {
    const {host,rounds:data}=await get('list');
    warn('');
    const fresh=host.age!=null && host.age<150;
    const ok=fresh && host.status==='online' && host.connections>0;
    $('health').className=ok?'ok':'bad';
    $('health').textContent= ok ? 'OneBot 在线 · '+host.connections+' 连接' : fresh?'请检查 OneBot':'采样已过期';
    $('stamp').textContent=(host.revision?.slice(0,7)||'—')+' · 北京时间 '+time(Date.now()).slice(-8);
    $('health').title='最近采样 '+fmt(host.age)+' 秒前 · CPU '+fmt(host.cpu)+'% · 内存 '+fmt(host.memory)+'% · 丢弃事件 '+fmt(host.dropped);
    const old=selected;
    rounds=data;
    list();
    const next=rounds.find(r=>r.id===old?.id);
    if (next && selected?.id===next.id && (!auto || JSON.stringify(next)!==JSON.stringify(old))) openRound(next,true);
  } catch(e) {
    warn(e.message+' 当前保留上次读取的数据。');
    $('health').className='bad'; $('health').textContent='读取失败';
    if (!rounds.length) $('detail').replaceChildren(box('empty','暂时无法连接，请点击刷新重试。'));
  } finally { refreshing=false; $('refresh').disabled=false; }
}
function fold(label, side, index, open=false) {
  const node=el('details'), head=el('summary'), body=box('inside');
  if (index!=null) head.append(el('em',String(index+1).padStart(2,'0')));
  head.append(el('b',label),small(side)); node.append(head,body); node.open=open;
  return [node,body];
}
function section(parent,heading,value,raw=false) {
  if (value==null || value==='') return;
  parent.append(el('h2',heading),raw?json(value):el('pre',value));
}
function render() {
  const r=selected, {events,calls}=detail;
  const last=[...calls].reverse().find(c=>c.final_reply);
  const count=calls.filter(c=>c.reasoning_content).length;
  const intro=box('intro',box('meta',status(r),kind(r.kind||r.component),time(r.created)+' 北京时间',
      el('code',(r.version||'').slice(0,7)),el('code',r.id)),el('h1',title(r)));
  const metric=(k,v)=>box('',small(k),el('b',v));
  const metrics=box('metrics',metric('端到端',duration(r.ms)),metric('模型调用',calls.length+' 次'),
      metric('总 Token',fmt(r.tokens)),metric('输入缓存命中',r.prompt? (100*r.cached/r.prompt).toFixed(1)+'%':'—'));
  intro.append(metrics);
  const nav=el('nav'), body=box('body');
  const tabs={overview:'概览',cot:'思考 CoT · '+count,tools:'工具调用',context:'上下文',events:'事件 · '+events.length};
  for (const [id,label] of Object.entries(tabs)) {
    const btn=el('button',label,id===tab?'active':'');
    btn.onclick=()=>{tab=id;render();$('detail').scrollTop=0;};
    nav.append(btn);
  }
  if (tab==='overview') {
    if (detail.question && detail.question!==r.question) section(body,'完整提问',detail.question);
    const a=box('answer');
    section(a,'处理后正文',last?.final_reply || (events.some(e=>e.event==='image_sent')?'已记录图片发送，未记录文字正文。':'没有记录最终正文。'));
    const media=events.filter(e=>e.event==='image_sent' || e.event==='sticker_sent').length;
    const parts=events.filter(e=>e.event==='reply_part_sent').length;
    if(media || parts) a.append(small('QQ 发送记录 · 文字 '+parts+' 段 · 图片及表情 '+media+' 张'));
    body.append(a,el('h2','模型调用轨迹'),small('按调用时间排列，点开可对比模型原文、处理后正文和用量。'));
  }
  if (tab==='cot') body.append(small('仅展示 DeepSeek 接口实际返回并记录的 reasoning_content。未记录的步骤不会补写。'));
  if (tab==='context') body.append(small('点开调用后读取该步完整请求，可能包含群聊、私聊与记忆内容。仅在本机查看。'));
  if (tab==='events') {
    body.append(small('按服务器时间排列。QQ 发送结果以 reply_part_sent、image_sent 等事件为准。'));
    for(const e of events) {
      const [node,inside]=fold([e.event,e.name||e.stage||e.tool||e.error_type].filter(Boolean).join(' · '),
        time(e.t*1000).slice(-8)+'  '+(e.duration_ms!=null?duration(e.duration_ms):''));
      node.className='event'+(e.bad?' badrow':'');
      inside.append(json(e)); body.append(node);
    }
    if(!events.length)body.append(box('empty','本轮没有对应的运行事件'));
  } else {
    let seen=0;
    calls.forEach((c,i)=>{
      const traces=c.tool_events||[], fns=c.tools||[];
      if (tab==='tools' && !traces.length && !fns.length) return;
      const label=kind(c.component)+' · '+(fns.map(f=>toolName(f.name)).join(' + ') || (c.final_reply?'最终回复':c.operation||'模型响应'));
      const [node,inside]=fold(label,(c.model||'')+' · '+duration(c.duration_ms),i,
        (tab==='cot' && !!c.reasoning_content) || tab==='tools' && !seen || tab==='overview' && (c===last || c.status==='error'));
      seen++;
      if (c.status==='error' || c.fallback_reason) node.className='badrow';
      if (tab==='cot') {
        inside.append(el('pre',c.reasoning_content || '该步未记录思考内容'));
      } else if(tab==='tools') {
        for(const f of fns) section(inside,toolName(f.name)+' · 模型参数',f.arguments,true);
        for(const t of traces) {
          section(inside,t.name+' · 实际参数',t.arguments,true);
          section(inside,'返回结果 · '+duration(t.duration_ms),t.result,true);
        }
        if(!traces.length) inside.append(small('本次没有记录执行结果，请对照事件时间线。'));
      } else if(tab==='context') {
        inside.append(small('读取中…'));
        node.ontoggle=async()=>{
          if(!node.open || node.dataset.loaded) return;
          node.dataset.loaded='1';
          try {
            const messages=await get('context/'+c.trace_id);
            inside.replaceChildren();
            for (const m of messages) {
              const [part,p]=fold(m.role,fmt(JSON.stringify(m).length)+' 字符');
              const {content,...other}=m;
              if(typeof content==='string') p.append(el('pre',content));
              else if(Array.isArray(content)) {
                for(const block of content) p.append(block.type==='text'?el('pre',block.text):json(block));
              } else if(content) p.append(json(content));
              if(Object.keys(other).length>1) p.append(json(other));
              inside.append(part);
            }
          } catch(e) { inside.textContent=e.message; delete node.dataset.loaded; }
        };
      } else {
        section(inside,'模型原文',c.response_text);
        section(inside,'处理后正文',c.final_reply);
        section(inside,'工具请求',fns.length?fns:null,true);
        section(inside,'错误或回退',[c.error_type,c.error_message,c.fallback_reason,c.validation_error].filter(Boolean).join(' · '));
        section(inside,'图片输入',c.image_context,true);
        section(inside,'Token 用量',c.usage,true);
        inside.append(small('Trace ID · '+c.trace_id));
      }
      body.append(node);
    });
    if (!seen) body.append(box('empty','本轮没有工具调用'));
  }
  $('detail').replaceChildren(intro,nav,body);
}
$('refresh').onclick=()=>refresh();
$('component').onchange=$('filter').onchange=$('search').oninput=list;
setInterval(()=>{if($('auto').checked && !document.hidden)refresh(true);},30000);
refresh();
