import {fireEvent,render,screen} from '@testing-library/react';
import {it,expect,vi} from 'vitest';
import Observability from './Observability';

it('opens a sanitized round and reports missing samples', async()=>{
  const round='a'.repeat(32);
  const start='2026-12-21T10:00:00+08:00';
  const snapshot={summary:{addressed:1,replied:1}, rounds:[{round_id:round,t:1790000000,sent:1,kind:'group'}],
    host:null,trend:[],width:3600,start,end:'2026-12-22T10:00:00+08:00',calls:[],groups:[],tasks:[],incidents:[]};
  const fetcher=vi.spyOn(global,'fetch').mockResolvedValueOnce({ok:true,json:async()=>snapshot} as Response)
    .mockResolvedValueOnce({ok:true,json:async()=>({events:[{ts:start,event:'model_completed',duration_ms:105}]})} as Response);
  render(<Observability/>);
  fireEvent.click(await screen.findByText(round.slice(0,12)));
  expect(await screen.findByText('模型返回')).toBeInTheDocument();
  expect(fetcher.mock.calls[1][0]).toContain('key='+round);
  expect(screen.getByText('尚无记录')).toBeInTheDocument();
});
