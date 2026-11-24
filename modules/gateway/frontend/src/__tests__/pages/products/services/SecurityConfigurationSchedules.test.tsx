import { readSetupDraft } from '@/services/l5SetupAgent';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { listProductSources } from '@/services/products';
import SecurityConfiguration from '@/pages/products/services/SecurityConfiguration';
import { getSecurityConfiguration, getSecurityOptions, getSecurityContinuumBranches, listSecurityBindings, saveSecurityConfiguration } from '@/services/l5Services';

vi.mock('@/services/l5SetupAgent', async importOriginal => ({ ...await importOriginal<typeof import('@/services/l5SetupAgent')>(), readSetupDraft: vi.fn() }));
vi.mock('@/services/l5Services', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/services/l5Services')>(),
  getSecurityConfiguration: vi.fn(), getSecurityOptions: vi.fn(),
  getSecurityContinuumBranches: vi.fn(),
  listSecurityBindings: vi.fn(), saveSecurityConfiguration: vi.fn(),
}));
vi.mock('@/services/products', async importOriginal => ({ ...await importOriginal<typeof import('@/services/products')>(), listProductSources: vi.fn() }));
vi.mock('@/pages/products/services/SecurityEvidencePanel', () => ({ default: () => null }));

const scope = { tenant_id: 'tenant-one', product_id: 'product-one', project_id: 'project-one', relationship_revision: '5' };
const connection = { tenant_id: 'tenant-one', project_id: 'project-one', source_connection_id: 'connection-one', record_type: 'connection', record_id: 'connection-one', record_revision: '7' };
const documentSource = { tenant_id: 'tenant-one', project_id: 'project-one', source_connection_id: 'connection-one', record_type: 'document', record_id: 'design-doc', record_revision: '11' };
const commitSource = { tenant_id: 'tenant-one', project_id: 'project-one', source_connection_id: 'connection-one', record_type: 'repository_commit', record_id: 'repo-one', record_revision: 'abc123' };
const options = { connections: [connection], sources: [documentSource, commitSource], regions: ['us-east-1'], capabilities: ['threat_model', 'code_review'], unavailable_reasons: [] };

// These are the readiness entries SecurityBindingAdapter.read actually stores:
// an observed source registration entry plus an optional threat-model entry.
// Neither carries capability, state or reason_codes.
const registrationEntry = {
  kind: 'code_review_source_registration',
  registration: { service_role: 'arn:aws:iam::111122223333:role/adp-security', source_type: 'codeconnections' },
  observed_at: '2026-10-31T09:40:00+00:00',
};
const modelEntry = {
  kind: 'threat_model',
  native_model_ref: { tenant_id: 'tenant-one', project_id: 'project-one', source_connection_id: 'connection-one', record_type: 'threat_model', record_id: 'model-one', record_revision: '2026-10-01T00:00:00+00:00' },
  observed_at: '2026-10-31T09:40:01+00:00',
};
const binding = (bindingId: string, readiness: unknown[]) => ({
  scope, binding_id: bindingId, configuration_id: 'config-one', revision: 2, generation: 3,
  state: 'ready', ownership: 'adp_created', connection_ref: connection, gaps: [], readiness,
});
const modelBinding = binding('binding-model', [registrationEntry, modelEntry]);
const codeBinding = binding('binding-code', [registrationEntry]);

const configurationValue = {
  scope, configuration_id: 'config-one', revision: 4, state: 'needs_input', inherited_fields: [], gaps: [],
  handoff_state: 'linked', hash: 'hash-four',
  settings: {
    profile_ref: { tenant_id: 'tenant-one', project_id: 'project-one', source_connection_id: 'connection-one', record_type: 'product', record_id: 'product-one', record_revision: '3' },
    source_refs: [documentSource, commitSource], connection_ref: connection, region: 'us-east-1',
    capabilities: ['threat_model', 'code_review'], enabled: true, visibility: 'only_me', exclusions: [], overrides: [],
    triggers: [
      { trigger_id: 'trigger-threat', kind: 'schedule', enabled: true, capability: 'threat_model', binding_id: 'binding-model', source_refs: [documentSource], debounce_seconds: 0, schedule: '30 2 * * *' },
      { trigger_id: 'trigger-code', kind: 'schedule', enabled: true, capability: 'code_review', binding_id: 'binding-code', source_refs: [commitSource], debounce_seconds: 0, schedule: '15 3 * * *' },
    ],
  },
};

