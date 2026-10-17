/**
 * useDevBox — Issue #8094. The shared ensure/poll/open-dashboard flow behind both the
 * chat action and the Settings → Dev Box page.
 */
import { beforeEach, expect, it, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { useDevBox, boxState, costSummary, describeFailure } from '@/hooks/useDevBox';
import { apiClient } from '@/services/api';
import { resolveCrewDashboardDestination } from '@/services/crewDashboard';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), request: vi.fn() } }));
vi.mock('@/services/crewDashboard', () => ({ resolveCrewDashboardDestination: vi.fn() }));

const cost = { estimated_cost_usd: '0.10', reconciled_cost_usd: null, total_cost_usd: null, coverage: 'partial_unknown', retained_resources: [] };
const box = { desktop_id: 'owned', name: 'assistant', template: 'approved', profile: 'crew', status: 'running', observed_state: 'running',
  machine_generation: 1, crew_bootstrap: 'image', infrastructure_cost: cost };
const ready = { health: 'ready', lease: { target_kind: 'ec2-instance', target_ref: 'owned', generation: 1 } };
let items: unknown[] = [];
let operation: unknown = { desktop_id: 'owned', operation_id: 'op', status: 'succeeded', progress: 'running' };

beforeEach(() => {
  vi.restoreAllMocks();
  items = [];
  operation = { desktop_id: 'owned', operation_id: 'op', status: 'succeeded', progress: 'running' };
  vi.mocked(apiClient.get).mockReset().mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items };
    if (endpoint === '/cloud-desktops/policy') return { contract_version: 1, admission_allowed: true, reason: null };
    if (endpoint === '/cloud-desktops/crew-template') return { contract_version: 1, template: 'approved' };
    if (endpoint === '/cloud-desktops/owned') return box;
    if (endpoint === '/cloud-desktops/owned/resources') return { contract_version: 1, items: [] };
    if (endpoint === '/cloud-desktops/owned/operations/op') return operation;
    if (endpoint === '/crew/target') return ready;
    throw new Error(`Unexpected endpoint: ${endpoint}`);
  });
  vi.mocked(apiClient.request).mockReset().mockImplementation(async endpoint => {
    items = endpoint.endsWith('/release') ? [] : [box];
    return { desktop_id: 'owned', operation_id: 'op', status: 'pending', progress: 'requested' };
  });
  vi.mocked(resolveCrewDashboardDestination).mockReset().mockResolvedValue('https://crew.example.test/?token=test');
});

it('does not touch the API on mount unless asked to auto-load', async () => {
  const idle = renderHook(() => useDevBox());
  expect(idle.result.current.loading).toBe(false);
  expect(apiClient.get).not.toHaveBeenCalled();
  idle.unmount();
  const loaded = renderHook(() => useDevBox({ autoLoad: true }));
  expect(loaded.result.current.loading).toBe(true);
  await waitFor(() => expect(loaded.result.current.loading).toBe(false));
  expect(loaded.result.current.box).toBeNull();
  expect(loaded.result.current.policy).toEqual({ contract_version: 1, admission_allowed: true, reason: null });
  expect(apiClient.get).toHaveBeenCalledWith('/cloud-desktops/policy', expect.any(AbortSignal));
});

it('provision records the lifecycle in order with ISO timestamps and resolves with the verified box', async () => {
  const { result } = renderHook(() => useDevBox());
  let verified: unknown;
  await act(async () => { verified = await result.current.provision(); });
  expect(verified).toEqual(box);
  const steps = result.current.timeline.map(event => event.step);
  expect(steps).toEqual(['requested', 'launching', 'running', 'installing_crew', 'enroll_host', 'crew_ready']);
  for (const event of result.current.timeline) expect(new Date(event.at).toISOString()).toBe(event.at);
  expect(result.current.timeline[0].detail).toBe('requested');
  expect(result.current.timeline[1].detail).toBe('running');
  expect(result.current.phase).toBeNull();
  expect(result.current.failure).toBeNull();
  await waitFor(() => expect(result.current.box).toEqual(box));
});

it('does not fetch the crew template when a box already exists', async () => {
  items = [{ ...box, status: 'stopped', observed_state: 'stopped' }];
  const { result } = renderHook(() => useDevBox());
  await act(async () => { await result.current.provision(); });
  expect(apiClient.get).not.toHaveBeenCalledWith('/cloud-desktops/crew-template', expect.anything());
  expect(apiClient.request).toHaveBeenCalledWith('/cloud-desktops/ensure', expect.objectContaining({ body: { template: 'approved', profile: 'crew' } }));
});

