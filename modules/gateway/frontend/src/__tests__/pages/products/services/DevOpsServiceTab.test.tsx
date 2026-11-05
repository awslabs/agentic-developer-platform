import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import DevOpsServiceTab from '@/pages/products/services/DevOpsServiceTab';
import { getDevOpsConfiguration, getDevOpsOptions, listDevOpsBindings, listDevOpsRuns, listDevOpsResults, saveDevOpsConfiguration } from '@/services/l5Services';

vi.mock('@/services/l5Services', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/services/l5Services')>(),
  getDevOpsConfiguration: vi.fn(), getDevOpsOptions: vi.fn(), saveDevOpsConfiguration: vi.fn(), listDevOpsBindings: vi.fn(), listDevOpsRuns: vi.fn(), listDevOpsResults: vi.fn(),
}));

const reference = (projectId: string, recordType = 'connection') => ({
  tenant_id: 'tenant-one', project_id: projectId, source_connection_id: 'connection-one', record_type: recordType,
  record_id: recordType === 'product' ? 'product-one' : 'connection-one', record_revision: '2',
});
const options = (projectId: string) => ({
  connections: [reference(projectId)], sources: [{ ...reference(projectId, 'environment'), record_id: 'environment-one' }],
  regions: [], capabilities: ['investigation' as const], unavailable_reasons: ['region_options_unavailable'],
});
const configuration = (projectId: string) => ({ value: {
  scope: { tenant_id: 'tenant-one', product_id: 'product-one', project_id: projectId, relationship_revision: '3', owner_id: 'owner-one' },
  configuration_id: 'config-one', revision: 2, state: 'needs_input' as const, handoff_state: 'pending', hash: 'hash',
  inherited_fields: ['purpose', 'source_refs'], gaps: ['investigation.needs_space'],
  settings: { service_id: 'devops' as const, profile_ref: reference(projectId, 'product'), source_refs: options(projectId).sources,
    capabilities: ['investigation' as const], enabled: false as const, visibility: 'only_me' as const,
    exclusions: [], overrides: [], triggers: [] as [], devops: { hosting_connection_ref: reference(projectId),
      access_policy_ref: reference(projectId), region: 'us-east-1', space_mode: 'create' as const,
      accounts: [], integrations: [], authentication_mode: 'scoped_iam_federation' as const,
      permitted_native_actions: [], knowledge_policy: { source_refs: [], visibility: 'only_me' as const,
        publish_results: false, refresh: 'manual' as const }, trigger_policies: [], prevention_enabled: false,
      retention_days: 30, browser_launch_policy: 'disabled' as const },
  },
}, etag: '"two"' });

async function navigateTo(name: 'Setup' | 'Capabilities' | 'Runs & schedules' | 'Results') {
  const navigation = screen.getByRole('navigation', { name: 'DevOps service sections' });
  await userEvent.click(within(navigation).getByRole('link', { name }));
  const section = screen.getByRole('region', { name });
  expect(section).toBeVisible();
  return section;
}

async function openDisclosure(title: string) {
  const summary = await screen.findByText(title, { selector: 'summary' });
  const details = summary.closest('details')!;
  if (!details.open) await userEvent.click(summary);
  expect(details).toHaveAttribute('open');
}

async function editSetup() {
  await navigateTo('Setup');
}

async function showStatus() {
  await navigateTo('Setup');
  await openDisclosure('Saved references and profile details');
}

