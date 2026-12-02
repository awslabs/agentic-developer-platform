import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import OperationalReviewCard from '@/pages/products/services/OperationalReviewCard';
import { createOperationalReview, listOperationalReviews, scheduleOperationalReview, type OperationalReview } from '@/services/devopsOperationalReviews';

vi.mock('@/services/devopsOperationalReviews', () => ({
  createOperationalReview: vi.fn(), listOperationalReviews: vi.fn(), scheduleOperationalReview: vi.fn(), reconcileOperationalReview: vi.fn(),
}));
const resource = 'arn:aws:ecs:us-east-1:123456789012:service/demo/demo';
const props = { productId: 'product', projectId: 'project', bindingId: 'binding', revision: 3, etag: '"hash"',
  resourceArns: [resource], enabled: true, authorized: true };
const review: OperationalReview = { review_id: 'review', name: 'availability', state: 'ready', native_asset_ref: { asset_id: 'asset', version: 1 },
  last_error: null, definition: { configuration_revision: 3, name: 'availability', policy_markdown: 'AV-1: Run at least two tasks.',
    resource_arns: [resource], tools: ['ecs:DescribeServices'] }, runs: [] };
beforeEach(() => vi.mocked(listOperationalReviews).mockResolvedValue({ reviews: [], schedule_mode: 'bounded_once' }));
afterEach(() => { vi.clearAllMocks(); vi.useRealTimers(); });

it('shows policy and resource fields immediately and makes required consent actionable', async () => {
  const authorize = vi.fn();
  render(<OperationalReviewCard {...props} authorized={false} onAuthorize={authorize} />);
  expect(screen.getByLabelText('Operational policies')).toBeVisible();
  expect(screen.getByRole('group', { name: 'Verified resources to review' })).toBeVisible();
  expect(screen.getByRole('button', { name: 'Create review' })).toBeDisabled();
  fireEvent.click(screen.getByRole('button', { name: 'Authorize operational reviews' }));
  expect(authorize).toHaveBeenCalledOnce();
  await act(async () => {});
  expect(createOperationalReview).not.toHaveBeenCalled();
});

it('uses the current configuration and only selected verified workload reads', async () => {
  vi.mocked(createOperationalReview).mockResolvedValue(review);
  render(<OperationalReviewCard {...props} />);
  await act(async () => {});
  fireEvent.change(screen.getByLabelText('Review name'), { target: { value: 'availability' } });
  fireEvent.change(screen.getByLabelText('Operational policies'), { target: { value: review.definition.policy_markdown } });
  fireEvent.click(screen.getByRole('checkbox', { name: resource }));
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Create review' })));
  expect(createOperationalReview).toHaveBeenCalledWith('product', 'project', 'binding', review.definition, '"hash"', expect.any(String));
  expect(scheduleOperationalReview).not.toHaveBeenCalled();
});

it('distinguishes collection from completion and refreshes a run without resubmitting', async () => {
  vi.useFakeTimers();
  const run = { run_id: 'run', review_id: 'review', state: 'collecting', scheduled_at: '2026-11-29T21:00:00Z',
    native_trigger_id: 'trigger', native_task_id: 'task', native_execution_id: 'execution', cleanup_state: 'paused',
    result_id: null, last_error: null, max_cost: '5' };
  vi.mocked(listOperationalReviews).mockResolvedValue({ reviews: [{ ...review, runs: [run] }], schedule_mode: 'bounded_once' });
  const open = vi.fn();
  render(<OperationalReviewCard {...props} onViewRun={open} />);
  await act(async () => {});
  fireEvent.change(screen.getByLabelText('Review'), { target: { value: 'review' } });
  expect(screen.getByText('Collecting report')).toBeVisible();
  expect(screen.queryByRole('button', { name: 'View findings and report' })).not.toBeInTheDocument();
  vi.mocked(listOperationalReviews).mockResolvedValue({ reviews: [{ ...review, runs: [{ ...run, state: 'completed', result_id: 'result' }] }], schedule_mode: 'bounded_once' });
  await act(async () => vi.advanceTimersByTime(5000));
  expect(screen.getByText('Completed')).toBeVisible();
  fireEvent.click(screen.getByRole('button', { name: 'View findings and report' }));
  expect(open).toHaveBeenCalledWith(expect.objectContaining({ run_id: 'run', result_id: 'result' }));
  expect(scheduleOperationalReview).not.toHaveBeenCalled();
});

it('ignores a previous Product response after the selection changes', async () => {
  let finish!: (value: Awaited<ReturnType<typeof listOperationalReviews>>) => void;
  vi.mocked(listOperationalReviews).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
  const view = render(<OperationalReviewCard {...props} />);
  view.rerender(<OperationalReviewCard {...props} productId="other-product" bindingId="other-binding" />);
  await act(async () => {});
  await act(async () => finish({ reviews: [review], schedule_mode: 'bounded_once' }));
  expect(screen.queryByRole('option', { name: 'availability' })).not.toBeInTheDocument();
});