const mount = () => render(<SecurityConfiguration productId="product-one" projectId="project-one" tenantId="tenant-one" />);

describe('Security scheduled assessments in the configuration page', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(readSetupDraft).mockImplementation(async (_p, _j, capability) => ({ schema_version: 'l5.setup-autofill.v1', capability,
      revision: 0, values: {}, selection: null, options: [], profile_revision: 1, task: null, fields: [], runtime_ready: false, runtime_gaps: [] }));
    vi.mocked(listProductSources).mockResolvedValue({ items: [], next_cursor: null });
    vi.mocked(getSecurityOptions).mockResolvedValue(options as never);
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: configurationValue, etag: '"configuration-four"' } as never);
    vi.mocked(listSecurityBindings).mockResolvedValue({ items: [modelBinding, codeBinding] } as never);
    vi.mocked(saveSecurityConfiguration).mockResolvedValue({ value: { ...configurationValue, revision: 5 }, etag: '"configuration-five"' } as never);
    vi.mocked(getSecurityContinuumBranches).mockResolvedValue({ source_connection_id: commitSource.source_connection_id,
      repository_id: commitSource.record_id, repository: 'example/app', default_branch: 'trunk',
      branches: [{ name: 'trunk', commit_sha: 'a'.repeat(40) }, { name: 'release/stable', commit_sha: 'b'.repeat(40) }], page: 1, next_page: null });
  });

  it('keeps agent instructions inside the optional card without making native settings dirty', async () => {
    mount();
    const label = await screen.findByText('Set up with ADP Agent');
    expect(label.closest('details')).not.toHaveAttribute('open');
    await userEvent.click(label);
    await userEvent.type(screen.getByLabelText('Instructions for ADP Agent (optional)'), 'Inspect the architecture.');
    expect(screen.queryByText('You have unsaved changes. Save setup before starting a run.')).not.toBeInTheDocument();
    expect(saveSecurityConfiguration).not.toHaveBeenCalled();
  });

  it('keeps the primary setup small and places technical controls under Advanced', async () => {
    mount();
    const assessment = await screen.findByRole('combobox', { name: 'Assessment type' });
    expect(within(assessment).getByRole('option', { name: 'Threat modeling' })).toBeEnabled();
    expect(within(assessment).getByRole('option', { name: 'Code scanning' })).toBeEnabled();
    expect(within(assessment).getByRole('option', { name: 'Code vulnerabilities (AWS Continuum)' })).toBeInTheDocument();
    expect(within(assessment).getByRole('option', { name: 'Penetration testing — Coming soon' })).toBeDisabled();
    expect(screen.getByRole('combobox', { name: 'AWS account' })).toBeVisible();
    expect(screen.getByRole('checkbox', { name: 'Enable Security for this Product' })).toBeChecked();
    expect(screen.getByRole('combobox', { name: 'AWS region' })).toBeVisible();
    expect(screen.getByRole('combobox', { name: 'Run frequency' })).toHaveValue('daily');
    expect(screen.getByText(/Uses Product architecture/)).toHaveTextContent('design-doc');
    expect(screen.queryByRole('group', { name: 'Source revisions for Security' })).not.toBeInTheDocument();
    expect(screen.queryByRole('spinbutton', { name: 'Run deadline (seconds)' })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Advanced settings', exact: true }));
    expect(screen.getByRole('group', { name: 'Source revisions for Security' })).toBeVisible();
    expect(screen.getByRole('spinbutton', { name: 'Run deadline (seconds)' })).toBeVisible();
  });

  it('disables Security without changing the saved schedules or their identities', async () => {
    mount();
    await userEvent.click(await screen.findByRole('checkbox', { name: 'Enable Security for this Product' }));
    await userEvent.click(screen.getByRole('button', { name: 'Save setup' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledTimes(1));
    expect(vi.mocked(saveSecurityConfiguration).mock.calls[0][2]).toMatchObject({ enabled: false,
      triggers: configurationValue.settings.triggers });
  });

  it('allows disabling a saved branch configuration when branch discovery is unavailable', async () => {
    const selector = { ...commitSource, record_type: 'repository_branch', record_revision: 'release/stable' };
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configurationValue, settings: {
      ...configurationValue.settings, capabilities: ['code_review'], triggers: [configurationValue.settings.triggers[1]], code_review_branch_selector: selector,
    } }, etag: '"configuration-four"' } as never);
    vi.mocked(getSecurityContinuumBranches).mockRejectedValue({ status: 503 });
    mount();
    await screen.findByRole('alert');
    expect(screen.getByRole('button', { name: 'Save setup' })).toBeDisabled();
    await userEvent.click(screen.getByRole('checkbox', { name: 'Enable Security for this Product' }));
    await userEvent.click(screen.getByRole('button', { name: 'Save setup' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledTimes(1));
    expect(vi.mocked(saveSecurityConfiguration).mock.calls[0][2]).toMatchObject({ enabled: false,
      code_review_branch_selector: selector, triggers: [configurationValue.settings.triggers[1]] });
  });

  it('saves first-time branch and AWS choices before a workspace or Continuum integration exists', async () => {
    vi.mocked(getSecurityConfiguration).mockRejectedValue({ status: 404 });
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options, capabilities: ['vulnerability_remediation'] } as never);
    vi.mocked(saveSecurityConfiguration).mockImplementation(async (_p, _j, choices) => ({ value: {
      ...configurationValue, state: 'needs_input', gaps: ['continuum.integration_ref', 'execution_delegation'],
      settings: { ...configurationValue.settings, triggers: [], ...choices },
    }, etag: '"configuration-one"' }) as never);
    mount();
    await userEvent.selectOptions(await screen.findByRole('combobox', { name: 'Assessment type' }), 'vulnerability_remediation');
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Scan and PR target branch' })).toHaveValue('trunk'), { timeout: 5000 });
    expect(screen.getByRole('checkbox', { name: 'Enable Security for this Product' })).not.toBeChecked();
    await userEvent.click(screen.getByRole('checkbox', { name: 'Enable Security for this Product' }));
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'AWS account' }), '0');
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'AWS region' }), 'us-east-1');
    await userEvent.click(screen.getByRole('button', { name: 'Save setup' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledTimes(1));
    const settings = vi.mocked(saveSecurityConfiguration).mock.calls[0][2];
    expect(settings).toMatchObject({ enabled: true, connection_ref: connection, region: 'us-east-1', triggers: [],
      continuum_branch_selector: { ...commitSource, record_type: 'repository_branch', record_revision: 'trunk' } });
    expect(settings).not.toHaveProperty('continuum');
    expect(await screen.findByText('Security setup saved. Approve workspace access, then connect a Security workspace to continue.')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Connect workspace' })).toBeEnabled();
  });

  it('switches the current activity without dropping other capabilities or their saved schedules', async () => {
    mount();
    await userEvent.selectOptions(await screen.findByRole('combobox', { name: 'Assessment type' }), 'code_review');
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Scan branch' })).toHaveValue('trunk'), { timeout: 5000 });
    expect(screen.getByRole('combobox', { name: 'Repository' })).toHaveValue(JSON.stringify([commitSource.tenant_id, commitSource.project_id, commitSource.source_connection_id, commitSource.record_id]));
    expect(screen.getByLabelText('Daily time (UTC)')).toHaveValue('03:15');
    await userEvent.click(screen.getByRole('button', { name: 'Save setup' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledTimes(1));
    const settings = vi.mocked(saveSecurityConfiguration).mock.calls[0][2];
    expect(settings.capabilities).toEqual(['threat_model', 'code_review']);
    expect(settings.triggers).toEqual(expect.arrayContaining(configurationValue.settings.triggers));
    expect(settings.triggers).toContainEqual(expect.objectContaining({ kind: 'manual', enabled: true,
      capability: 'code_review', binding_id: 'binding-code', source_refs: [commitSource] }));
  });

  it('changes only the selected assessment to run once and retains its schedule identity', async () => {
    mount();
    await userEvent.selectOptions(await screen.findByRole('combobox', { name: 'Run frequency' }), 'once');
    await userEvent.click(screen.getByRole('button', { name: 'Save setup' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledTimes(1));
    const triggers = vi.mocked(saveSecurityConfiguration).mock.calls[0][2].triggers;
    expect(triggers).toContainEqual({ ...configurationValue.settings.triggers[0], enabled: false });
    expect(triggers).toContainEqual(configurationValue.settings.triggers[1]);
    expect(triggers).toContainEqual(expect.objectContaining({ kind: 'manual', enabled: true,
      capability: 'threat_model', binding_id: 'binding-model', source_refs: [documentSource] }));
  });

  it('does not choose between unrelated ready bindings when a new assessment has no saved binding', async () => {
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configurationValue,
      settings: { ...configurationValue.settings, triggers: [] } }, etag: '"configuration-four"' } as never);
    mount();
    await userEvent.selectOptions(await screen.findByRole('combobox', { name: 'Assessment type' }), 'code_review');
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Scan branch' })).toHaveValue('trunk'), { timeout: 5000 });
    await userEvent.click(screen.getByRole('button', { name: 'Save setup' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledTimes(1));
    expect(vi.mocked(saveSecurityConfiguration).mock.calls[0][2].triggers).toEqual([]);
    expect(screen.getByRole('button', { name: 'Manage workspace' })).toBeInTheDocument();
  });

  it('offers an architecture choice when several Product documents exist and saves the selected revision', async () => {
    const otherDocument = { ...documentSource, record_id: 'reviewed-architecture', record_revision: '12' };
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options, sources: [...options.sources, otherDocument] } as never);
    mount();
    const select = await screen.findByRole('combobox', { name: 'Architecture input' });
    expect(select).toHaveValue('0');
    await userEvent.selectOptions(select, '2');
    await userEvent.click(screen.getByRole('button', { name: 'Save setup' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledTimes(1));
    const settings = vi.mocked(saveSecurityConfiguration).mock.calls[0][2];
    expect(settings.source_refs).toContainEqual(otherDocument);
    expect(settings.triggers).toContainEqual(expect.objectContaining({ kind: 'manual', capability: 'threat_model', source_refs: [otherDocument] }));
    expect(settings.triggers).toContainEqual(configurationValue.settings.triggers[1]);
  });

  it('keeps separate branch choices when switching between code scanning and Continuum', async () => {
    const selector = { ...commitSource, record_type: 'repository_branch' };
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options, capabilities: ['vulnerability_remediation', 'code_review'] } as never);
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configurationValue, settings: {
      ...configurationValue.settings, capabilities: ['vulnerability_remediation', 'code_review'], triggers: [],
      continuum_branch_selector: { ...selector, record_revision: 'release/stable' },
      code_review_branch_selector: { ...selector, record_revision: 'trunk' },
      continuum: { source_bucket: 'example-source', integration_ref: { ...connection, record_type: 'continuum_integration', record_id: 'integration', record_revision: 'created' } },
    } }, etag: '"configuration-four"' } as never);
    vi.mocked(listSecurityBindings).mockResolvedValue({ items: [codeBinding] } as never);
    vi.mocked(getSecurityContinuumBranches).mockResolvedValue({ source_connection_id: commitSource.source_connection_id,
      repository_id: commitSource.record_id, repository: 'example/app', default_branch: 'trunk',
      branches: ['trunk', 'release/stable', 'maintenance'].map(name => ({ name, commit_sha: 'a'.repeat(40) })), page: 1, next_page: null });
    mount();
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Scan and PR target branch' })).toHaveValue('release/stable'), { timeout: 5000 });
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Assessment type' }), 'code_review');
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Scan branch' })).toHaveValue('trunk'), { timeout: 5000 });
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Scan branch' }), 'maintenance');
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Assessment type' }), 'vulnerability_remediation');
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Scan and PR target branch' })).toHaveValue('release/stable'), { timeout: 5000 });
    await userEvent.click(screen.getByRole('button', { name: 'Save setup' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledTimes(1));
    expect(vi.mocked(saveSecurityConfiguration).mock.calls[0][2]).toMatchObject({
      code_review_branch_selector: { ...selector, record_revision: 'maintenance' },
      continuum_branch_selector: { ...selector, record_revision: 'release/stable' },
    });
  });

  it('does not enable a disabled configuration or trigger simply by loading the repository default', async () => {
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options, capabilities: ['vulnerability_remediation'] } as never);
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configurationValue,
      settings: { ...configurationValue.settings, capabilities: ['vulnerability_remediation'], enabled: false, triggers: [],
        continuum: { source_bucket: 'example-source', integration_ref: { ...connection, record_type: 'continuum_integration', record_id: 'integration', record_revision: 'created' } },
      } }, etag: '"configuration-four"' } as never);
    vi.mocked(listSecurityBindings).mockResolvedValue({ items: [codeBinding] } as never);
    mount();
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Scan and PR target branch' })).toHaveValue('trunk'), { timeout: 5000 });
    expect(saveSecurityConfiguration).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: 'Save setup' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledTimes(1));
    expect(vi.mocked(saveSecurityConfiguration).mock.calls[0][2]).toMatchObject({ enabled: false, triggers: [] });
  });

  it.each(['vulnerability_remediation', 'code_review'] as const)('removes %s and disables only its manual and scheduled triggers while preserving their identities', async removed => {
    const retained = removed === 'code_review' ? 'vulnerability_remediation' : 'code_review';
    const selectors = {
      continuum_branch_selector: { ...commitSource, record_type: 'repository_branch', record_revision: 'release/stable' },
      code_review_branch_selector: { ...commitSource, record_type: 'repository_branch', record_revision: 'trunk' },
    };
    const retainedTrigger = { ...configurationValue.settings.triggers[1], capability: retained };
    const removedManual = { trigger_id: 'removed-manual', kind: 'manual', enabled: true, capability: removed,
      binding_id: 'binding-code', source_refs: [commitSource], debounce_seconds: 0 };
    const removedSchedule = { ...configurationValue.settings.triggers[1], trigger_id: 'removed-schedule', capability: removed };
    const extraManual = { ...removedManual, trigger_id: 'additional-manual' };
    const extraSchedule = { ...removedSchedule, trigger_id: 'additional-schedule', schedule: '30 5 * * *' };
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options, capabilities: [removed, retained] } as never);
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configurationValue, settings: {
      ...configurationValue.settings, ...selectors, capabilities: [removed, retained], triggers: [removedManual, removedSchedule, extraManual, extraSchedule, retainedTrigger],
    } }, etag: '"configuration-four"' } as never);
    vi.mocked(getSecurityContinuumBranches).mockRejectedValue(new Error('Repository unavailable'));
    vi.mocked(saveSecurityConfiguration).mockImplementation(async (_product, _project, settings) => ({
      value: { ...configurationValue, settings: { ...configurationValue.settings, ...settings } }, etag: '"configuration-five"',
    }) as never);
    mount();
    await screen.findByText(/Repository branches could not be loaded/);
    await userEvent.click(screen.getByRole('button', { name: 'Advanced settings', exact: true }));
    await userEvent.click(screen.getByRole('checkbox', { name: removed === 'code_review' ? 'Code scanning' : 'Vulnerability remediation (AWS Continuum)' }));
    await userEvent.click(screen.getByRole('button', { name: 'Save advanced settings' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledTimes(1));
    const settings = vi.mocked(saveSecurityConfiguration).mock.calls[0][2];
    expect(settings.capabilities).toEqual([retained]);
    expect(settings).not.toHaveProperty(removed === 'code_review' ? 'code_review_branch_selector' : 'continuum_branch_selector');
    const retainedKey = retained === 'code_review' ? 'code_review_branch_selector' : 'continuum_branch_selector';
    expect(settings[retainedKey]).toEqual(selectors[retainedKey]);
    expect(settings.enabled).toBe(true);
    expect(settings.triggers).toHaveLength(5);
    expect(settings.triggers).toEqual(expect.arrayContaining([retainedTrigger, { ...removedManual, enabled: false }, { ...removedSchedule, enabled: false },
      { ...extraManual, enabled: false }, { ...extraSchedule, enabled: false }]));
    await userEvent.click(screen.getByRole('button', { name: 'Close Advanced Security settings' }));
    expect(screen.getByRole('combobox', { name: 'Assessment type' })).toHaveValue(retained);
  });

  it('saves a daily Continuum schedule using the approved source anchor and selected branch', async () => {
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options, capabilities: ['vulnerability_remediation'] } as never);
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configurationValue,
      settings: { ...configurationValue.settings, capabilities: ['vulnerability_remediation'], triggers: [],
        continuum: { source_bucket: 'example-source', integration_ref: { ...connection, record_type: 'continuum_integration', record_id: 'integration', record_revision: 'created' } },
      } }, etag: '"configuration-four"' } as never);
    vi.mocked(listSecurityBindings).mockResolvedValue({ items: [codeBinding] } as never);
    mount();
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Scan and PR target branch' })).toHaveValue('trunk'), { timeout: 5000 });
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Run frequency' }), 'daily');
    await userEvent.clear(screen.getByLabelText('Daily time (UTC)'));
    await userEvent.type(screen.getByLabelText('Daily time (UTC)'), '04:15');
    await userEvent.click(screen.getByRole('button', { name: 'Save setup' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledTimes(1));
    const settings = vi.mocked(saveSecurityConfiguration).mock.calls[0][2];
    expect(settings.continuum_branch_selector).toEqual({ ...commitSource, record_type: 'repository_branch', record_revision: 'trunk' });
    expect(settings.triggers).toContainEqual(expect.objectContaining({ kind: 'schedule', enabled: true,
      capability: 'vulnerability_remediation', binding_id: 'binding-code', source_refs: [commitSource], schedule: '15 4 * * *' }));
    expect(settings).not.toHaveProperty('continuum_target');
  });

  it('saves and reloads the product rescan checkbox with version protection, defaulting off', async () => {
    const continuum = {source_bucket: 'example-source', integration_ref: {...connection, record_type: 'continuum_integration', record_id: 'integration', record_revision: 'created'}};
    let saved = {...configurationValue, settings: {...configurationValue.settings, continuum, capabilities: ['vulnerability_remediation'], triggers: []}};
    vi.mocked(getSecurityOptions).mockResolvedValue({...options, capabilities: ['vulnerability_remediation']} as never);
    vi.mocked(getSecurityConfiguration).mockImplementation(async () => ({value: saved, etag: '"configuration-four"'}) as never);
    vi.mocked(saveSecurityConfiguration).mockImplementation(async (_p, _j, choices) => {
      saved = {...saved, settings: {...saved.settings, ...choices}} as typeof saved;
      return {value: saved, etag: '"configuration-five"'} as never;
    });
    const label = 'Run a Continuum verification rescan after each repair';
    const view = mount();
    await waitFor(() => expect(screen.getByRole('combobox', {name: 'Scan and PR target branch'})).toHaveValue('trunk'), { timeout: 5000 });
    await userEvent.selectOptions(screen.getByRole('combobox', {name: 'Scan and PR target branch'}), 'release/stable');
    await userEvent.click(await screen.findByRole('button', {name: 'Advanced settings', exact: true}));
    expect(await screen.findByRole('checkbox', {name: label})).not.toBeChecked();
    expect(screen.getByText(/Without it, the same Task completes its repair through CI and automatic merge, with no additional agent or Continuum scan/)).toBeVisible();
    expect(screen.getByText(/A failed CI check keeps the PR open/)).toBeVisible();
    expect(screen.getByRole('combobox', {name: 'Repair delivery'})).toHaveValue('pull_request');
    await userEvent.selectOptions(screen.getByRole('combobox', {name: 'Repair delivery'}), 'auto_merge');
    await userEvent.click(screen.getByRole('checkbox', {name: label}));
    await userEvent.click(screen.getByRole('button', {name: 'Save advanced settings'}));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledWith('product-one', 'project-one',
      expect.objectContaining({continuum_auto_rescan: true, continuum_delivery_mode: 'auto_merge', continuum,
        continuum_branch_selector: { ...commitSource, record_type: 'repository_branch', record_revision: 'release/stable' }}), '"configuration-four"', undefined, undefined));
    await screen.findByText(/Security setup saved/);
    view.unmount();
    mount();
    await waitFor(() => expect(screen.getByRole('combobox', {name: 'Scan and PR target branch'})).toHaveValue('release/stable'), { timeout: 5000 });
    await userEvent.click(await screen.findByRole('button', {name: 'Advanced settings', exact: true}));
    expect(await screen.findByRole('checkbox', {name: label})).toBeChecked();
    expect(screen.getByRole('combobox', {name: 'Repair delivery'})).toHaveValue('auto_merge');
    await userEvent.selectOptions(screen.getByRole('combobox', {name: 'Repair delivery'}), 'pull_request');
    await userEvent.click(screen.getByRole('checkbox', {name: label}));
    await userEvent.click(screen.getByRole('button', {name: 'Save advanced settings'}));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenLastCalledWith('product-one', 'project-one',
      expect.objectContaining({continuum_auto_rescan: false, continuum_delivery_mode: 'pull_request', continuum}), '"configuration-four"', undefined, undefined));
  });

  it('renders the readiness the Security adapter really stores for a saved schedule', async () => {
    mount();
    await userEvent.click(await screen.findByRole('button', {name: 'Advanced settings', exact: true}));
    const threatRow = await screen.findByLabelText('Scheduled threat_model');
    const codeRow = screen.getByLabelText('Scheduled code_review');
    // The previous rendering read item.capability/state/reason_codes.length and
    // threw a TypeError on these real entries before anything was displayed.
    expect(threatRow).toHaveTextContent('Binding readiness: code review source registration (observed 2026-10-31T09:40:00+00:00); threat model (model model-one, observed 2026-10-31T09:40:01+00:00)');
    expect(codeRow).toHaveTextContent('Binding readiness: code review source registration (observed 2026-10-31T09:40:00+00:00)');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByLabelText('Daily UTC time for threat_model')).toHaveValue('02:30');
    expect(screen.getByLabelText('Daily UTC time for code_review')).toHaveValue('03:15');
  });

  it.each<[Record<string, unknown>, string]>([
    [{ kind: 'threat_model_selection_required' }, 'threat model selection required'],
    [{ kind: 'threat_model_outcome_unknown', candidate_id: 'model-candidate' }, 'threat model outcome unknown (candidate model-candidate)'],
    // Tolerated for services that do report a capability/state matrix; Security
    // itself does not, so neither shape may crash this page.
    [{ capability: 'threat_model', state: 'blocked', reason_codes: ['source_readiness_unverified'] }, 'threat_model: blocked (source_readiness_unverified)'],
  ])('renders an unresolved readiness entry when a ready binding is selected', async (entry, expected) => {
    vi.mocked(listSecurityBindings).mockResolvedValue({ items: [binding('binding-other', [registrationEntry, entry])] } as never);
    mount();
    await userEvent.click(await screen.findByRole('button', {name: 'Advanced settings', exact: true}));
    const threatRow = await screen.findByLabelText('Scheduled threat_model');
    expect(threatRow).toHaveTextContent('Binding readiness: select a ready binding');
    await userEvent.selectOptions(screen.getByLabelText('Schedule binding for threat_model'), 'binding-other');
    expect(threatRow).toHaveTextContent(expected);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });


  it('retains source, connection and trigger selections when reference fields arrive in a different order', async () => {
    const reordered = <T extends object,>(ref: T): T => Object.fromEntries(Object.entries(ref).reverse()) as T;
    const manual = { trigger_id: 'manual-code', kind: 'manual', enabled: true, capability: 'code_review', binding_id: 'binding-code', source_refs: [reordered(commitSource)], debounce_seconds: 0 };
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configurationValue, settings: {
      ...configurationValue.settings, source_refs: configurationValue.settings.source_refs.map(reordered),
      connection_ref: reordered(connection), triggers: [...configurationValue.settings.triggers.map(trigger => ({ ...trigger, source_refs: trigger.source_refs.map(reordered) })), manual],
    } }, etag: '"configuration-four"' } as never);
    mount();
    await userEvent.click(await screen.findByRole('button', {name: 'Advanced settings', exact: true}));
    await screen.findByLabelText('Scheduled threat_model');
    expect(screen.getByLabelText('AWS account')).toHaveValue('0');
    expect(within(screen.getByRole('group', { name: 'Source revisions for Security' })).getAllByRole('checkbox').every(input => (input as HTMLInputElement).checked)).toBe(true);
    expect(within(screen.getByRole('group', { name: 'Trigger source revisions' })).getByRole('checkbox')).toBeChecked();
    expect(within(screen.getByLabelText('Scheduled threat_model')).getByRole('checkbox', { name: /design-doc/ })).toBeChecked();
    expect(within(screen.getByLabelText('Scheduled code_review')).getByRole('checkbox', { name: /repo-one/ })).toBeChecked();
    await userEvent.click(screen.getByRole('button', { name: 'Save advanced settings' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledTimes(1));
    const saved = vi.mocked(saveSecurityConfiguration).mock.calls[0][2];
    expect(saved.connection_ref).toEqual(connection);
    expect(saved.overrides).toEqual([]);
    expect(saved.triggers).toEqual(expect.arrayContaining([manual, ...configurationValue.settings.triggers]));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('keeps a separate ready binding and pinned source per scheduled capability on save', async () => {
    mount();
    await userEvent.click(await screen.findByRole('button', {name: 'Advanced settings', exact: true}));
    await screen.findByLabelText('Scheduled threat_model');
    expect(screen.getByLabelText('Schedule binding for threat_model')).toHaveValue('binding-model');
    expect(screen.getByLabelText('Schedule binding for code_review')).toHaveValue('binding-code');
    await userEvent.click(screen.getByRole('button', { name: 'Save advanced settings' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledWith('product-one', 'project-one', expect.objectContaining({
      triggers: [
        { trigger_id: 'trigger-threat', kind: 'schedule', enabled: true, capability: 'threat_model', binding_id: 'binding-model', source_refs: [documentSource], debounce_seconds: 0, schedule: '30 2 * * *' },
        { trigger_id: 'trigger-code', kind: 'schedule', enabled: true, capability: 'code_review', binding_id: 'binding-code', source_refs: [commitSource], debounce_seconds: 0, schedule: '15 3 * * *' },
      ],
    }), '"configuration-four"', undefined, undefined));
    expect(await screen.findByText(/Security setup saved/)).toBeInTheDocument();
  });
  it('saves an edited daily time from the run settings action without changing pinned sources', async () => {
    mount();
    await userEvent.click(await screen.findByRole('button', {name: 'Advanced settings', exact: true}));
    const input = await screen.findByLabelText('Daily UTC time for code_review');
    await userEvent.clear(input);
    await userEvent.type(input, '04:45');
    await userEvent.click(screen.getByRole('button', { name: 'Save run settings' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledTimes(1));
    expect(vi.mocked(saveSecurityConfiguration).mock.calls[0][2].triggers).toEqual(expect.arrayContaining([
      expect.objectContaining({ trigger_id: 'trigger-code', schedule: '45 4 * * *', binding_id: 'binding-code', source_refs: [commitSource] }),
    ]));
  });

});
