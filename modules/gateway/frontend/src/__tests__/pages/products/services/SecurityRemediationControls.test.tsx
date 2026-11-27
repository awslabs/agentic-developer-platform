import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import SecurityRemediationControls from '@/pages/products/services/SecurityRemediationControls';
import * as api from '@/services/l5Services';
import { configuration } from '../../../fixtures/securityResultsWorkflow';

vi.mock('@/services/l5Services', () => ({ getSecurityConfiguration: vi.fn(), getSecurityRemediationAutomation: vi.fn(), saveSecurityConfiguration: vi.fn() }));
const saved = { value: configuration, etag: '"configuration-one"' };
beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(api.getSecurityRemediationAutomation).mockResolvedValue({ state: 'not_requested' });
});
afterEach(() => { vi.useRealTimers(); });

it('defaults off and saves only the product preference, keeping delivery and scan settings', async () => {
  const onProgress = vi.fn();
  vi.mocked(api.saveSecurityConfiguration).mockResolvedValue({ ...saved, etag: '"two"', value: {
    ...configuration, settings: { ...configuration.settings, continuum_auto_remediate: true },
  } });
  render(<SecurityRemediationControls productId="product" projectId="project" resultId="result" configuration={saved} onProgress={onProgress} />);
  const preferences = screen.getByText('Automatic remediation for new scans: Off');
  expect(preferences.closest('details')).not.toHaveAttribute('open');
  fireEvent.click(preferences);
  const checkbox = screen.getByRole('checkbox', { name: 'Automatically apply remediation after new Continuum scans' });
  expect(checkbox).not.toBeChecked();
  expect(api.saveSecurityConfiguration).not.toHaveBeenCalled();
  fireEvent.click(checkbox);
  await waitFor(() => expect(checkbox).toBeChecked());
  expect(screen.getByText('Automatic remediation for new scans: On')).toBeVisible();
  expect(api.saveSecurityConfiguration).toHaveBeenCalledExactlyOnceWith('product', 'project', { continuum_auto_remediate: true }, '"configuration-one"');
  expect(screen.getByText(/For existing findings/)).toBeInTheDocument();
});

it('shows a save failure and restores the authoritative value', async () => {
  vi.mocked(api.saveSecurityConfiguration).mockRejectedValue({ status: 412 });
  vi.mocked(api.getSecurityConfiguration).mockResolvedValue(saved);
  render(<SecurityRemediationControls productId="product" projectId="project" resultId="result" configuration={saved} onProgress={vi.fn()} />);
  fireEvent.click(screen.getByRole('checkbox'));
  await waitFor(() => expect(api.getSecurityConfiguration).toHaveBeenCalledWith('product', 'project'));
  expect(screen.getByRole('checkbox')).not.toBeChecked();
  expect(screen.getByRole('alert')).toHaveTextContent('could not be confirmed');
});

it('polls server progress and stops at Task handoff without dispatching from the browser', async () => {
  vi.useFakeTimers();
  const onProgress = vi.fn();
  vi.mocked(api.getSecurityRemediationAutomation)
    .mockResolvedValueOnce({ state: 'running', stage: 'preparing_task_board', updated_at: '2026-01-01T00:00:00Z' })
    .mockResolvedValue({ state: 'complete', stage: 'task_started', task_id: 'tsk-example', updated_at: '2026-01-01T00:00:05Z' });
  render(<SecurityRemediationControls productId="product" projectId="project" resultId="result" configuration={saved} onProgress={onProgress} />);
  await act(async () => {});
  expect(screen.getByText('Preparing the Task board')).toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(screen.getByText(/ADP Task started/)).toBeInTheDocument();
  expect(onProgress).toHaveBeenLastCalledWith(expect.objectContaining({ task_id: 'tsk-example' }));
  await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
  expect(api.getSecurityRemediationAutomation).toHaveBeenCalledTimes(2);
  expect(api.saveSecurityConfiguration).not.toHaveBeenCalled();
});

it('makes a blocked start explicit', async () => {
  vi.mocked(api.getSecurityRemediationAutomation).mockResolvedValue({ state: 'blocked', reason_code: 'budget_exceeded' });
  render(<SecurityRemediationControls productId="product" projectId="project" resultId="result" configuration={saved} onProgress={vi.fn()} />);
  await screen.findByText('Automatic remediation needs attention');
  expect(screen.getByText('The Task budget does not have enough headroom.')).toBeInTheDocument();
});
