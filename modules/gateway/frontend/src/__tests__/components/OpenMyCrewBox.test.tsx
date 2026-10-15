import { beforeEach, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import OpenMyCrewBox from '@/components/chat/OpenMyCrewBox';
import { apiClient } from '@/services/api';
import { resolveCrewDashboardDestination } from '@/services/crewDashboard';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), request: vi.fn() } }));
vi.mock('@/services/crewDashboard', () => ({ resolveCrewDashboardDestination: vi.fn() }));

const cost = { estimated_cost_usd: '1.25', reconciled_cost_usd: null, total_cost_usd: null,
  coverage: 'partial_unknown', retained_resources: [{ kind: 'workspace_disk', size_gb: 30 }] };
const box = { desktop_id: 'owned', template: 'approved', profile: 'crew', status: 'running',
  observed_state: 'running', machine_generation: 2, infrastructure_cost: cost };
const ready = { health: 'ready', lease: { target_kind: 'ec2-instance', target_ref: 'owned', generation: 2 } };
const handoff = 'https://crew.example.test/crew/handoff';

function tab() {
  const windowTab = { opener: window, location: { href: '' }, close: vi.fn() };
  vi.spyOn(window, 'open').mockReturnValue(windowTab as unknown as Window);
  return windowTab;
}

beforeEach(() => {
  vi.restoreAllMocks();
  vi.mocked(apiClient.get).mockReset().mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items: [] };
    if (endpoint === '/cloud-desktops/crew-template') return { contract_version: 1, template: 'approved' };
    if (endpoint === '/cloud-desktops/owned') return box;
    if (endpoint === '/crew/target') return ready;
    if (endpoint === '/cloud-desktops/owned/operations/op') return { desktop_id: 'owned', operation_id: 'op', status: 'succeeded', progress: 'running' };
    throw new Error(`Unexpected endpoint: ${endpoint}`);
  });
  vi.mocked(apiClient.request).mockReset().mockResolvedValue({ desktop_id: 'owned', operation_id: 'op', status: 'pending', progress: 'requested' });
  vi.mocked(resolveCrewDashboardDestination).mockReset().mockResolvedValue('https://crew.example.test/?token=test');
});

it('selects an approved template, polls owner operation and verifies host readiness before opening', async () => {
  const windowTab = tab();
  render(<OpenMyCrewBox handoffUrl={handoff} />);
  fireEvent.click(screen.getByRole('button', { name: 'Open my EC2 Crew' }));
  await waitFor(() => expect(windowTab.location.href).toBe('https://crew.example.test/?token=test'));
  expect(apiClient.request).toHaveBeenCalledWith('/cloud-desktops/ensure', expect.objectContaining({
    method: 'POST', body: { template: 'approved', profile: 'crew' },
    headers: { 'Idempotency-Key': expect.any(String) }, signal: expect.any(AbortSignal),
  }));
  expect(apiClient.get).toHaveBeenCalledWith('/cloud-desktops/owned/operations/op', expect.any(AbortSignal));
  expect(apiClient.get).toHaveBeenCalledWith('/crew/target', expect.any(AbortSignal));
  expect(screen.getByText(/Estimated usage: \$1.25.*Total cost unknown.*Retained storage: workspace_disk \(30 GB\)/)).toBeInTheDocument();
  expect(windowTab.close).not.toHaveBeenCalled();
});

it('retains the existing box and cost when waking, and does not infer Crew readiness from running', async () => {
  const windowTab = tab();
  vi.mocked(apiClient.get).mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items: [{ ...box, status: 'stopped', observed_state: 'stopped' }] };
    if (endpoint === '/cloud-desktops/owned') return box;
    if (endpoint === '/cloud-desktops/owned/operations/op') return { desktop_id: 'owned', operation_id: 'op', status: 'succeeded', progress: 'running' };
    if (endpoint === '/crew/target') return new Promise(() => {});
    throw new Error('unexpected endpoint');
  });
  const view = render(<OpenMyCrewBox handoffUrl={handoff} />);
  fireEvent.click(screen.getByRole('button', { name: 'Open my EC2 Crew' }));
  await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('Machine running; waiting for verified Crew readiness'));
  expect(windowTab.location.href).toBe('');
  expect(resolveCrewDashboardDestination).not.toHaveBeenCalled();
  expect(apiClient.get).not.toHaveBeenCalledWith('/cloud-desktops/crew-template', expect.anything());
  expect(screen.getByText(/Retained storage: workspace_disk/)).toBeInTheDocument();
  view.unmount();
  expect(windowTab.close).toHaveBeenCalledOnce();
});