describe('DevOps project configuration', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(getDevOpsOptions).mockImplementation(async (_, projectId) => options(projectId));
    vi.mocked(listDevOpsBindings).mockResolvedValue({ items: [] });
    vi.mocked(listDevOpsRuns).mockResolvedValue({ items: [] });
    vi.mocked(listDevOpsResults).mockResolvedValue({ items: [] });
    vi.mocked(getDevOpsConfiguration).mockImplementation(async (_, projectId) => configuration(projectId) as never);
  });

  it('shows saved connection and environment selections regardless of JSON property order', async () => {
    const current = configuration('project-one');
    const reorder = <T extends object,>(ref: T) => Object.fromEntries(Object.entries(ref).reverse()) as T;
    current.value.settings.devops.hosting_connection_ref = reorder(current.value.settings.devops.hosting_connection_ref);
    current.value.settings.source_refs = current.value.settings.source_refs.map(reorder);
    vi.mocked(getDevOpsConfiguration).mockResolvedValue(current as never);
    render(<DevOpsServiceTab productId="product-one" projectId="project-one" tenantId="tenant-one" />);
    await navigateTo('Setup');
    const host = await screen.findByLabelText('Hosting AWS connection');
    expect(host).toHaveValue('0');
    expect(host).toBeVisible();
    expect(host.closest('details')).toBeNull();
    expect(screen.getByRole('checkbox', { name: 'environment-one' })).toBeChecked();
    expect(screen.getByLabelText('AWS Region')).toBeVisible();
    expect(screen.getByLabelText('AWS Region').closest('details')).toBeNull();
    expect(screen.getByRole('button', { name: 'Read owner consent' })).toBeVisible();
    expect(saveDevOpsConfiguration).not.toHaveBeenCalled();
  });

  it('does not silently select a newer connection revision', async () => {
    const current = configuration('project-one');
    current.value.settings.devops.hosting_connection_ref.record_revision = '1';
    vi.mocked(getDevOpsConfiguration).mockResolvedValue(current as never);
    render(<DevOpsServiceTab productId="product-one" projectId="project-one" tenantId="tenant-one" />);
    await navigateTo('Setup');
    expect(await screen.findByLabelText('Hosting AWS connection')).toHaveValue('-1');
    expect(screen.getByRole('alert')).toHaveTextContent('saved AWS connection revision is no longer available');
  });

  it('shows the saved workload and logs without presenting a fresh activation form', async () => {
    const current = configuration('project-one');
    const ref = reference('project-one', 'resource');
    vi.mocked(getDevOpsConfiguration).mockResolvedValue({ ...current, value: { ...current.value, settings: {
      ...current.value.settings, enabled: true, region: 'us-east-1', overrides: [{ field: 'region', value: 'us-east-1', reason: 'Saved workload region' }],
      devops: { ...current.value.settings.devops, trigger_policies: [{ kind: 'manual', enabled: true, capability: 'investigation',
        resource_refs: [{ ...ref, record_id: 'arn:aws:lambda:us-east-1:111122223333:function:example-worker' }],
        telemetry_refs: [{ ...ref, record_type: 'telemetry', record_id: 'arn:aws:logs:us-east-1:111122223333:log-group:/aws/lambda/example-worker:*' }],
      }] },
    } } } as never);
    vi.mocked(saveDevOpsConfiguration).mockResolvedValue(current as never);
    render(<DevOpsServiceTab productId="product-one" projectId="project-one" tenantId="tenant-one" />);
    await navigateTo('Setup');
    expect(await screen.findByText('example-worker', { exact: true })).toBeVisible();
    expect(screen.getByText('/aws/lambda/example-worker')).toBeVisible();
    expect(screen.getByRole('heading', { name: 'Workload setup saved' })).toBeVisible();
    expect(screen.queryByText(/Resource setup requires a saved disabled/)).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Lambda function ARN')).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Save DevOps configuration' }));
    await waitFor(() => expect(saveDevOpsConfiguration).toHaveBeenCalledOnce());
    expect(vi.mocked(saveDevOpsConfiguration).mock.calls[0][2].overrides).toEqual([{ field: 'region', value: 'us-east-1', reason: 'Saved workload region' }]);
  });

  it('shows inherited values and gaps, saves explicit project overrides without starting setup', async () => {
    vi.mocked(saveDevOpsConfiguration).mockResolvedValue({ ...configuration('project-one'), etag: '"three"' } as never);
    render(<DevOpsServiceTab productId="product-one" projectId="project-one" tenantId="tenant-one" />);
    await showStatus();
    expect(await screen.findByText(/Inherited from Profile: purpose, source_refs/)).toBeInTheDocument();
    expect(screen.getByText(/investigation.needs_space/)).toBeInTheDocument();
    await navigateTo('Capabilities');
      await openDisclosure('Advanced capability settings');
    expect(screen.getByText(/region_options_unavailable/)).toBeVisible();
    await editSetup();
    await userEvent.clear(screen.getByLabelText('AWS Region'));
    await userEvent.type(screen.getByLabelText('AWS Region'), 'us-west-2');
    await userEvent.type(screen.getByLabelText('Reason for explicit Region or environment override'), 'Use the project workload Region');
    await userEvent.click(screen.getByRole('button', { name: 'Save DevOps configuration' }));
    await waitFor(() => expect(saveDevOpsConfiguration).toHaveBeenCalledWith('product-one', 'project-one', expect.objectContaining({
      service_id: 'devops', capabilities: ['investigation'], enabled: false, triggers: [],
      region: 'us-west-2', devops: expect.objectContaining({ region: 'us-west-2', space_mode: 'create', accounts: [], integrations: [] }),
      overrides: [{ field: 'region', reason: 'Use the project workload Region', value: 'us-west-2' }],
    }), '"two"'));
    expect(await screen.findByText(/No provider setup or paid work was started/)).toBeInTheDocument();
  });


  it('preserves active configuration and retained manual trigger policies when saving other setup edits', async () => {
    const current = configuration('project-one');
    const triggerPolicies = [{ trigger_id: 'retained-manual', kind: 'manual', enabled: true, capability: 'investigation', binding_id: 'binding-one' }];
    const active = { ...current, value: { ...current.value, state: 'ready', settings: { ...current.value.settings, enabled: true,
      devops: { ...current.value.settings.devops, trigger_policies: triggerPolicies } } } };
    vi.mocked(getDevOpsConfiguration).mockResolvedValue(active as never);
    vi.mocked(saveDevOpsConfiguration).mockResolvedValue(active as never);
    render(<DevOpsServiceTab productId="product-one" projectId="project-one" tenantId="tenant-one" />);
    await showStatus();
    await screen.findByText(/Inherited from Profile/);
    await editSetup();
    await userEvent.type(screen.getByLabelText('Reason for explicit Region or environment override'), 'Retain selected environment');
    await userEvent.click(screen.getByRole('button', { name: 'Save DevOps configuration' }));
    await waitFor(() => expect(saveDevOpsConfiguration).toHaveBeenCalledTimes(1));
    expect(vi.mocked(saveDevOpsConfiguration).mock.calls[0][2]).toMatchObject({ enabled: true, devops: { trigger_policies: triggerPolicies } });
  });

  it('ignores late responses from the previous project and rejects foreign choices', async () => {
    let resolveOld!: (value: ReturnType<typeof options>) => void;
    vi.mocked(getDevOpsOptions).mockImplementation((_, projectId) => projectId === 'project-one'
      ? new Promise(resolve => { resolveOld = resolve; }) : Promise.resolve(options(projectId)));
    const view = render(<DevOpsServiceTab productId="product-one" projectId="project-one" tenantId="tenant-one" />);
    view.rerender(<DevOpsServiceTab productId="product-one" projectId="project-two" tenantId="tenant-one" />);
    expect(await screen.findByText(/Project project-two/)).toBeInTheDocument();
    await showStatus();
    await screen.findByText(/Inherited from Profile: purpose, source_refs/);
    resolveOld(options('project-one'));
    await waitFor(() => expect(screen.queryByText(/Project project-one/)).not.toBeInTheDocument());
    expect(saveDevOpsConfiguration).not.toHaveBeenCalled();
    vi.mocked(getDevOpsOptions).mockResolvedValueOnce(options('project-one'));
    await userEvent.click(screen.getByRole('button', { name: 'Refresh DevOps configuration' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('access is unavailable');
    expect(screen.queryByText(/Inherited from Profile/)).not.toBeInTheDocument();
  });

  it('keeps unsaved selections visible when saving fails', async () => {
    vi.mocked(saveDevOpsConfiguration).mockRejectedValue({ status: 503 });
    render(<DevOpsServiceTab productId="product-one" projectId="project-one" tenantId="tenant-one" />);
    await showStatus();
    await screen.findByText(/Inherited from Profile/);
    await editSetup();
    await userEvent.clear(screen.getByLabelText('AWS Region'));
    await userEvent.type(screen.getByLabelText('AWS Region'), 'us-west-2');
    await userEvent.type(screen.getByLabelText('Reason for explicit Region or environment override'), 'Choose project Region');
    await userEvent.click(screen.getByRole('button', { name: 'Save DevOps configuration' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('could not be confirmed');
    expect(screen.getByLabelText('AWS Region')).toHaveValue('us-west-2');
    expect(screen.getByRole('button', { name: 'Save DevOps configuration' })).toBeDisabled();
  });

  it('keeps four anchored sections mounted and retains draft edits while navigating', async () => {
    render(<DevOpsServiceTab productId="product-one" projectId="project-one" tenantId="tenant-one" />);
    await showStatus();
    await screen.findByText(/Inherited from Profile/);
    await waitFor(() => expect(listDevOpsBindings).toHaveBeenCalledTimes(1));
    await editSetup();
      const region = screen.getByLabelText('AWS Region');
    const setup = region.closest('.l5-service-section')!;
    expect(setup.id).not.toBe('');
    expect(within(setup).getByRole('button', { name: 'Create provider binding' })).toBeInTheDocument();
    const save = within(setup).getByRole('button', { name: 'Save DevOps configuration' }) as HTMLButtonElement;
    expect(screen.getAllByRole('button', { name: 'Save DevOps configuration' })).toHaveLength(1);
    expect(save.form).toBe(region.closest('form'));
    expect(save.compareDocumentPosition(within(setup).getByRole('button', { name: 'Create provider binding' })) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(within(setup).queryByRole('group', { name: 'DevOps capabilities' })).not.toBeInTheDocument();
    await userEvent.clear(region);
    await userEvent.type(region, 'us-west-2');
    await navigateTo('Capabilities');
      const capabilities = screen.getByRole('group', { name: 'DevOps capabilities' }).closest('.l5-service-section')!;
    expect(setup).not.toBe(capabilities);
    expect(capabilities.id).not.toBe('');
    const links = within(screen.getByRole('navigation', { name: 'DevOps service sections' })).getAllByRole('link');
    expect(links).toHaveLength(4);
    for (const link of links) {
      expect(document.getElementById(link.getAttribute('href')!.slice(1))).toBeInTheDocument();
      await userEvent.click(link);
      expect(document.getElementById(link.getAttribute('href')!.slice(1))).toBeVisible();
    }
    await editSetup();
    expect(screen.getByLabelText('AWS Region')).toBe(region);
    expect(region).toHaveValue('us-west-2');
    await navigateTo('Capabilities');
      expect(screen.getByRole('checkbox', { name: 'investigation' })).toBeChecked();
    expect(listDevOpsBindings).toHaveBeenCalledTimes(1);
    expect(saveDevOpsConfiguration).not.toHaveBeenCalled();
  });

  it('marks release verification unavailable while retaining an existing saved selection', async () => {
    vi.mocked(getDevOpsOptions).mockResolvedValue({ ...options('project-one'), capabilities: ['investigation', 'release_verification'] });
    const current = configuration('project-one');
    vi.mocked(getDevOpsConfiguration).mockResolvedValue({ ...current, value: { ...current.value,
      settings: { ...current.value.settings, capabilities: ['investigation', 'release_verification'] } } } as never);
    render(<DevOpsServiceTab productId="product-one" projectId="project-one" tenantId="tenant-one" />);
    await navigateTo('Capabilities');
      const unavailable = await screen.findByRole('checkbox', { name: 'release_verification — Not available yet' });
    expect(unavailable).toBeDisabled();
    expect(unavailable).toBeChecked();
    await userEvent.click(screen.getByRole('button', { name: 'Remove unavailable selections from draft' }));
    expect(unavailable).not.toBeChecked();
    expect(unavailable).toBeDisabled();
    expect(saveDevOpsConfiguration).not.toHaveBeenCalled();
  });

  it('retains stale edits until the operator confirms a refresh and never replays them', async () => {
    vi.mocked(saveDevOpsConfiguration).mockRejectedValue({ status: 412 });
    const latest = { ...configuration('project-one'), value: { ...configuration('project-one').value, revision: 5 } };
    vi.mocked(getDevOpsConfiguration).mockResolvedValueOnce(configuration('project-one') as never).mockResolvedValueOnce(latest as never);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    render(<DevOpsServiceTab productId="product-one" projectId="project-one" tenantId="tenant-one" />);
    await showStatus();
    await screen.findByText(/Inherited from Profile/);
    await editSetup();
    await userEvent.clear(screen.getByLabelText('AWS Region'));
    await userEvent.type(screen.getByLabelText('AWS Region'), 'us-west-2');
    await userEvent.type(screen.getByLabelText('Reason for explicit Region or environment override'), 'Project workload region');
    await userEvent.click(screen.getByRole('button', { name: 'Save DevOps configuration' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('changed elsewhere');
    expect(screen.getByLabelText('AWS Region')).toHaveValue('us-west-2');
    expect(screen.getByRole('button', { name: 'Save DevOps configuration' })).toBeDisabled();
    await userEvent.click(screen.getByRole('button', { name: 'Refresh DevOps configuration' }));
    expect(confirm).toHaveBeenCalled();
    expect(getDevOpsConfiguration).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText('AWS Region')).toHaveValue('us-west-2');
    confirm.mockReturnValue(true);
    await userEvent.click(screen.getByRole('button', { name: 'Refresh DevOps configuration' }));
    await openDisclosure('Saved references and profile details');
    await waitFor(() => expect(screen.getByText(/Configuration revision 5 · Product profile revision/)).toBeInTheDocument());
    await editSetup();
    expect(screen.getByLabelText('AWS Region')).toHaveValue('us-east-1');
    expect(saveDevOpsConfiguration).toHaveBeenCalledTimes(1);
    confirm.mockRestore();
  });

  it('removes scoped content after access is denied during configuration save', async () => {
    vi.mocked(saveDevOpsConfiguration).mockRejectedValue({ status: 403 });
    render(<DevOpsServiceTab productId="product-one" projectId="project-one" tenantId="tenant-one" />);
    await showStatus();
    await screen.findByText(/Inherited from Profile/);
    await editSetup();
    await userEvent.type(screen.getByLabelText('Reason for explicit Region or environment override'), 'Confirm saved region');
    await userEvent.click(screen.getByRole('button', { name: 'Save DevOps configuration' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('access is unavailable');
    expect(screen.queryByText(/Inherited from Profile/)).not.toBeInTheDocument();
  });
});
