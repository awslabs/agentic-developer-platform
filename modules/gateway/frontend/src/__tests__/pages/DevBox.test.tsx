/**
 * Settings → Dev Box page — Issue #8094 (AC-01).
 *
 * Every state the page renders, driven through the shared `useDevBox` hook against a
 * mocked `apiClient`. Nothing here ever answers `/ssh-access`: the SSH block must work
 * without it, and the assertions prove no credential-shaped text reaches the DOM.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import DevBoxPage from '@/pages/settings/DevBox';
import { apiClient } from '@/services/api';
import { resolveCrewDashboardDestination } from '@/services/crewDashboard';
import { enrollCrewHost } from '@/services/crewHostEnrollment';
import { MemoryRouter } from 'react-router-dom';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), request: vi.fn() } }));
vi.mock('@/services/crewDashboard', () => ({ resolveCrewDashboardDestination: vi.fn() }));
vi.mock('@/services/crewHostEnrollment', () => ({ enrollCrewHost: vi.fn() }));
vi.mock('@/hooks/useFeatures', () => ({ useFeatures: () => ({ crew_dashboard: true, crew_dashboard_origin: 'https://crew.example.test' }) }));
const hasRole = vi.fn(() => false);
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => ({ hasRole }) }));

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

function renderPage() {
  return render(<MemoryRouter><DevBoxPage /></MemoryRouter>);
}

function keys(): string[] {
  return vi.mocked(apiClient.request).mock.calls.map(([, options]) => (options?.headers as Record<string, string>)['Idempotency-Key']);
}

beforeEach(() => {
  vi.restoreAllMocks();
  hasRole.mockReturnValue(false);
  api.items = [];
  api.operation = { desktop_id: 'owned', operation_id: 'op', status: 'succeeded', progress: 'running' };
  api.policy = { contract_version: 1, admission_allowed: true, reason: null };
  api.target = () => ready;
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
  vi.mocked(resolveCrewDashboardDestination).mockReset().mockResolvedValue('https://crew.example.test/?token=test');
});

describe('provisioning', () => {
  it('provisions a Crew-ready box and shows the lifecycle with timestamps', async () => {
    const view = renderPage();
    const provision = await screen.findByRole('button', { name: 'Provision my Dev Box' });
    fireEvent.click(provision);
    const timeline = await screen.findByRole('list', { name: 'Provisioning timeline' });
    await waitFor(() => expect(within(timeline).getAllByRole('listitem')[5].textContent).toMatch(/^✓ Crew ready — /));
    expect(apiClient.request).toHaveBeenCalledWith('/cloud-desktops/ensure', expect.objectContaining({
      method: 'POST', body: { template: 'approved', profile: 'crew' }, headers: { 'Idempotency-Key': expect.any(String) },
    }));
    const steps = within(timeline).getAllByRole('listitem').map(item => item.textContent);
    expect(steps[0]).toMatch(/^✓ Requested — /);
    expect(steps[1]).toMatch(/^✓ Launching — /);
    expect(steps[2]).toMatch(/^✓ Running — /);
    expect(steps[3]).toMatch(/^✓ Installing Crew \(user-data bootstrap\) — .*\(user-data bootstrap\)/);
    expect(steps[4]).toMatch(/^✓ Enroll this host — /);
    expect(steps[5]).toMatch(/^✓ Crew ready — /);
    expect(view.container.querySelectorAll('time[datetime]').length).toBeGreaterThanOrEqual(6);
    for (const time of Array.from(timeline.querySelectorAll('time[datetime]'))) {
      expect(Number.isNaN(Date.parse(time.getAttribute('datetime') ?? ''))).toBe(false);
    }
    await waitFor(() => expect(screen.getByRole('button', { name: 'Open dashboard' })).toBeInTheDocument());
    expect(screen.getByText(/Lease ends in 1 h 5\d min/)).toBeInTheDocument();
    expect(screen.getByText(/workspace_disk 30 GB — retained.*encrypted; generation 2/)).toBeInTheDocument();
    expect(screen.getByText(/Estimated usage: \$1.25/)).toBeInTheDocument();
    expect(screen.queryByText('Provision my Dev Box')).not.toBeInTheDocument();
  });

  it('names a bootstrap failure from the operation error_class and progress without raw JSON', async () => {
    api.operation = { desktop_id: 'owned', operation_id: 'op', status: 'failed', progress: 'installing_assistant', error_class: 'crew_bootstrap_failed' };
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Provision my Dev Box' }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('desktop_operation_failed — crew_bootstrap_failed at step “installing_assistant”');
    expect(alert.textContent).not.toMatch(/[{}"]/);
    expect(apiClient.get).not.toHaveBeenCalledWith('/crew/target', expect.anything());
    expect(screen.queryByRole('button', { name: 'Open dashboard' })).not.toBeInTheDocument();
  });

  it('shows the server refusal when EC2 Crew is not permitted', async () => {
    vi.mocked(apiClient.get).mockImplementation(async endpoint => {
      if (endpoint === '/cloud-desktops') return { contract_version: 1, items: [] };
      if (endpoint === '/cloud-desktops/policy') return api.policy;
      if (endpoint === '/cloud-desktops/crew-template') throw { status: 403, detail: 'EC2 Crew is not permitted' };
      throw new Error(`Unexpected endpoint: ${endpoint}`);
    });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Provision my Dev Box' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('EC2 Crew is not permitted');
    expect(apiClient.request).not.toHaveBeenCalled();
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

describe('ready state', () => {
  beforeEach(() => { api.items = [running]; });

  it('opens the dashboard only after the destination is resolved, through the shared ensure flow', async () => {
    const open = vi.spyOn(window, 'open').mockReturnValue({} as Window);
    renderPage();
    const button = await screen.findByRole('button', { name: 'Open dashboard' });
    await waitFor(() => expect(button).toBeEnabled());
    expect(screen.getByTestId('crew-target')).toHaveTextContent('ready — Crew is ready on this host.');
    fireEvent.click(button);
    await waitFor(() => expect(open).toHaveBeenCalledExactlyOnceWith('https://crew.example.test/?token=test', '_blank', 'noopener,noreferrer'));
    expect(resolveCrewDashboardDestination).toHaveBeenCalledWith('https://crew.example.test/crew/handoff');
    expect(apiClient.get).toHaveBeenCalledWith('/crew/target', expect.any(AbortSignal));
    expect(screen.queryByRole('link', { name: 'Open in new tab' })).not.toBeInTheDocument();
  });

  it('shows an "Open in new tab" link instead of a blank tab when the pop-up is blocked', async () => {
    vi.spyOn(window, 'open').mockReturnValue(null);
    renderPage();
    const button = await screen.findByRole('button', { name: 'Open dashboard' });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    const link = await screen.findByRole('link', { name: 'Open in new tab' });
    expect(link).toHaveAttribute('href', 'https://crew.example.test/?token=test');
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    expect(screen.getByText(/The browser blocked the new tab/)).toBeInTheDocument();
  });

  it('shows the enrollment step and keeps Open dashboard disabled while the host is not enrolled', async () => {
    api.target = notEnrolled;
    const open = vi.spyOn(window, 'open');
    renderPage();
    const step = await screen.findByRole('region', { name: 'Enroll this host' });
    expect(within(step).getByTestId('enrollment-state')).toHaveTextContent('Crew is installed; enroll this host from this browser to start it.');
    const button = screen.getByRole('button', { name: 'Open dashboard' });
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute('title', 'Crew is installed; enroll this host from this browser to start it.');
    expect(screen.getByText('Crew is installed; enroll this host from this browser to start it.', { selector: '#open-dashboard-reason' })).toBeInTheDocument();
    expect(screen.getByTestId('crew-target')).toHaveTextContent('crew_target_missing');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(open).not.toHaveBeenCalled();
    expect(vi.mocked(apiClient.get).mock.calls.filter(([endpoint]) => endpoint === '/crew/target')).toHaveLength(1);

    // Enrolling from this page re-checks the target; once it resolves, the dashboard opens.
    api.target = () => ready;
    fireEvent.click(within(step).getByRole('button', { name: 'Enroll my Crew box' }));
    await waitFor(() => expect(enrollCrewHost).toHaveBeenCalledWith('owned', expect.any(AbortSignal)));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Open dashboard' })).toBeEnabled());
    expect(screen.queryByRole('region', { name: 'Enroll this host' })).not.toBeInTheDocument();
    expect(screen.getByRole('list', { name: 'Provisioning timeline' })).toHaveTextContent(/✓ Enroll this host — .*✓ Crew ready — /);
  });

  it('names a fenced lease as a state, not an error, and shows the bootstrap receipt when the read carries it', async () => {
    api.target = fenced;
    api.items = [{ ...running, crew_bootstrap_receipt: { status: 'ok', profile_revision: 'crew-20261017-abc123def456' } }];
    renderPage();
    expect(await screen.findByTestId('lease-fenced')).toHaveTextContent('Host enrolled; the controller has not verified Crew on this host yet (lease fenced).');
    expect(screen.getByRole('button', { name: 'Open dashboard' })).toBeDisabled();
    expect(screen.queryByRole('region', { name: 'Enroll this host' })).not.toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByTestId('bootstrap-receipt')).toHaveTextContent('ok (profile crew-20261017-abc123def456)');
  });

  it('shows the SSH alias and CLI steps and never fetches or renders a credential', async () => {
    const view = renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Connect via SSH' }));
    expect(screen.getByTestId('ssh-alias')).toHaveTextContent('adp-devbox-assistant');
    expect(screen.getByTestId('ssh-setup')).toHaveTextContent('adp update adp devbox ssh-config assistant adp devbox ssh assistant');
    expect(screen.getByText(/AWS CLI v2 and the Session Manager plugin/)).toBeInTheDocument();
    expect(screen.getByText(/Remote - SSH/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Copy SSH setup commands' })).toBeInTheDocument();
    const calls = [...vi.mocked(apiClient.get).mock.calls, ...vi.mocked(apiClient.request).mock.calls].map(([endpoint]) => endpoint);
    expect(calls.some(endpoint => endpoint.includes('ssh-access'))).toBe(false);
    expect(view.container.textContent).not.toMatch(/AKIA|ASIA[A-Z0-9]{12}|SessionToken|SecretAccessKey|aws_secret_access_key|AWS_SESSION_TOKEN|--profile/);
    expect(view.container.textContent).toContain('do not run aws configure');
  });

  it('stops with an idempotency key, then offers start and replace with fresh keys', async () => {
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Stop' }));
    await waitFor(() => expect(apiClient.request).toHaveBeenCalledWith('/cloud-desktops/owned/stop', expect.objectContaining({
      method: 'POST', body: undefined, headers: { 'Idempotency-Key': expect.any(String) },
    })));
    expect(apiClient.get).toHaveBeenCalledWith('/cloud-desktops/owned/operations/op', expect.any(AbortSignal));
    const start = await screen.findByRole('button', { name: 'Start' });
    expect(screen.queryByRole('button', { name: 'Stop' })).not.toBeInTheDocument();
    fireEvent.click(start);
    await waitFor(() => expect(apiClient.request).toHaveBeenCalledWith('/cloud-desktops/owned/start', expect.objectContaining({ method: 'POST' })));
    await screen.findByRole('button', { name: 'Stop' });
    api.items = [stopped];
    fireEvent.click(screen.getByRole('button', { name: 'Stop' }));
    await screen.findByRole('button', { name: 'Start' }); // stopped: Replace is now enabled (while running it is visible but disabled)
    fireEvent.click(screen.getByRole('button', { name: 'Replace' }));
    await waitFor(() => expect(apiClient.request).toHaveBeenCalledWith('/cloud-desktops/owned/replace', expect.objectContaining({ method: 'POST' })));
    const used = keys();
    expect(used).toHaveLength(4);
    expect(new Set(used).size).toBe(4);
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
    await screen.findByRole('button', { name: 'Provision my Dev Box' });
  });

  it('shows the read-only release values only to admins', async () => {
    const member = renderPage();
    await screen.findByRole('button', { name: 'Open dashboard' });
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
    ['running', running, ['Connect via SSH', 'Open dashboard', 'Release', 'Replace', 'Stop'], ['Connect via SSH', 'Open dashboard', 'Release', 'Stop']],
    ['stopped', stopped, ['Release', 'Replace', 'Start'], ['Release', 'Replace', 'Start']],
    ['requested (launching)', { ...running, status: 'requested', observed_state: 'unknown', desired_state: 'running' }, ['Refresh'], ['Refresh']],
    ['replacing (requested, generation advanced)', { ...running, status: 'requested', observed_state: 'unknown', desired_state: 'running', machine_generation: 12 }, ['Refresh'], ['Refresh']],
    ['start admitted but not yet observed', { ...running, status: 'stopped', observed_state: 'stopped', desired_state: 'running' }, ['Refresh'], ['Refresh']],
    ['stop admitted but not yet observed', { ...running, status: 'running', observed_state: 'running', desired_state: 'stopped' }, ['Refresh'], ['Refresh']],
    ['failed', { ...running, status: 'failed', observed_state: 'unknown', desired_state: 'running' }, ['Release'], ['Release']],
  ] as const)('%s', async (_label, box, expectedButtons, expectedEnabled) => {
    api.items = [box];
    renderPage();
    await screen.findByRole('region', { name: 'Dev Box actions' });
    await waitFor(() => expect(names()).toEqual([...expectedButtons].sort()));
    await waitFor(() => expect(enabled()).toEqual([...expectedEnabled].sort()));
    expect(screen.queryByRole('button', { name: 'Provision my Dev Box' })).not.toBeInTheDocument();
    if (box.status === 'running') expect(screen.queryByRole('button', { name: 'Start' })).not.toBeInTheDocument();
    if (box.status === 'requested') expect(screen.getByTestId('transitioning')).toHaveTextContent('requested, observed unknown, wanted running');
  });

  it('released: the box is gone, so the only call to action is Provision', async () => {
    api.items = [{ ...running, status: 'released', observed_state: 'unknown', desired_state: 'released' }];
    renderPage();
    const provision = await screen.findByRole('button', { name: 'Provision my Dev Box' });
    expect(screen.getAllByRole('button')).toEqual([provision]);
    expect(screen.queryByRole('region', { name: 'Dev Box actions' })).not.toBeInTheDocument();
  });

  it('running: no POST other than stop, replace or release can be triggered from the page', async () => {
    api.items = [running];
    vi.mocked(apiClient.request).mockImplementation(async endpoint => ({ contract_version: 1, desktop_id: 'owned', operation_id: 'op', status: 'pending', progress: endpoint }));
    renderPage();
    await screen.findByRole('region', { name: 'Dev Box actions' });
    await waitFor(() => expect(screen.getByRole('button', { name: 'Open dashboard' })).toBeEnabled());
    // Replace is visible but disabled; Start is absent. Click everything that is not disabled except the ones that open a tab/panel.
    for (const label of ['Replace', 'Stop', 'Connect via SSH', 'Release']) {
      const button = screen.getByRole('button', { name: label });
      if (!button.hasAttribute('disabled')) fireEvent.click(button);
      if (label === 'Stop') { await waitFor(() => expect(apiClient.request).toHaveBeenCalled()); api.items = [running]; await screen.findByRole('button', { name: 'Stop' }); }
    }
    expect(screen.queryByRole('button', { name: 'Start' })).not.toBeInTheDocument();
    const dialog = screen.getByRole('dialog');
    fireEvent.click(within(dialog).getByRole('radio', { name: /Retain the workspace/ }));
    fireEvent.click(within(dialog).getByRole('button', { name: 'Release' }));
    await waitFor(() => expect(apiClient.request).toHaveBeenCalledTimes(2));
    const posted = vi.mocked(apiClient.request).mock.calls.map(([endpoint]) => endpoint.split('/').pop());
    expect(posted).toEqual(['stop', 'release']);
    for (const action of posted) expect(['stop', 'replace', 'release']).toContain(action);
    expect(posted).not.toContain('start');
  });
});