it('refuses another host generation and never sends a handoff', async () => {
  const windowTab = tab();
  vi.mocked(apiClient.get).mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items: [box] };
    if (endpoint === '/cloud-desktops/owned') return box;
    if (endpoint === '/crew/target') return { ...ready, lease: { ...ready.lease, generation: 3 } };
    throw new Error('unexpected endpoint');
  });
  vi.mocked(apiClient.request).mockResolvedValueOnce({ desktop_id: 'owned', operation_id: null, status: 'succeeded', progress: 'last_observed_running' });
  render(<OpenMyCrewBox handoffUrl={handoff} />);
  fireEvent.click(screen.getByRole('button', { name: 'Open my EC2 Crew' }));
  await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('crew_target_mismatch'));
  expect(windowTab.close).toHaveBeenCalledOnce();
  expect(resolveCrewDashboardDestination).not.toHaveBeenCalled();
});

it('refuses another desktop profile before invoking ensure', async () => {
  const windowTab = tab();
  vi.mocked(apiClient.get).mockResolvedValueOnce({ contract_version: 1, items: [{ ...box, profile: 'other' }] });
  render(<OpenMyCrewBox handoffUrl={handoff} />);
  fireEvent.click(screen.getByRole('button', { name: 'Open my EC2 Crew' }));
  await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('desktop_profile_conflict'));
  expect(windowTab.close).toHaveBeenCalledOnce();
  expect(apiClient.request).not.toHaveBeenCalled();
});

it('shows provider progress and refuses a failed operation without claiming the machine is ready', async () => {
  const windowTab = tab();
  let finish!: (operation: unknown) => void;
  vi.mocked(apiClient.get).mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items: [] };
    if (endpoint === '/cloud-desktops/crew-template') return { contract_version: 1, template: 'approved' };
    if (endpoint === '/cloud-desktops/owned/operations/op') return new Promise(resolve => { finish = resolve; });
    throw new Error('unexpected endpoint');
  });
  render(<OpenMyCrewBox handoffUrl={handoff} />);
  fireEvent.click(screen.getByRole('button', { name: 'Open my EC2 Crew' }));
  await waitFor(() => expect(finish).toBeTypeOf('function'));
  finish({ desktop_id: 'owned', operation_id: 'op', status: 'failed', progress: 'provider_unavailable', error_class: 'provider_unavailable' });
  await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('desktop_operation_failed'));
  expect(windowTab.close).toHaveBeenCalledOnce();
  expect(apiClient.get).not.toHaveBeenCalledWith('/crew/target', expect.anything());
  expect(resolveCrewDashboardDestination).not.toHaveBeenCalled();
});

it('reports a blocked Crew migration without opening the dashboard or hiding retained storage', async () => {
  const windowTab = tab();
  vi.mocked(apiClient.get).mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items: [{ ...box, status: 'stopped' }] };
    if (endpoint === '/cloud-desktops/owned') return { ...box, status: 'stopped' };
    if (endpoint === '/cloud-desktops/owned/operations/op') return {
      desktop_id: 'owned', operation_id: 'op', status: 'failed', progress: 'installing_assistant', error_class: 'crew_migration_blocked',
    };
    throw new Error(`Unexpected endpoint: ${endpoint}`);
  });
  render(<OpenMyCrewBox handoffUrl={handoff} />);
  fireEvent.click(screen.getByRole('button', { name: 'Open my EC2 Crew' }));
  await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Crew upgrade blocked: workspace compatibility is not verified; existing data is preserved.'));
  expect(screen.getByText(/Retained storage: workspace_disk/)).toBeInTheDocument();
  expect(windowTab.close).toHaveBeenCalledOnce();
  expect(resolveCrewDashboardDestination).not.toHaveBeenCalled();
});
