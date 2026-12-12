import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import Usage from './Usage';

it('groups calls by feature and switches dates using server time', async () => {
  const rows = [
    {feature:'表情学习', day:'2026-12-13', model:'m', calls:1, total:41},
    {feature:'表情学习', day:'2026-12-12', model:'m', calls:1, total:23},
    {feature:'文字聊天', day:'2026-12-03', model:'m', calls:1, total:91},
  ];
  vi.spyOn(global, 'fetch').mockResolvedValue({ok:true, json:async()=>({today:'2026-12-13',rows})} as Response);
  render(<Usage/>);
  await screen.findByText('表情学习');
  expect(screen.getAllByText('64').length).toBeGreaterThan(0);
  expect(screen.queryByText('文字聊天')).toBeNull();
  fireEvent.click(screen.getByText('今天'));
  await waitFor(()=>expect(screen.getAllByText('41').length).toBeGreaterThan(0));
});
