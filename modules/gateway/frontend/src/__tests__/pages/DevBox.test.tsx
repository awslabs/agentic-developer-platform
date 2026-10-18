/**
 * Settings → Dev Box page — Issues #8094 / #8109 / #8140 (AC-01).
 *
 * One primary action, "Open my Dev Box", drives everything through the shared `useDevBox`
 * hook against a mocked `apiClient`. Enrollment is automatic (mocked `enrollCrewHost`) and
 * nothing here ever answers `/ssh-access`: the SSH block must work without it, and the
 * assertions prove no credential-shaped text reaches the DOM.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import DevBoxPage from '@/pages/settings/DevBox';
import { apiClient } from '@/services/api';
import { resolveCrewDashboardDestination } from '@/services/crewDashboard';
import { enrollCrewHost } from '@/services/crewHostEnrollment';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), request: vi.fn() } }));
vi.mock('@/services/crewDashboard', () => ({ resolveCrewDashboardDestination: vi.fn() }));
vi.mock('@/services/crewHostEnrollment', () => ({ enrollCrewHost: vi.fn() }));
vi.mock('@/hooks/useFeatures', () => ({ useFeatures: () => ({ crew_dashboard: true, crew_dashboard_origin: 'https://crew.example.test' }) }));
const hasRole = vi.fn(() => false);
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => ({ hasRole }) }));

const DESTINATION = 'https://crew.example.test/?token=test';
const cost = { estimated_cost_usd: '1.25', reconciled_cost_usd: null, total_cost_usd: null, coverage: 'partial_unknown',
  retained_resources: [{ kind: 'workspace_disk', size_gb: 30 }] };
const running = { desktop_id: 'owned', name: 'assistant', template: 'approved', template_revision: 3, profile: 'crew', status: 'running',
  observed_state: 'running', desired_state: 'running', machine_generation: 2, crew_bootstrap: 'user-data',
  lease_expires_at: new Date(Date.now() + 2 * 3_600_000).toISOString(), infrastructure_cost: cost };
const stopped = { ...running, status: 'stopped', observed_state: 'stopped', desired_state: 'stopped' };
const ready = { health: 'ready', lease: { target_kind: 'ec2-instance', target_ref: 'owned', generation: 2 } };
const resources = { contract_version: 1, items: [{ resource_id: 'r1', resource_kind: 'workspace_disk', provider_resource_id: 'vol-1',
  machine_generation: 2, retention_state: 'retained', deletion_state: null, encrypted: true, size_gb: 30 }] };

type Api = { items: unknown[]; operation: unknown; policy: unknown; target: () => unknown };
const api: Api = { items: [], operation: null, policy: { contract_version: 1, admission_allowed: true, reason: null }, target: () => ready };
const notEnrolled = () => { throw { status: 404, detail: { error: 'crew_target_missing' } }; };
const fenced = () => { throw { status: 409, detail: { error: 'lease_fenced' } }; };
/** 404 until enrollCrewHost has been called, then ready — the controller's view after a sealed enrollment. */
const untilEnrolled = () => (vi.mocked(enrollCrewHost).mock.calls.length ? ready : notEnrolled());

const renderPage = () => render(<DevBoxPage />);
const primary = () => screen.getByRole('button', { name: /my Dev Box$/ });
const keys = () => vi.mocked(apiClient.request).mock.calls.map(([, options]) => (options?.headers as Record<string, string>)['Idempotency-Key']);
const posted = () => vi.mocked(apiClient.request).mock.calls.map(([endpoint]) => endpoint.split('/').pop());

