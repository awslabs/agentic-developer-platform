import { beforeEach, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import OpenMyCrewBox from '@/components/chat/OpenMyCrewBox';
import { apiClient } from '@/services/api';
import { resolveCrewDashboardDestination } from '@/services/crewDashboard';
import { enrollCrewHost } from '@/services/crewHostEnrollment';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), request: vi.fn() } }));
vi.mock('@/services/crewDashboard', () => ({ resolveCrewDashboardDestination: vi.fn() }));
vi.mock('@/services/crewHostEnrollment', () => ({ enrollCrewHost: vi.fn() }));

const cost = { estimated_cost_usd: '1.25', reconciled_cost_usd: null, total_cost_usd: null,
  coverage: 'partial_unknown', retained_resources: [{ kind: 'workspace_disk', size_gb: 30 }] };
const box = { desktop_id: 'owned', template: 'approved', profile: 'crew', status: 'running',
  observed_state: 'running', machine_generation: 2, infrastructure_cost: cost };
const ready = { health: 'ready', lease: { target_kind: 'ec2-instance', target_ref: 'owned', generation: 2 } };
const handoff = 'https://crew.example.test/crew/handoff';
const destination = 'https://crew.example.test/?token=test';

function renderAction() {
  return render(<MemoryRouter><OpenMyCrewBox handoffUrl={handoff} /></MemoryRouter>);
}

function openSpy(result: Window | null = { opener: null } as unknown as Window) {
  return vi.spyOn(window, 'open').mockReturnValue(result);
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
  vi.mocked(resolveCrewDashboardDestination).mockReset().mockResolvedValue(destination);
  vi.mocked(enrollCrewHost).mockReset().mockResolvedValue(undefined);
});

it('selects an approved template, polls owner operation, verifies host readiness, then opens the resolved destination', async () => {
  const open = openSpy();
  renderAction();
  fireEvent.click(screen.getByRole('button', { name: 'Open my EC2 Crew' }));
  await waitFor(() => expect(open).toHaveBeenCalledWith(destination, '_blank', 'noopener,noreferrer'));
  expect(open).toHaveBeenCalledOnce();
  expect(apiClient.request).toHaveBeenCalledWith('/cloud-desktops/ensure', expect.objectContaining({
    method: 'POST', body: { template: 'approved', profile: 'crew' },
    headers: { 'Idempotency-Key': expect.any(String) }, signal: expect.any(AbortSignal),
  }));
  expect(apiClient.get).toHaveBeenCalledWith('/cloud-desktops/owned/operations/op', expect.any(AbortSignal));
  expect(apiClient.get).toHaveBeenCalledWith('/crew/target', expect.any(AbortSignal));
  expect(screen.getByText(/Estimated usage: \$1.25.*Total cost unknown.*Retained storage: workspace_disk \(30 GB\)/)).toBeInTheDocument();
  expect(screen.queryByRole('link', { name: 'Open in new tab' })).not.toBeInTheDocument();
});

it('never opens a tab before the destination is known, and retains the existing box and cost when waking', async () => {
  const open = openSpy();
  vi.mocked(apiClient.get).mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items: [{ ...box, status: 'stopped', observed_state: 'stopped' }] };
    if (endpoint === '/cloud-desktops/owned') return box;
    if (endpoint === '/cloud-desktops/owned/operations/op') return { desktop_id: 'owned', operation_id: 'op', status: 'succeeded', progress: 'running' };
    if (endpoint === '/crew/target') return new Promise(() => {});
    throw new Error('unexpected endpoint');
  });
  const view = renderAction();
  fireEvent.click(screen.getByRole('button', { name: 'Open my EC2 Crew' }));
  await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('Machine running; checking Crew on this host'));
  expect(open).not.toHaveBeenCalled();
  expect(resolveCrewDashboardDestination).not.toHaveBeenCalled();
  expect(apiClient.get).not.toHaveBeenCalledWith('/cloud-desktops/crew-template', expect.anything());
  expect(screen.getByText(/Retained storage: workspace_disk/)).toBeInTheDocument();
  view.unmount();
  expect(open).not.toHaveBeenCalled();
});

it('offers the resolved URL as a link when the browser blocks the late pop-up', async () => {
  openSpy(null);
  renderAction();
  fireEvent.click(screen.getByRole('button', { name: 'Open my EC2 Crew' }));
  const link = await screen.findByRole('link', { name: 'Open in new tab' });
  expect(link).toHaveAttribute('href', destination);
  expect(link).toHaveAttribute('rel', 'noopener noreferrer');
  expect(screen.getByRole('alert')).toHaveTextContent('The browser blocked the new tab');
  expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
});

