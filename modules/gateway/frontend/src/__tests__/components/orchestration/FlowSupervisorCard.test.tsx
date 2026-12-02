import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { FlowSupervisorCard, type SupervisorState } from '@/components/orchestration/FlowSupervisorCard';
import { apiClient } from '@/services/api';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), put: vi.fn() } }));
const hasPermission = vi.fn();
vi.mock('@/hooks/usePermissions', () => ({ usePermissions: () => ({ hasPermission }) }));

function show(state: Partial<SupervisorState> = {}) {
  const value: SupervisorState = { enabled: false, revision: 2, model_id: 'global.anthropic.claude-opus-5-5',
    status: 'off', last_check_at: null, next_check_at: null, summary: null, error: null, checks: [], activities: [], ...state };
  vi.mocked(apiClient.get).mockResolvedValue(value);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  render(<MemoryRouter><QueryClientProvider client={client}><FlowSupervisorCard flowId="flow-1" /></QueryClientProvider></MemoryRouter>);
  return value;
}

beforeEach(() => { vi.clearAllMocks(); hasPermission.mockReturnValue(true); });

describe('Flow supervisor', () => {
  it('distinguishes recovery requests and refusals from delivery completion', async () => {
    show({ enabled: true, status: 'checking', tool_activities: [
      { id: 'inspect', node_id: 'n', operation: 'inspect', status: 'observed', detail: null, created_at: new Date().toISOString() },
      { id: 'recover', node_id: 'n', operation: 'recover', status: 'refused', detail: 'Repair requires owner approval', created_at: new Date().toISOString() },
    ] });
    await screen.findByText('Checking progress');
    await userEvent.click(screen.getByText(/Supervisor activity/));
    expect(screen.getByRole('list', { name: 'Supervisor investigations and recovery' })).toBeVisible();
    expect(screen.getByText('Repair requires owner approval')).toBeVisible();
    expect(screen.queryByText('Flow complete')).not.toBeInTheDocument();
  });

  it('shows the current guidance outcome instead of its earlier queued tool receipt', async () => {
    const created_at = new Date().toISOString();
    show({ enabled: true, status: 'complete', activities: [{ id: 'steer', node_id: 'n', run_id: 'r', status: 'progress_observed',
      reason: 'Simplify the approach', instruction: 'Keep the small table.', outcome: 'Engine confirmed completion.', created_at }],
      tool_activities: [{ id: 'steer', node_id: 'n', operation: 'steer', status: 'queued', detail: 'Delivery unverified', created_at }],
      checks: [{ id: 'check', trigger: 'scheduled', status: 'completed', created_at, completed_at: created_at }] });
    await screen.findByText('Latest guidance');
    expect(within(screen.getByText('Latest guidance').parentElement!).getByText('Progress observed after guidance')).toBeVisible();
    await userEvent.click(screen.getByText('Supervisor activity (2)'));
    expect(screen.queryByText('Delivery unverified')).not.toBeInTheDocument();
    expect(screen.queryByText('Steering request')).not.toBeInTheDocument();
  });

  it('shows supervision off independently of ordinary delivery', async () => {
    show();
    expect(await screen.findByText('Supervisor off')).toBeVisible();
    expect(screen.getByText('No check-in scheduled')).toBeVisible();
    expect(screen.getByText('No check-in yet')).toBeVisible();
    expect(screen.getByRole('link', { name: 'Persona and model mapping' })).toHaveAttribute('href', '/settings/agent-models');
  });

  it('saves the revision and waits for server-confirmed state', async () => {
    const state = show();
    vi.mocked(apiClient.put).mockResolvedValue({ ...state, enabled: true, revision: 3, status: 'monitoring' });
    await screen.findByText('Supervisor off');
    await userEvent.click(screen.getByRole('checkbox', { name: 'Enable supervisor monitoring' }));
    await waitFor(() => expect(apiClient.put).toHaveBeenCalledWith('/orchestration/flows/flow-1/supervisor', { enabled: true, expected_revision: 2 }));
    expect(await screen.findByText('Monitoring')).toBeVisible();
  });

  it('shows overdue checks with the last assessment', async () => {
    show({ enabled: true, status: 'monitoring', last_check_at: new Date(Date.now() - 1200000).toISOString(),
      next_check_at: new Date(Date.now() - 60000).toISOString(), summary: 'Waiting for independent review.' });
    expect(await screen.findByText('Check-in overdue')).toBeVisible();
    expect(screen.getByText('Waiting for independent review.')).toBeVisible();
    expect(screen.getByText(/seconds overdue/)).toBeVisible();
  });

  it('explains a blocked check without an overdue countdown or claiming it is running', async () => {
    show({ enabled: true, status: 'blocked', next_check_at: new Date(Date.now() - 60000).toISOString(),
      error: 'Model verification is missing or expired. This check will retry automatically after verification succeeds.' });
    expect(await screen.findByText('Supervisor needs attention')).toBeVisible();
    expect(screen.getByRole('alert')).toHaveTextContent('verification is missing or expired');
    expect(screen.getByText('Waiting for recovery')).toBeVisible();
    expect(screen.queryByText('Check-in overdue')).not.toBeInTheDocument();
    expect(screen.queryByText('Check in progress')).not.toBeInTheDocument();
    expect(screen.queryByText(/seconds overdue/)).not.toBeInTheDocument();
  });

  it('lets readers inspect history without changing settings', async () => {
    hasPermission.mockReturnValue(false);
    show({ enabled: true, status: 'checking', activities: [{ id: 'a', node_id: 'n', run_id: 'r', status: 'queued',
      reason: 'Repeated failed approach', instruction: 'Use the configured target.', outcome: null, created_at: new Date().toISOString() }] });
    await screen.findByText('Checking progress');
    expect(screen.getByRole('checkbox')).toBeDisabled();
    await userEvent.click(screen.getByText('Supervisor activity (1)'));
    expect(within(screen.getByRole('list', { name: 'Supervisor guidance history' })).getByText(/Guidance queued/)).toBeVisible();
    expect(screen.queryByText('Guidance delivered')).not.toBeInTheDocument();
  });

  it('shows service unavailability without a countdown or promising active monitoring', async () => {
    show({ enabled: true, status: 'unavailable', next_check_at: new Date(Date.now() - 60000).toISOString(),
      readiness: { status: 'unavailable', code: 'service_disabled', message: 'The supervisor service is not enabled for this deployment.' },
      error: 'The supervisor service is not enabled for this deployment.' });
    expect(await screen.findByText('Supervisor unavailable')).toBeVisible();
    expect(screen.getByRole('alert')).toHaveTextContent('service is not enabled');
    expect(screen.getByText('Waiting for service')).toBeVisible();
    expect(screen.getByText('Check-ins will appear here after the issue below is resolved.')).toBeVisible();
    expect(screen.getByRole('checkbox')).toBeChecked();
    expect(screen.queryByText('Check-in overdue')).not.toBeInTheDocument();
    expect(screen.queryByText(/seconds overdue/)).not.toBeInTheDocument();
    expect(screen.queryByText(/as the supervisor monitors/)).not.toBeInTheDocument();
  });
});