it('names a failed operation from error_class and progress', async () => {
  operation = { desktop_id: 'owned', operation_id: 'op', status: 'failed', progress: 'installing_assistant', error_class: 'crew_bootstrap_failed' };
  const { result } = renderHook(() => useDevBox());
  await act(async () => { await result.current.provision(); });
  expect(result.current.failure).toEqual({ code: 'desktop_operation_failed', errorClass: 'crew_bootstrap_failed', progress: 'installing_assistant' });
  expect(describeFailure(result.current.failure)).toBe('desktop_operation_failed — crew_bootstrap_failed at step “installing_assistant”');
  expect(result.current.timeline.map(event => event.step)).toEqual(['requested', 'launching']);
  expect(result.current.phase).toBeNull();
});

it('keeps the blocked-migration sentence and surfaces server detail for refusals', () => {
  expect(describeFailure({ code: 'crew_migration_blocked', errorClass: 'crew_migration_blocked', progress: 'installing_assistant' }))
    .toBe('Crew upgrade blocked: workspace compatibility is not verified; existing data is preserved.');
  expect(describeFailure({ code: 'desktop_request_refused', detail: 'EC2 Crew is not permitted' })).toBe('EC2 Crew is not permitted');
  expect(describeFailure({ code: 'crew_target_mismatch' })).toBe('crew_target_mismatch');
  expect(describeFailure(null)).toBeNull();
  expect(costSummary(null)).toBe('Infrastructure cost: not yet observed.');
});

it('refuses to release without a retention choice and never calls the API', async () => {
  items = [box];
  const { result } = renderHook(() => useDevBox({ autoLoad: true }));
  await waitFor(() => expect(result.current.box).toEqual(box));
  await act(async () => { await result.current.act('release'); });
  expect(result.current.failure).toEqual({ code: 'workspace_retention_required' });
  expect(apiClient.request).not.toHaveBeenCalled();
  await act(async () => { await result.current.act('release', 'retain'); });
  expect(apiClient.request).toHaveBeenCalledWith('/cloud-desktops/owned/release', expect.objectContaining({
    method: 'POST', body: { workspace_retention: 'retain' }, headers: { 'Idempotency-Key': expect.any(String) },
  }));
  await waitFor(() => expect(result.current.box).toBeNull());
});

it('sends a fresh idempotency key per action and polls the receipt', async () => {
  items = [box];
  const { result } = renderHook(() => useDevBox({ autoLoad: true }));
  await waitFor(() => expect(result.current.box).toEqual(box));
  await act(async () => { await result.current.act('stop'); });
  await act(async () => { await result.current.act('start'); });
  const used = vi.mocked(apiClient.request).mock.calls.map(([, options]) => (options?.headers as Record<string, string>)['Idempotency-Key']);
  expect(used).toHaveLength(2);
  expect(used[0]).not.toBe(used[1]);
  expect(apiClient.request.mock.calls.map(([endpoint]) => endpoint)).toEqual(['/cloud-desktops/owned/stop', '/cloud-desktops/owned/start']);
  expect(vi.mocked(apiClient.get).mock.calls.filter(([endpoint]) => endpoint === '/cloud-desktops/owned/operations/op')).toHaveLength(2);
});

it('openDashboard resolves the destination first, opens it, and falls back to a visible link when blocked', async () => {
  const open = vi.spyOn(window, 'open').mockReturnValue({} as Window);
  const { result } = renderHook(() => useDevBox());
  let opened: unknown;
  await act(async () => { opened = await result.current.openDashboard('https://crew.example.test/crew/handoff'); });
  expect(opened).toBe('https://crew.example.test/?token=test');
  expect(open).toHaveBeenCalledExactlyOnceWith('https://crew.example.test/?token=test', '_blank', 'noopener,noreferrer');
  expect(result.current.pendingDestination).toBeNull();
  expect(result.current.crewTarget).toBe('ready');

  open.mockReturnValue(null);
  await act(async () => { await result.current.openDashboard('https://crew.example.test/crew/handoff'); });
  expect(result.current.pendingDestination).toBe('https://crew.example.test/?token=test');
  expect(result.current.failure).toEqual({ code: 'popup_blocked' });

  open.mockClear();
  vi.mocked(apiClient.get).mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items: [{ ...box, profile: 'other' }] };
    throw new Error(`Unexpected endpoint: ${endpoint}`);
  });
  await act(async () => { await result.current.openDashboard('https://crew.example.test/crew/handoff'); });
  expect(result.current.failure).toEqual({ code: 'desktop_profile_conflict' });
  expect(result.current.pendingDestination).toBeNull();
  expect(open).not.toHaveBeenCalled();
});

