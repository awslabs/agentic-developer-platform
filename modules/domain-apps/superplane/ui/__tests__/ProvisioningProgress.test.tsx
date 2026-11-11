import { act, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ProvisioningSteps, WorkspaceDeploymentProgress } from '@superplane-ui/ProvisioningProgress';
import { parseWorkspace } from '@superplane-ui/client';
import * as client from '@superplane-ui/client';

afterEach(() => { vi.restoreAllMocks(); vi.useRealTimers(); });
import type { ProvisioningProgress } from '@superplane-ui/contract';

const progress: ProvisioningProgress = {
  steps: [
    { id: 'plan', label: 'Prepare deployment plan', state: 'completed' },
    { id: 'infrastructure', label: 'Provision EKS cluster', state: 'completed' },
    { id: 'configure', label: 'Configure workspace', state: 'paused' },
    { id: 'verify', label: 'Verify access and health', state: 'pending' },
  ],
  completed: 2, total: 4, current_step: 'configure',
  message: 'Deployment needs attention.', observed_at: '2026-10-14T12:00:00Z',
};

describe('deployment progress', () => {
  it('shows completed count, remaining steps and the stopped step', () => {
    render(<ProvisioningSteps progress={progress} />);
    expect(screen.getByText('2 of 4 steps complete · 2 remaining')).toBeInTheDocument();
    expect(screen.getByText('Needs attention')).toBeInTheDocument();
    expect(screen.getByText('Configure workspace').closest('li')).toHaveAttribute('aria-current', 'step');
    expect(screen.getByText('Not started')).toBeInTheDocument();
    expect(screen.getByRole('progressbar')).toHaveAttribute('value', '2');
  });

  it('identifies retained progress when refresh is unavailable', () => {
    render(<ProvisioningSteps progress={progress} problem="Could not refresh." />);
    expect(screen.getByText(/Showing the last recorded progress/)).toBeInTheDocument();
  });

  it('rejects inconsistent counts instead of overstating completion', () => {
    const workspace = { id: 'workspace', name: 'Example', status: 'Provisioning', provisioning_progress: progress };
    expect(parseWorkspace(workspace)?.provisioning_progress?.completed).toBe(2);
    expect(parseWorkspace({ ...workspace, provisioning_progress: { ...progress, completed: 4 } })?.provisioning_progress).toBeNull();
  });
});

function detailed(): ProvisioningProgress {
  return {
    ...progress,
    observed_at: new Date().toISOString(),
    last_progress_at: new Date(Date.now() - 15_000).toISOString(),
    execution_expires_at: new Date(Date.now() + 20_000).toISOString(),
    bootstrap_attempt: 'current', current_substep: '3.2',
    steps: progress.steps.map((step) => step.id === 'configure' ? {
      ...step, state: 'running', substeps: [
        { id: '3.1', label: 'Start worker and check cluster', state: 'completed', elapsed_seconds: 12 },
        { id: '3.2', label: 'Prepare workspace access', state: 'running', elapsed_seconds: 72, completed_items: 24, total_items: 29 },
        { id: '3.3', label: 'Check cluster prerequisites', state: 'pending' },
      ],
    } : step),
  };
}

it('renders real substages, elapsed time and item counts', () => {
  render(<ProvisioningSteps progress={detailed()} />);
  expect(screen.getByRole('list', { name: 'Configure workspace substages' })).toBeInTheDocument();
  expect(screen.getByText('1 of 3 substages complete')).toBeInTheDocument();
  expect(screen.getByText('Elapsed 1m 12s')).toBeInTheDocument();
  expect(screen.getByText('24 of 29 permissions prepared')).toBeInTheDocument();
  expect(screen.getByText('Prepare workspace access').closest('li')).toHaveAttribute('aria-current', 'step');
});

