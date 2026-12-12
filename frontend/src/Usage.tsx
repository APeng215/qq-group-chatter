import { useEffect, useState } from 'react';
import { Alert, Button, Card, Progress, Segmented, Select, Table, Typography } from 'antd';
import { getJson } from './Console';

type Totals = Record<'input'|'output'|'cached'|'reasoning'|'total'|'missing'|'failed'|'calls', number|null>;
type Row = Totals & {feature: string; day: string; model: string};
type Snapshot = {today: string; rows: Row[]; disabled?: boolean};
const format = (v: number|null) => v == null ? '—' : v.toLocaleString('zh-CN');

function sum(rows: Row[]): Totals {
  const totals: Totals = {input:null, output:null, cached:null, reasoning:null, total:null, missing:0, failed:0, calls:0};
  for (const item of rows) for (const key of Object.keys(totals) as (keyof Totals)[]) {
    const n = item[key];
    if (n != null) totals[key] = (totals[key] ?? 0) + n;
  }
  return totals;
}

export default function Usage() {
  const [data, setData] = useState<Snapshot>({today:'', rows:[]});
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [days, setDays] = useState(7);
  const [model, setModel] = useState('');
  async function refresh() {
    setBusy(true);
    try { setData(await getJson<Snapshot>('/api/token-usage')); setError(''); }
    catch (e) { setError(String(e)); }
    finally { setBusy(false); }
  }
  useEffect(() => { void refresh(); }, []);
  const rows = data.rows.filter(r => (!model || r.model === model) &&
    (!days || Date.parse(data.today) - Date.parse(r.day) < days * 86400000));
  const total = sum(rows);
  const groups = [...new Set(rows.map(r=>r.feature))].map(feature =>
    ({feature, ...sum(rows.filter(r=>r.feature===feature))})).sort((a,b)=>(b.total??0)-(a.total??0));
  return <>
    <div className="toolbar">
      <Segmented value={days} onChange={setDays} options={[{label:'今天',value:1},{label:'近 7 天',value:7},{label:'近 30 天',value:30},{label:'全部',value:0}]}/>
      <Select aria-label="用量模型" value={model} onChange={setModel} options={[{value:'',label:'全部模型'}, ...[...new Set(data.rows.map(r=>r.model))].map(value=>({value,label:value}))]}/>
      <Button onClick={refresh} loading={busy}>刷新用量</Button>
    </div>
    {error && <Alert type="error" message={error}/>}
    {data.disabled && <Alert type="warning" message="模型调用记录已关闭"/>}
    <div className="stats">{([['已记录 Token',total.total],['输入',total.input],['输出',total.output],['调用次数',total.calls]] as const).map(([label,v])=>
      <Card size="small" key={label}><span>{label}</span><strong>{format(v)}</strong></Card>)}</div>
    <Card title="各功能模型用量" extra={<Typography.Text type="secondary">北京时间</Typography.Text>}>
      <Table rowKey="feature" dataSource={groups} loading={busy} pagination={false} scroll={{x:960}} columns={[
        {title:'功能',dataIndex:'feature',fixed:'left',width:160},
        {title:'用量占比',width:150,render:(_,r)=><Progress size="small" percent={Number((100*(r.total??0)/(total.total||1)).toFixed(1))} status="normal"/>},
        ...Object.entries({total:'合计',input:'输入',output:'输出',cached:'缓存命中',reasoning:'推理',calls:'调用',failed:'失败',missing:'缺失用量'}).map(([dataIndex,title])=>({title,dataIndex,align:'right' as const,render:format})),
      ]}/>
      <Typography.Paragraph type="secondary" style={{marginTop:16}}>
        每次模型请求只计一次。工具决策按此次选择的工具归类，汇总回复按最近一批工具归类，多工具合并列示。图片计入所在请求。缓存命中包含在输入中，推理包含在输出中。未返回的用量显示为 —，合计只统计已知值。外部服务费用与本地计算不在此列。
      </Typography.Paragraph>
    </Card>
  </>;
}