it('names a missing Crew target (host not enrolled) after one check instead of polling, and marks the enrollment step', async () => {
  items = [box];
  vi.mocked(apiClient.get).mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items };
    if (endpoint === '/cloud-desktops/owned') return box;
    if (endpoint === '/cloud-desktops/owned/resources') return { contract_version: 1, items: [] };
    if (endpoint === '/crew/target') throw { status: 404, detail: { error: 'crew_target_missing' } };
    throw new Error(`Unexpected endpoint: ${endpoint}`);
  });
  const { result } = renderHook(() => useDevBox({ autoLoad: true }));
  await waitFor(() => expect(result.current.crewTarget).toBe('crew_target_missing'));
  expect(result.current.enrollmentRequired).toBe(true);
  vi.mocked(apiClient.request).mockResolvedValueOnce({ desktop_id: 'owned', operation_id: null, status: 'succeeded', progress: 'last_observed_running' });
  await act(async () => { await result.current.provision(); });
  expect(result.current.failure).toEqual({ code: 'crew_target_missing' });
  expect(describeFailure(result.current.failure)).toBe('Crew is installed; enroll this host from this browser to start it.');
  expect(result.current.timeline.map(event => event.step)).toEqual(['requested', 'running', 'installing_crew', 'enroll_host']);
  expect(vi.mocked(apiClient.get).mock.calls.filter(([endpoint]) => endpoint === '/crew/target')).toHaveLength(2);

  vi.mocked(apiClient.get).mockImplementation(async endpoint => {
    if (endpoint === '/crew/target') return ready;
    throw new Error(`Unexpected endpoint: ${endpoint}`);
  });
  let state: unknown;
  await act(async () => { state = await result.current.recheckTarget(); });
  expect(state).toBe('ready');
  expect(result.current.crewTarget).toBe('ready');
  expect(result.current.enrollmentRequired).toBe(false);
});

it('names a fenced lease as a state and keeps it out of the enrollment step', async () => {
  items = [box];
  vi.mocked(apiClient.get).mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items };
    if (endpoint === '/cloud-desktops/owned/resources') return { contract_version: 1, items: [] };
    if (endpoint === '/crew/target') throw { status: 409, detail: { error: 'lease_fenced' } };
    throw new Error(`Unexpected endpoint: ${endpoint}`);
  });
  const { result } = renderHook(() => useDevBox({ autoLoad: true }));
  await waitFor(() => expect(result.current.crewTarget).toBe('lease_fenced'));
  expect(result.current.enrollmentRequired).toBe(false);
  expect(result.current.failure).toBeNull();
});

it('boxState settles only on matching status, observed and desired state', () => {
  expect(boxState(null)).toBeNull();
  expect(boxState({ status: 'running', observed_state: 'running', desired_state: 'running' })).toBe('running');
  expect(boxState({ status: 'running', observed_state: 'running' })).toBe('running');
  expect(boxState({ status: 'stopped', observed_state: 'stopped', desired_state: 'stopped' })).toBe('stopped');
  expect(boxState({ status: 'running', observed_state: 'running', desired_state: 'stopped' })).toBe('transitioning');
  expect(boxState({ status: 'stopped', observed_state: 'stopped', desired_state: 'running' })).toBe('transitioning');
  expect(boxState({ status: 'requested', observed_state: 'unknown', desired_state: 'running' })).toBe('transitioning');
  expect(boxState({ status: 'running', observed_state: 'unknown', desired_state: 'running' })).toBe('transitioning');
  expect(boxState({ status: 'failed', observed_state: 'unknown', desired_state: 'running' })).toBe('failed');
  expect(boxState({ status: 'released', observed_state: 'unknown', desired_state: 'released' })).toBe('released');
});