it('labels previous attempts without highlighting them as current work', () => {
  render(<ProvisioningSteps progress={{ ...detailed(), bootstrap_attempt: 'previous' }} />);
  expect(screen.getByText(/Substages show the previous attempt/)).toBeInTheDocument();
  expect(screen.getByText('Prepare workspace access').closest('li')).not.toHaveAttribute('aria-current');
});

it('does not display running after the execution authority has expired', () => {
  render(<ProvisioningSteps progress={{ ...detailed(), execution_expires_at: new Date(Date.now() - 1000).toISOString() }} />);
  expect(screen.queryByText('In progress')).not.toBeInTheDocument();
  expect(screen.getByText(/Execution authority expired/)).toBeInTheDocument();
});

it('does not display running from stale observations or a failed refresh', () => {
  render(<ProvisioningSteps progress={{ ...detailed(), observed_at: new Date(Date.now() - 60_000).toISOString() }} problem="Could not refresh." />);
  expect(screen.queryByText('In progress')).not.toBeInTheDocument();
  expect(screen.getByText(/Live progress updates are unavailable/)).toBeInTheDocument();
});

it('parses only known substage fields and rejects invalid counts and duplicate ids', () => {
  const value = detailed();
  const raw = { id: 'workspace', name: 'Example', status: 'Provisioning', provisioning_progress: value };
  const child = value.steps[2].substeps![1];
  Object.assign(child, { provider_response: 'must not enter component state' });
  const parsed = parseWorkspace(raw)?.provisioning_progress;
  expect(parsed?.steps[2].substeps?.[1]).not.toHaveProperty('provider_response');
  child.completed_items = 30;
  expect(parseWorkspace(raw)?.provisioning_progress).toBeNull();
  child.completed_items = 24;
  child.elapsed_seconds = -1;
  expect(parseWorkspace(raw)?.provisioning_progress).toBeNull();
  child.elapsed_seconds = 72;
  child.id = '3.1';
  expect(parseWorkspace(raw)?.provisioning_progress).toBeNull();
});


it('refreshes real progress and clears retained data when permission is revoked', async () => {
  vi.useFakeTimers();
  const value = parseWorkspace({ id: 'workspace', name: 'Example', status: 'Provisioning', provisioning_progress: detailed() })!;
  const next = structuredClone(value);
  next.provisioning_progress!.steps[2].substeps![1].completed_items = 27;
  const read = vi.spyOn(client, 'getWorkspace')
    .mockResolvedValueOnce({ ok: true, value })
    .mockResolvedValueOnce({ ok: true, value: next })
    .mockResolvedValue({ ok: false, unavailable: { reason: 'not-permitted', endpoint: 'getWorkspace', detail: 'Denied' } });
  await act(async () => { render(<WorkspaceDeploymentProgress workspaceId="workspace" />); });
  expect(screen.getByText('24 of 29 permissions prepared')).toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(screen.getByText('27 of 29 permissions prepared')).toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(screen.queryByText(/permissions prepared/)).not.toBeInTheDocument();
  expect(read).toHaveBeenCalledTimes(3);
});

it('discards a late response after switching workspace', async () => {
  const old = parseWorkspace({ id: 'old', name: 'Old', status: 'Provisioning', provisioning_progress: detailed() })!;
  const next = parseWorkspace({ id: 'next', name: 'Next', status: 'Provisioning', provisioning_progress: { ...detailed(), message: 'Current workspace progress' } })!;
  let finish!: (value: { ok: true; value: typeof old }) => void;
  vi.spyOn(client, 'getWorkspace').mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }))
    .mockResolvedValue({ ok: true, value: next });
  const view = render(<WorkspaceDeploymentProgress workspaceId="old" />);
  await act(async () => { view.rerender(<WorkspaceDeploymentProgress workspaceId="next" />); });
  expect(screen.getByText('Current workspace progress')).toBeInTheDocument();
  await act(async () => { finish({ ok: true, value: old }); });
  expect(screen.getByText('Current workspace progress')).toBeInTheDocument();
});
