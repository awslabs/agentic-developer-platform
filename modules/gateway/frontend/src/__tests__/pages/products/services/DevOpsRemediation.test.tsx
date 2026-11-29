import { act, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import DevOpsRemediation from '@/pages/products/services/DevOpsRemediation';
import { getDevOpsRemediation } from '@/services/l5Services';

vi.mock('@/services/l5Services', () => ({ getDevOpsRemediation: vi.fn() }));
vi.mock('@/components/TaskEventStream', () => ({ TaskEventStream: ({ taskId }: { taskId: string }) => <div>Live Task {taskId}</div> }));
afterEach(() => { vi.clearAllMocks(); vi.useRealTimers(); });

it('shows one live Task and distinguishes publication from recovery', async () => {
  vi.mocked(getDevOpsRemediation).mockResolvedValue({ state: 'waiting', stage: 'ci', task_id: 'task-one',
    publication: { provider: 'github', url: 'https://github.com/example/app/pull/1', number: 1, head_revision: 'a'.repeat(40) },
    ci: { state: 'pending', reason_codes: [] } });
  render(<DevOpsRemediation productId="p" projectId="j" resultId="r" />);
  expect(await screen.findByText('Live Task task-one')).toBeVisible();
  expect(screen.getByRole('link', { name: 'Pull request #1' })).toHaveAttribute('href', 'https://github.com/example/app/pull/1');
  expect(screen.getByText('Recovery').closest('li')).toHaveTextContent('pending');
  expect(screen.queryByText('Recovery verified')).not.toBeInTheDocument();
});

it('clears the previous result and ignores its delayed response', async () => {
  let finish!: (value: Awaited<ReturnType<typeof getDevOpsRemediation>>) => void;
  vi.mocked(getDevOpsRemediation).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
    .mockResolvedValueOnce({ state: 'blocked', stage: 'remediation_stopped', reason_code: 'task_failed', task_id: 'task-two' });
  const view = render(<DevOpsRemediation productId="p" projectId="j" resultId="old" />);
  view.rerender(<DevOpsRemediation productId="p" projectId="j" resultId="new" />);
  expect(await screen.findByText('Live Task task-two')).toBeVisible();
  await act(async () => finish({ state: 'complete', stage: 'recovered', task_id: 'old-task', recovery: { state: 'verified' } }));
  expect(screen.queryByText('Recovery verified')).not.toBeInTheDocument();
  expect(screen.queryByText('Live Task old-task')).not.toBeInTheDocument();
  expect(screen.getByRole('alert')).toHaveTextContent('task failed');
});

it('keeps PR-only delivery distinct from deployment and recovery', async () => {
  vi.mocked(getDevOpsRemediation).mockResolvedValue({ state: 'complete', stage: 'ready_for_review', task_id: 'task-one',
    ci: { state: 'passed', reason_codes: [] } });
  render(<DevOpsRemediation productId="p" projectId="j" resultId="r" />);
  expect(await screen.findByText('Pull request ready for review')).toBeVisible();
  expect(screen.getByText('Deployment').closest('li')).toHaveTextContent('pending');
  expect(screen.queryByText('Recovery verified')).not.toBeInTheDocument();
});

it('explains reconciled completion while preserving the original Task timeline', async () => {
  vi.mocked(getDevOpsRemediation).mockResolvedValue({ state: 'waiting', stage: 'ci', task_id: 'original-task',
    completion_reconciliation: { state: 'verified', task_state: 'failed', task_resumed: false, accepted_at: '2026-01-01T00:00:00Z' } });
  render(<DevOpsRemediation productId="p" projectId="j" resultId="r" />);
  expect(await screen.findByText(/The Task stopped during final reporting/)).toBeVisible();
  expect(screen.getByText('Live Task original-task')).toBeVisible();
  expect(screen.queryByText('Recovery verified')).not.toBeInTheDocument();
});
