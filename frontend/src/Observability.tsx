import {useEffect, useState} from 'react';
import {Alert, Button, Card, Checkbox, Drawer, Empty, Input, Select, Space, Spin, Table, Tabs, Tag} from 'antd';

type Entry = Record<string, string | number | boolean | null>;
type Round = {t:number; round_id:string; kind:string; revision:string; route:string; sent:number; finished:number; ms:number; bad:number};
type Bucket = {bucket:number; received:number; addressed:number};
type Snapshot = {
  activity?:Record<string,number>; start:string; end:string; summary:Record<string,number>; trend:Bucket[]; width:number;
  rounds:Round[]; incidents:Entry[]; tasks:Entry[]; host:Entry|null; calls:Entry[]; groups:Entry[];
};
const fmt = (x:unknown, suffix='') => x == null ? '—' : typeof x === 'number' ? x.toLocaleString('zh-CN', {maximumFractionDigits:1})+suffix : String(x)+suffix;
const clock = (value:string|number) => new Date(value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});
const label:Record<string,string> = {
  message_route:'消息路由', reply_lock:'等待会话锁', context_ready:'上下文就绪', model_started:'请求模型',
  model_completed:'模型返回', model_failed:'模型失败', model_response:'模型决策', image_selected:'选择图片',
  tool_started:'工具开始', tool_finished:'工具结束', tool_cached:'工具缓存命中', task_delivery:'定时投递',
  reply_sent:'回复已发', message_finished:'处理结束', harness_turn:'会话处理', memory_read:'记忆查询',
  memory_finished:'记忆处理完成', error:'错误', alert:'告警', recovered:'恢复', worker_poll:'Mac 轮询',
  rsi_enqueued:'RSI 已入队', rsi_step:'RSI 执行', rsi_notified:'RSI 已通知', windows_event:'Windows 事件',
  transport_offline:'适配器断开', qq_offline:'QQ 离线', status_unknown:'QQ 状态未知', disk_high:'磁盘占用高',
  model_errors:'近五分钟模型请求多次失败', queue_stalled:'RSI 待办积压', cpu_high:'CPU 占用高', memory_high:'内存占用高', lag_ms_high:'事件循环延迟高',
  telemetry_loss:'观测写入丢失', sampler_error:'采样异常',
};

function Events({rows, open}:{rows:Entry[]; open:(id:string)=>void}) {
  if (!rows.length) return <Empty description="该时段没有记录"/>;
  return <div className="ops-events">{rows.map((e,i)=><article key={i}>
    <time>{clock(String(e.ts))} · {String(e.ts).slice(20,23)} ms</time>
    <div><strong>{label[String(e.event)] || e.event}</strong> {e.code && (label[String(e.code)] || e.code)}
      {e.duration_ms!=null && <Tag>{fmt(e.duration_ms,' ms')}</Tag>}</div>
    <div>{Object.entries(e).filter(([k])=>!['ts','event','duration_ms','code'].includes(k)).map(([k,v])=>
      ['round_id','trace_id','job_id','task_id'].includes(k)
        ? <Button key={k} title={String(v)} size="small" type="link" onClick={()=>open(String(v))}>{k} {String(v).slice(0,12)}</Button>
        : <span key={k}>{k} {fmt(v)}　</span>)}</div>
  </article>)}</div>;
}

function Trend({s}:{s:Snapshot}) {
  const start=Date.parse(s.start)/1000;
  const bars=Array.from({length:Math.ceil((Date.parse(s.end)/1000-start)/s.width)},(_,i)=>{
    const bucket=start+i*s.width;
    return s.trend.find(b=>Math.abs(bucket-b.bucket)<1) || {bucket,received:0,addressed:0};
  });
  const high=Math.max(1,...bars.map(x=>x.received));
  return <Card size="small" title="消息趋势" extra={<><Tag color="blue">收到</Tag><Tag color="geekblue">触发应答</Tag></>}>
    <div className="ops-bars">{bars.map(b=><div key={b.bucket} title={clock(b.bucket*1000)+' 收到 '+b.received+' · 触发 '+b.addressed}
      style={{height:b.received/high*100+'%'}}><i style={{height:b.addressed/Math.max(1,b.received)*100+'%'}}/></div>)}</div>
    <div className="ops-scale"><span>{clock(s.start)}</span><span>{clock(s.end)}</span></div>
  </Card>;
}