it('enrolls the host automatically when the Crew target is missing, then opens once Crew is ready', async () => {
  const open = openSpy();
  let targetCalls = 0;
  vi.mocked(apiClient.get).mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items: [box] };
    if (endpoint === '/cloud-desktops/owned') return box;
    if (endpoint === '/crew/target') {
      targetCalls += 1;
      if (vi.mocked(enrollCrewHost).mock.calls.length === 0) throw { status: 404, detail: { error: 'crew_target_missing' } };
      return ready;
    }
    throw new Error('unexpected endpoint');
  });
  vi.mocked(apiClient.request).mockResolvedValueOnce({ desktop_id: 'owned', operation_id: null, status: 'succeeded', progress: 'last_observed_running' });
  renderAction();
  fireEvent.click(screen.getByRole('button', { name: 'Open my EC2 Crew' }));
  await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('Host enrolled; waiting for Crew to start'));
  await waitFor(() => expect(open).toHaveBeenCalledWith(destination, '_blank', 'noopener,noreferrer'), { timeout: 5000 });
  expect(enrollCrewHost).toHaveBeenCalledExactlyOnceWith('owned', expect.any(AbortSignal));
  await waitFor(() => expect(targetCalls).toBe(3)); // missing → (enroll) → ready → one more from the post-open refresh
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
});

it('surfaces an enrollment refusal by name and stops without opening', async () => {
  const open = openSpy();
  vi.mocked(apiClient.get).mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items: [box] };
    if (endpoint === '/cloud-desktops/owned') return box;
    if (endpoint === '/crew/target') throw { status: 404, detail: { error: 'crew_target_missing' } };
    throw new Error('unexpected endpoint');
  });
  vi.mocked(apiClient.request).mockResolvedValueOnce({ desktop_id: 'owned', operation_id: null, status: 'succeeded', progress: 'last_observed_running' });
  vi.mocked(enrollCrewHost).mockRejectedValueOnce({ status: 409, detail: 'Host enrollment requires a new public key' });
  renderAction();
  fireEvent.click(screen.getByRole('button', { name: 'Open my EC2 Crew' }));
  await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Host enrollment refused: Host enrollment requires a new public key'));
  expect(enrollCrewHost).toHaveBeenCalledOnce();
  expect(open).not.toHaveBeenCalled();
  expect(resolveCrewDashboardDestination).not.toHaveBeenCalled();
  expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
});

it('refuses another host generation and never sends a handoff', async () => {
  const open = openSpy();
  vi.mocked(apiClient.get).mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items: [box] };
    if (endpoint === '/cloud-desktops/owned') return box;
    if (endpoint === '/crew/target') return { ...ready, lease: { ...ready.lease, generation: 3 } };
    throw new Error('unexpected endpoint');
  });
  vi.mocked(apiClient.request).mockResolvedValueOnce({ desktop_id: 'owned', operation_id: null, status: 'succeeded', progress: 'last_observed_running' });
  renderAction();
  fireEvent.click(screen.getByRole('button', { name: 'Open my EC2 Crew' }));
  await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('crew_target_mismatch'));
  expect(open).not.toHaveBeenCalled();
  expect(resolveCrewDashboardDestination).not.toHaveBeenCalled();
});

it('refuses another desktop profile before invoking ensure', async () => {
  const open = openSpy();
  vi.mocked(apiClient.get).mockResolvedValueOnce({ contract_version: 1, items: [{ ...box, profile: 'other' }] });
  renderAction();
  fireEvent.click(screen.getByRole('button', { name: 'Open my EC2 Crew' }));
  await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('desktop_profile_conflict'));
  expect(open).not.toHaveBeenCalled();
  expect(apiClient.request).not.toHaveBeenCalled();
});

it('shows provider progress and refuses a failed operation without claiming the machine is ready', async () => {
  const open = openSpy();
  let finish!: (operation: unknown) => void;
  vi.mocked(apiClient.get).mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items: [] };
    if (endpoint === '/cloud-desktops/crew-template') return { contract_version: 1, template: 'approved' };
    if (endpoint === '/cloud-desktops/owned/operations/op') return new Promise(resolve => { finish = resolve; });
    throw new Error('unexpected endpoint');
  });
  renderAction();
  fireEvent.click(screen.getByRole('button', { name: 'Open my EC2 Crew' }));
  await waitFor(() => expect(finish).toBeTypeOf('function'));
  finish({ desktop_id: 'owned', operation_id: 'op', status: 'failed', progress: 'provider_unavailable', error_class: 'provider_unavailable' });
  await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('desktop_operation_failed'));
  expect(open).not.toHaveBeenCalled();
  expect(apiClient.get).not.toHaveBeenCalledWith('/crew/target', expect.anything());
  expect(resolveCrewDashboardDestination).not.toHaveBeenCalled();
});

it('reports a blocked Crew migration without opening the dashboard or hiding retained storage', async () => {
  const open = openSpy();
  vi.mocked(apiClient.get).mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items: [{ ...box, status: 'stopped' }] };
    if (endpoint === '/cloud-desktops/owned') return { ...box, status: 'stopped' };
    if (endpoint === '/cloud-desktops/owned/operations/op') return {
      desktop_id: 'owned', operation_id: 'op', status: 'failed', progress: 'installing_assistant', error_class: 'crew_migration_blocked',
    };
    throw new Error(`Unexpected endpoint: ${endpoint}`);
  });
  renderAction();
  fireEvent.click(screen.getByRole('button', { name: 'Open my EC2 Crew' }));
  await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Crew upgrade blocked: workspace compatibility is not verified; existing data is preserved.'));
  expect(screen.getByText(/Retained storage: workspace_disk/)).toBeInTheDocument();
  expect(open).not.toHaveBeenCalled();
  expect(resolveCrewDashboardDestination).not.toHaveBeenCalled();
});