beforeEach(() => {
  vi.restoreAllMocks();
  hasRole.mockReturnValue(false);
  api.items = [];
  api.operation = { desktop_id: 'owned', operation_id: 'op', status: 'succeeded', progress: 'running' };
  api.policy = { contract_version: 1, admission_allowed: true, reason: null };
  api.target = () => ready;
  vi.spyOn(window, 'open').mockReturnValue({} as Window);
  vi.mocked(enrollCrewHost).mockReset().mockResolvedValue(undefined);
  vi.mocked(apiClient.get).mockReset().mockImplementation(async endpoint => {
    if (endpoint === '/cloud-desktops') return { contract_version: 1, items: api.items };
    if (endpoint === '/cloud-desktops/policy') return api.policy;
    if (endpoint === '/cloud-desktops/crew-template') return { contract_version: 1, template: 'approved' };
    if (endpoint === '/cloud-desktops/owned') return api.items[0] ?? running;
    if (endpoint === '/cloud-desktops/owned/resources') return resources;
    if (endpoint === '/cloud-desktops/owned/operations/op') return api.operation;
    if (endpoint === '/crew/target') return api.target();
    throw new Error(`Unexpected endpoint: ${endpoint}`);
  });
  vi.mocked(apiClient.request).mockReset().mockImplementation(async (endpoint, options) => {
    if (endpoint === '/cloud-desktops/ensure') {
      api.items = [running];
      return { contract_version: 1, desktop_id: 'owned', operation_id: 'op', status: 'pending', progress: 'requested' };
    }
    const action = endpoint.split('/').pop();
    if (action === 'stop') api.items = [stopped];
    if (action === 'start' || action === 'replace') api.items = [running];
    if (action === 'release') api.items = [];
    return { contract_version: 1, desktop_id: 'owned', operation_id: 'op', status: 'pending', progress: `${action}:${JSON.stringify(options?.body ?? null)}` };
  });
  vi.mocked(resolveCrewDashboardDestination).mockReset().mockResolvedValue(DESTINATION);
});