async function read(query:string, signal:AbortSignal) {
  const res=await fetch('/api/observability?'+query,{cache:'no-store',signal});
  const data=await res.json();
  if (!res.ok) throw new Error(data.error || '查询失败');
  return data;
}

export default function Observability(){
  const [hours,setHours]=useState(24), [end,setEnd]=useState(''), [errors,setErrors]=useState(false);
  const [page,setPage]=useState(0), [refresh,setRefresh]=useState(0), [key,setKey]=useState('');
  const [data,setData]=useState<Snapshot>(), [events,setEvents]=useState<Entry[]>([]);
  const [failure,setFailure]=useState(''), [detailError,setDetailError]=useState('');
  const [detailPage,setDetailPage]=useState(0), [loading,setLoading]=useState(true);
  const open=(id:string)=>{setKey(id.trim());setDetailPage(0);};
  const range='hours='+hours+(end?'&until='+Date.parse(end+'+08:00')/1000:'');
  useEffect(()=>{
    const controller=new AbortController();
    setLoading(true);
    read(range+'&errors='+Number(errors)+'&offset='+page*50,controller.signal)
      .then(s=>{if(!controller.signal.aborted){setData(s);setFailure('');}})
      .catch(e=>{if(!controller.signal.aborted)setFailure(e.message);})
      .finally(()=>{if(!controller.signal.aborted)setLoading(false);});
    return ()=>controller.abort();
  },[range,errors,page,refresh]);
  useEffect(()=>{
    if(!key)return;
    const controller=new AbortController();
    setEvents([]); setDetailError('');
    read(range+'&key='+encodeURIComponent(key)+'&offset='+detailPage*500,controller.signal)
      .then(s=>{if(!controller.signal.aborted)setEvents(s.events);})
      .catch(e=>{if(!controller.signal.aborted)setDetailError(e.message);});
    return ()=>controller.abort();
  },[range,key,detailPage]);
  const s=data?.summary, h=data?.host;
  return <section className="ops">
    <div className="toolbar">
      <Select aria-label="时间范围" value={hours} onChange={v=>{setHours(v);setPage(0);}}
        options={[1,24,168,720].map(v=>({value:v,label:v<48?v+' 小时':v/24+' 天'}))}/>
      <label>截至北京时间 <input type="datetime-local" value={end} onChange={e=>{setEnd(e.target.value);setPage(0);}}/></label>
      <Button onClick={()=>{setEnd('');setPage(0);setRefresh(v=>v+1);}}>刷新至现在</Button>
      <Input.Search placeholder="轮次 / 模型 / 任务 ID" onSearch={open} allowClear/>
    </div>
    {failure && <Alert type="error" message={failure} showIcon/>}
    <Spin spinning={loading}>
    {data && s && !failure && <>
      <Card size="small" title="最近一次采样" extra={h ? clock(String(h.ts)) : '尚无记录'}>
        {h && <Space wrap>
          <Tag color={h.status==='online'?'green':'orange'}>QQ {h.status==='online'?'在线':h.status==='offline'?'离线':'未确认'}</Tag>
          {Object.entries({connections:'适配器连接',qq:'QQ 进程',neronet:'NeroNet 进程',cpu:'CPU %',memory:'内存 %',disk:'磁盘 %',
          network_rx_kbps:'下行 KiB/s',network_tx_kbps:'上行 KiB/s',lag_ms:'事件循环 ms',waiting:'RSI 待办',worker_age:'Mac 轮询间隔 s',
          dropped:'丢弃事件',revision:'版本'}).map(([k,title])=><Tag key={k}>{title} {k==='revision'?String(h[k]||'—').slice(0,8):fmt(h[k])}</Tag>)}
        </Space>}
        {!end && h && Date.now()-Date.parse(String(h.ts))>180000 && <Alert type="warning" message="采样已超过 3 分钟，请核对服务状态"/>}
      </Card>
      <div className="stats">{Object.entries({'收到消息':fmt(s.received),'旁听':fmt(s.observed),'触发应答':fmt(s.addressed),
        '已发回复':fmt(s.replied),'发送占比':s.addressed?fmt(100*s.replied/s.addressed,'%'):'—','已结束未回复':fmt(s.no_reply),
        '缺少结束记录':fmt(s.unfinished),'应答耗时 P95':fmt(s.p95_ms,' ms')}).map(([k,v])=>
        <Card size="small" key={k}><span>{k}</span><strong>{v}</strong></Card>)}</div>
      <Trend s={data}/>
      {data.activity && <Card size="small" title="业务概览">
        <Space wrap>{Object.entries({turns:'会话轮次',resumed:'续接',compressed:'发生压缩',fallbacks:'Harness 异常',
          models:'模型成功',model_errors:'模型失败',tools:'工具执行',cached_tools:'工具缓存命中',images:'成功请求附图',
          delivered:'定时已发',unconfirmed:'定时未确认或过期',max_delay:'最大调度延迟 s',memory_warnings:'记忆警告'})
          .map(([k,title])=><Tag key={k}>{title} {fmt(data.activity?.[k])}</Tag>)}</Space>
      </Card>}
      <Tabs items={[
        {key:'rounds',label:'消息链路',children:<>
          <Checkbox checked={errors} onChange={e=>{setErrors(e.target.checked);setPage(0);}}>只看异常或未回复</Checkbox>
          <Table rowKey="round_id" size="small" pagination={false} scroll={{x:700}} dataSource={data.rounds}
            columns={[{title:'北京时间',render:(_,r)=>clock(r.t*1000)},{title:'来源',dataIndex:'kind'},
            {title:'处理结果',render:(_,r)=><>{r.route==='observe'?'旁听':r.sent?'已发回复':r.finished?'未回复':'缺结束记录'} {r.bad===1 && <Tag color="red">异常</Tag>}</>},
            {title:'耗时',render:(_,r)=>fmt(r.ms,' ms')},{title:'版本',render:(_,r)=>r.revision?.slice(0,8)},
            {title:'查看链路',render:(_,r)=><Button type="link" onClick={()=>open(r.round_id)}>{r.round_id.slice(0,12)}</Button>}]}/>
          <Space><Button disabled={!page} onClick={()=>setPage(page-1)}>上页</Button>{page+1}<Button disabled={data.rounds.length<50} onClick={()=>setPage(page+1)}>下页</Button></Space>
        </>},
        {key:'calls',label:'模型与工具',children:<Table size="small" pagination={false} scroll={{x:960}} rowKey={r=>String(r.event)+r.name}
          dataSource={data.calls} columns={Object.entries({event:'事件',name:'名称',calls:'次数',failures:'异常',p95_ms:'P95 ms',input:'输入',output:'输出',cached:'缓存命中',reasoning:'思考',peak_input:'单次最大输入'}).map(([k,title])=>({title,dataIndex:k,render:v=>fmt(v)}))}/>},
        {key:'tasks',label:'定时任务与 RSI',children:<Events rows={data.tasks} open={open}/>},
        {key:'errors',label:'告警与异常',children:<Events rows={data.incidents} open={open}/>},
        {key:'groups',label:'事件统计',children:<Table size="small" rowKey={r=>JSON.stringify(r)} dataSource={data.groups} columns={Object.entries({event:'事件',stage:'阶段 / 动作',result:'结果',n:'次数',failures:'异常'}).map(([k,title])=>({title,dataIndex:k}))}/>}
      ]}/>
    </>}</Spin>
    <Drawer open={!!key} title="事件时间线" width="min(720px,100vw)" onClose={()=>open('')}>
      <TypographyId value={key}/>
      {detailError?<Alert type="error" message={detailError}/>:<Events rows={events} open={open}/>}
      <Space><Button disabled={!detailPage} onClick={()=>setDetailPage(detailPage-1)}>上页</Button>
        <Button disabled={events.length<500} onClick={()=>setDetailPage(detailPage+1)}>下页</Button></Space>
    </Drawer>
  </section>;
}
function TypographyId({value}:{value:string}){return <code style={{overflowWrap:'anywhere'}}>{value}</code>;}