describe('the one primary action', () => {
  it('no box: "Provision and open" provisions, enrolls the host, waits for Crew and opens, with the lifecycle timestamped', async () => {
    api.target = untilEnrolled;
    const view = renderPage();
    const button = await screen.findByRole('button', { name: 'Provision and open my Dev Box' });
    expect(screen.getAllByRole('button')).toEqual([button]);
    fireEvent.click(button);
    await waitFor(() => expect(window.open).toHaveBeenCalledExactlyOnceWith(DESTINATION, '_blank', 'noopener,noreferrer'), { timeout: 5000 });
    expect(apiClient.request).toHaveBeenCalledWith('/cloud-desktops/ensure', expect.objectContaining({
      method: 'POST', body: { template: 'approved', profile: 'crew' }, headers: { 'Idempotency-Key': expect.any(String) },
    }));
    expect(enrollCrewHost).toHaveBeenCalledExactlyOnceWith('owned', expect.any(AbortSignal));
    const timeline = screen.getByRole('list', { name: 'Provisioning timeline' });
    const steps = within(timeline).getAllByRole('listitem').map(item => item.textContent);
    expect(steps).toHaveLength(7);
    expect(steps[0]).toMatch(/^✓ Requested — /);
    expect(steps[1]).toMatch(/^✓ Launching — /);
    expect(steps[2]).toMatch(/^✓ Running — /);
    expect(steps[3]).toMatch(/^✓ Installing Crew \(user-data bootstrap\) — /);
    expect(steps[4]).toMatch(/^✓ Enrolling this host — /);
    expect(steps[5]).toMatch(/^✓ Starting Crew — /);
    expect(steps[6]).toMatch(/^✓ Crew ready — /);
    for (const time of Array.from(timeline.querySelectorAll('time[datetime]'))) {
      expect(Number.isNaN(Date.parse(time.getAttribute('datetime') ?? ''))).toBe(false);
    }
    expect(view.container.querySelectorAll('time[datetime]').length).toBeGreaterThanOrEqual(7);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Open my Dev Box' })).toBeEnabled());
    expect(screen.getByText(/Lease ends in 1 h 5\d min/)).toBeInTheDocument();
    expect(screen.getByText(/workspace_disk 30 GB — retained.*encrypted; generation 2/)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('stopped box: "Start and open" starts, enrolls, waits and opens in one click with the exact call sequence', async () => {
    api.items = [stopped];
    api.target = untilEnrolled;
    const sequence: string[] = [];
    vi.mocked(apiClient.get).getMockImplementation();
    const getImpl = vi.mocked(apiClient.get).getMockImplementation()!;
    vi.mocked(apiClient.get).mockImplementation(async (endpoint, signal) => { if (endpoint !== '/cloud-desktops/owned/resources') sequence.push(`GET ${endpoint}`); return getImpl(endpoint, signal); });
    const requestImpl = vi.mocked(apiClient.request).getMockImplementation()!;
    vi.mocked(apiClient.request).mockImplementation(async (endpoint, options) => { sequence.push(`POST ${endpoint}`); return requestImpl(endpoint, options); });
    vi.mocked(enrollCrewHost).mockImplementation(async id => { sequence.push(`ENROLL ${id}`); });
    vi.mocked(resolveCrewDashboardDestination).mockImplementation(async () => { sequence.push('RESOLVE'); return DESTINATION; });
    vi.mocked(window.open).mockImplementation(() => { sequence.push('OPEN'); return {} as Window; });

    renderPage();
    const button = await screen.findByRole('button', { name: 'Start and open my Dev Box' });
    sequence.length = 0;
    fireEvent.click(button);
    await waitFor(() => expect(sequence).toContain('OPEN'), { timeout: 5000 });
    expect(sequence.slice(0, 11)).toEqual([
      'GET /cloud-desktops',
      'POST /cloud-desktops/ensure',
      'GET /cloud-desktops/owned/operations/op',
      'GET /cloud-desktops/owned',
      'GET /crew/target',
      'ENROLL owned',
      'GET /cloud-desktops/owned',
      'GET /crew/target',
      'GET /cloud-desktops/owned',
      'RESOLVE',
      'OPEN',
    ]);
    expect(posted()).toEqual(['ensure']);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Open my Dev Box' })).toBeInTheDocument());
    expect(screen.queryByRole('button', { name: 'Start' })).not.toBeInTheDocument();
  });

  it('running and already enrolled: "Open" opens directly without enrolling', async () => {
    api.items = [running];
    renderPage();
    const button = await screen.findByRole('button', { name: 'Open my Dev Box' });
    expect(screen.getByText('Crew is ready on this host.', { selector: '#open-my-dev-box-reason' })).toBeInTheDocument();
    fireEvent.click(button);
    await waitFor(() => expect(window.open).toHaveBeenCalledExactlyOnceWith(DESTINATION, '_blank', 'noopener,noreferrer'));
    expect(enrollCrewHost).not.toHaveBeenCalled();
    expect(resolveCrewDashboardDestination).toHaveBeenCalledWith('https://crew.example.test/crew/handoff');
    expect(posted()).toEqual(['ensure']);
  });

  it('running but not enrolled: the page says enrollment is automatic and never offers a separate enrollment click', async () => {
    api.items = [running];
    api.target = notEnrolled;
    renderPage();
    await screen.findByRole('button', { name: 'Open my Dev Box' });
    await waitFor(() => expect(screen.getByTestId('crew-target')).toHaveTextContent('crew_target_missing'));
    expect(screen.getByText('Crew is installed; opening the box enrolls this host automatically.', { selector: '#open-my-dev-box-reason' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Enroll/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Open dashboard' })).not.toBeInTheDocument();
    expect(enrollCrewHost).not.toHaveBeenCalled();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('pending enrollment is awaited, not re-submitted', async () => {
    api.items = [running];
    let targetCalls = 0;
    api.target = () => { targetCalls += 1; return targetCalls < 3 ? notEnrolled() : ready; };
    vi.mocked(enrollCrewHost).mockRejectedValueOnce({ status: 409, detail: 'A host enrollment is pending' });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Open my Dev Box' }));
    await waitFor(() => expect(window.open).toHaveBeenCalledOnce(), { timeout: 5000 });
    expect(enrollCrewHost).toHaveBeenCalledOnce();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByRole('list', { name: 'Provisioning timeline' })).toHaveTextContent(/✓ Starting Crew — .*\(enrollment already pending\)/);
  });

  it('enrollment refusal is named and stops the flow with a Retry', async () => {
    api.items = [running];
    api.target = notEnrolled;
    vi.mocked(enrollCrewHost).mockRejectedValueOnce({ status: 409, detail: 'Host enrollment requires a new public key' });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Open my Dev Box' }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Host enrollment refused: Host enrollment requires a new public key');
    expect(alert.textContent).not.toMatch(/[{}"]/);
    expect(within(alert).getByRole('button', { name: 'Retry' })).toBeInTheDocument();
    expect(window.open).not.toHaveBeenCalled();
    expect(resolveCrewDashboardDestination).not.toHaveBeenCalled();
    expect(enrollCrewHost).toHaveBeenCalledOnce();
  });

  it('names a bootstrap failure from the operation error_class and progress without raw JSON', async () => {
    api.operation = { desktop_id: 'owned', operation_id: 'op', status: 'failed', progress: 'installing_assistant', error_class: 'crew_bootstrap_failed' };
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Provision and open my Dev Box' }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('desktop_operation_failed — crew_bootstrap_failed at step “installing_assistant”');
    expect(alert.textContent).not.toMatch(/[{}"]/);
    expect(enrollCrewHost).not.toHaveBeenCalled();
    expect(window.open).not.toHaveBeenCalled();
    expect(resolveCrewDashboardDestination).not.toHaveBeenCalled();
  });

  it('shows the server refusal when EC2 Crew is not permitted', async () => {
    vi.mocked(apiClient.get).mockImplementation(async endpoint => {
      if (endpoint === '/cloud-desktops') return { contract_version: 1, items: [] };
      if (endpoint === '/cloud-desktops/policy') return api.policy;
      if (endpoint === '/cloud-desktops/crew-template') throw { status: 403, detail: 'EC2 Crew is not permitted' };
      throw new Error(`Unexpected endpoint: ${endpoint}`);
    });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Provision and open my Dev Box' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('EC2 Crew is not permitted');
    expect(apiClient.request).not.toHaveBeenCalled();
  });

  it('shows an "Open in new tab" link instead of a blank tab when the pop-up is blocked', async () => {
    api.items = [running];
    vi.mocked(window.open).mockReturnValue(null);
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Open my Dev Box' }));
    const link = await screen.findByRole('link', { name: 'Open in new tab' });
    expect(link).toHaveAttribute('href', DESTINATION);
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    expect(screen.getByText(/The browser blocked the new tab/)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('a second click while a run is in flight does nothing (idempotent)', async () => {
    api.items = [running];
    let release!: () => void;
    api.target = () => new Promise(resolve => { release = () => resolve(ready); });
    renderPage();
    // autoLoad's refresh asks /crew/target; let it finish so the page settles first.
    await waitFor(() => expect(release).toBeTypeOf('function'));
    release();
    const button = await screen.findByRole('button', { name: 'Open my Dev Box' });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await waitFor(() => expect(button).toBeDisabled());
    fireEvent.click(button);
    fireEvent.click(button);
    await waitFor(() => expect(apiClient.request).toHaveBeenCalledTimes(1));
    release();
    await waitFor(() => expect(window.open).toHaveBeenCalledOnce());
    expect(posted()).toEqual(['ensure']);
  });
});

describe('policy denied', () => {
  it('renders the policy reason and nothing clickable', async () => {
    api.policy = { contract_version: 1, admission_allowed: false, reason: 'Dev Box policy is disabled or incomplete' };
    renderPage();
    expect(await screen.findByTestId('policy-denied')).toHaveTextContent('Dev Box policy is disabled or incomplete');
    expect(screen.queryAllByRole('button')).toHaveLength(0);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(apiClient.request).not.toHaveBeenCalled();
  });
});

describe('secondary controls', () => {
  beforeEach(() => { api.items = [running]; });

  it('shows the SSH alias and CLI steps and never fetches or renders a credential', async () => {
    const view = renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Connect via SSH' }));
    expect(screen.getByTestId('ssh-alias')).toHaveTextContent('adp-devbox-assistant');
    expect(screen.getByTestId('ssh-setup')).toHaveTextContent('adp update adp devbox ssh-config assistant adp devbox ssh assistant');
    expect(screen.getByText(/AWS CLI v2 and the Session Manager plugin/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Copy SSH setup commands' })).toBeInTheDocument();
    const calls = [...vi.mocked(apiClient.get).mock.calls, ...vi.mocked(apiClient.request).mock.calls].map(([endpoint]) => endpoint);
    expect(calls.some(endpoint => endpoint.includes('ssh-access'))).toBe(false);
    expect(view.container.textContent).not.toMatch(/AKIA|ASIA[A-Z0-9]{12}|SessionToken|SecretAccessKey|aws_secret_access_key|AWS_SESSION_TOKEN|--profile/);
  });

  it('stops with an idempotency key; a stopped box then offers "Start and open" and Replace, each with fresh keys', async () => {
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Stop' }));
    await waitFor(() => expect(apiClient.request).toHaveBeenCalledWith('/cloud-desktops/owned/stop', expect.objectContaining({
      method: 'POST', body: undefined, headers: { 'Idempotency-Key': expect.any(String) },
    })));
    await screen.findByRole('button', { name: 'Start and open my Dev Box' });
    expect(screen.queryByRole('button', { name: 'Stop' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Start' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Replace' }));
    await waitFor(() => expect(apiClient.request).toHaveBeenCalledWith('/cloud-desktops/owned/replace', expect.objectContaining({ method: 'POST' })));
    const used = keys();
    expect(used).toHaveLength(2);
    expect(new Set(used).size).toBe(2);
    for (const key of used) expect(key).toMatch(/^[0-9a-f-]{36}$/);
  });

  it('requires an explicit retain or delete choice before releasing', async () => {
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Release' }));
    const dialog = screen.getByRole('dialog');
    const confirm = within(dialog).getByRole('button', { name: 'Release' });
    expect(confirm).toBeDisabled();
    fireEvent.click(within(dialog).getByRole('radio', { name: /Delete the workspace/ }));
    expect(confirm).toBeEnabled();
    fireEvent.click(confirm);
    await waitFor(() => expect(apiClient.request).toHaveBeenCalledWith('/cloud-desktops/owned/release', expect.objectContaining({
      method: 'POST', body: { workspace_retention: 'delete' }, headers: { 'Idempotency-Key': expect.any(String) },
    })));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    await screen.findByRole('button', { name: 'Provision and open my Dev Box' });
  });

  it('names a fenced lease as a state, not an error, and shows the bootstrap receipt when the read carries it', async () => {
    api.target = fenced;
    api.items = [{ ...running, crew_bootstrap_receipt: { status: 'ok', profile_revision: 'crew-20261017-abc123def456' } }];
    renderPage();
    await screen.findByRole('button', { name: 'Open my Dev Box' });
    await waitFor(() => expect(screen.getByTestId('crew-target')).toHaveTextContent('lease_fenced'));
    expect(screen.getByText(/Host enrolled; the controller has not verified Crew on this host yet/, { selector: '#open-my-dev-box-reason' })).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByTestId('bootstrap-receipt')).toHaveTextContent('ok (profile crew-20261017-abc123def456)');
  });

  it('shows the read-only release values only to admins', async () => {
    const member = renderPage();
    await screen.findByRole('button', { name: 'Open my Dev Box' });
    expect(screen.queryByRole('region', { name: 'Release values' })).not.toBeInTheDocument();
    member.unmount();
    hasRole.mockReturnValue(true);
    renderPage();
    const panel = await screen.findByRole('region', { name: 'Release values' });
    expect(panel).toHaveTextContent(/Crew bootstrap mode\s*user-data/);
    expect(panel).toHaveTextContent(/Template\s*approved \(revision 3\)/);
  });
});

describe('action matrix — buttons derive from status + observed_state', () => {
  const names = () => screen.getAllByRole('button').map(button => button.textContent?.trim()).sort();
  const enabled = () => screen.getAllByRole('button').filter(button => !button.hasAttribute('disabled')).map(button => button.textContent?.trim()).sort();

  it.each([
    ['running', running, ['Connect via SSH', 'Open my Dev Box', 'Release', 'Replace', 'Stop'], ['Connect via SSH', 'Open my Dev Box', 'Release', 'Stop']],
    ['stopped', stopped, ['Release', 'Replace', 'Start and open my Dev Box'], ['Release', 'Replace', 'Start and open my Dev Box']],
    ['requested (launching)', { ...running, status: 'requested', observed_state: 'unknown', desired_state: 'running' }, ['Open my Dev Box', 'Refresh'], ['Open my Dev Box', 'Refresh']],
    ['replacing (requested, generation advanced)', { ...running, status: 'requested', observed_state: 'unknown', desired_state: 'running', machine_generation: 12 }, ['Open my Dev Box', 'Refresh'], ['Open my Dev Box', 'Refresh']],
    ['start admitted but not yet observed', { ...running, status: 'stopped', observed_state: 'stopped', desired_state: 'running' }, ['Open my Dev Box', 'Refresh'], ['Open my Dev Box', 'Refresh']],
    ['stop admitted but not yet observed', { ...running, status: 'running', observed_state: 'running', desired_state: 'stopped' }, ['Open my Dev Box', 'Refresh'], ['Open my Dev Box', 'Refresh']],
    ['failed', { ...running, status: 'failed', observed_state: 'unknown', desired_state: 'running' }, ['Release'], ['Release']],
  ] as const)('%s', async (_label, box, expectedButtons, expectedEnabled) => {
    api.items = [box];
    renderPage();
    await screen.findByRole('region', { name: 'Dev Box actions' });
    await waitFor(() => expect(names()).toEqual([...expectedButtons].sort()));
    await waitFor(() => expect(enabled()).toEqual([...expectedEnabled].sort()));
    expect(screen.queryByRole('button', { name: 'Start' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Open dashboard' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Enroll/ })).not.toBeInTheDocument();
    if (box.status === 'requested') expect(screen.getByTestId('transitioning')).toHaveTextContent('requested, observed unknown, wanted running');
  });

  it('released: the box is gone, so the only call to action is "Provision and open"', async () => {
    api.items = [{ ...running, status: 'released', observed_state: 'unknown', desired_state: 'released' }];
    renderPage();
    const provision = await screen.findByRole('button', { name: 'Provision and open my Dev Box' });
    expect(screen.getAllByRole('button')).toEqual([provision]);
  });

  it('running: no POST other than ensure, stop, replace or release can be triggered from the page', async () => {
    api.items = [running];
    // Keep the fixture running whatever is posted, so every running-state control stays reachable.
    vi.mocked(apiClient.request).mockImplementation(async endpoint => ({ contract_version: 1, desktop_id: 'owned', operation_id: 'op', status: 'pending', progress: endpoint }));
    renderPage();
    await screen.findByRole('region', { name: 'Dev Box actions' });
    await waitFor(() => expect(primary()).toBeEnabled());
    for (const label of ['Replace', 'Stop']) {
      const button = screen.getByRole('button', { name: label });
      if (!button.hasAttribute('disabled')) fireEvent.click(button);
      if (label === 'Stop') { await waitFor(() => expect(apiClient.request).toHaveBeenCalled()); await screen.findByRole('button', { name: 'Stop' }); }
    }
    fireEvent.click(screen.getByRole('button', { name: 'Release' }));
    const dialog = screen.getByRole('dialog');
    fireEvent.click(within(dialog).getByRole('radio', { name: /Retain the workspace/ }));
    fireEvent.click(within(dialog).getByRole('button', { name: 'Release' }));
    await waitFor(() => expect(apiClient.request).toHaveBeenCalledTimes(2));
    expect(posted()).toEqual(['stop', 'release']);
    expect(posted()).not.toContain('start');
  });
});
