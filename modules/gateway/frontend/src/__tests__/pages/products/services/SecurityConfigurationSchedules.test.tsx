import { readSetupDraft } from '@/services/l5SetupAgent';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { listProductSources } from '@/services/products';
import SecurityConfiguration from '@/pages/products/services/SecurityConfiguration';
import { getSecurityConfiguration, getSecurityOptions, getSecurityContinuumBranches, listSecurityBindings, listSecurityRuns, saveSecurityConfiguration } from '@/services/l5Services';

vi.mock('@/services/l5SetupAgent', async importOriginal => ({ ...await importOriginal<typeof import('@/services/l5SetupAgent')>(), readSetupDraft: vi.fn() }));
vi.mock('@/services/l5Services', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/services/l5Services')>(),
  getSecurityConfiguration: vi.fn(), getSecurityOptions: vi.fn(),
  getSecurityContinuumBranches: vi.fn(),
  listSecurityBindings: vi.fn(), listSecurityRuns: vi.fn(), saveSecurityConfiguration: vi.fn(),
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
    vi.mocked(listSecurityRuns).mockResolvedValue({ items: [] });
    vi.mocked(readSetupDraft).mockImplementation(async (_p, _j, capability) => ({ schema_version: 'l5.setup-autofill.v1', capability,
      revision: 0, values: {}, selection: null, options: [], profile_revision: 1, task: null, fields: [], runtime_ready: false, runtime_gaps: [] }));
    vi.mocked(listProductSources).mockResolvedValue({ items: [], next_cursor: null });
    vi.mocked(getSecurityOptions).mockResolvedValue(options as never);
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: configurationValue, etag: '"configuration-four"' } as never);
    vi.mocked(listSecurityBindings).mockResolvedValue({ items: [modelBinding, codeBinding] } as never);
    vi.mocked(saveSecurityConfiguration).mockImplementation(async (_p, _j, settings) => ({ value: { ...configurationValue, revision: 5, settings: { ...configurationValue.settings, ...settings } }, etag: '"configuration-five"' }) as never);
    vi.mocked(getSecurityContinuumBranches).mockResolvedValue({ source_connection_id: commitSource.source_connection_id,
      repository_id: commitSource.record_id, repository: 'example/app', default_branch: 'trunk',
      branches: [{ name: 'trunk', commit_sha: 'a'.repeat(40) }, { name: 'release/stable', commit_sha: 'b'.repeat(40) }], page: 1, next_page: null });
  });

  const card = (title: string) => screen.getByRole('region', { name: `${title} setup` });
  async function edit(title: string) {
    await screen.findByRole('region', { name: `${title} setup` });
    return within(card(title));
  }
  const savedSettings = () => vi.mocked(saveSecurityConfiguration).mock.calls.at(-1)![2];
  const save = async () => {
    await userEvent.click(screen.getByRole('button', { name: 'Save setup', exact: true }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalled());
  };

  it('shows shared AWS setup and three independent cards with attributed AWS descriptions', async () => {
    mount();
    await screen.findByRole('heading', { name: 'Shared AWS setup' });
    expect(screen.queryByLabelText('Assessment type')).not.toBeInTheDocument();
    expect(screen.queryByText(/Penetration testing/)).not.toBeInTheDocument();
    const common = screen.getByRole('combobox', { name: 'AWS account' });
    expect(common).toHaveValue('0');
    expect(common.compareDocumentPosition(card('Code vulnerabilities')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    for (const title of ['Code vulnerabilities', 'Threat modeling', 'Code scanning']) {
      expect(card(title)).toBeVisible();
      expect(within(card(title)).getByRole('link', { name: new RegExp(`AWS documentation for ${title}`) })).toHaveAttribute('href', expect.stringMatching(/^https:\/\/docs.aws.amazon.com\//));
      expect(card(title).querySelector('blockquote')).toHaveAttribute('cite');
    }
    expect(card('Threat modeling')).toHaveTextContent('architecture and identify security threats');
    expect(card('Threat modeling').querySelector('.security-capability-summary')).not.toHaveTextContent(/main|trunk|release/);
    expect(card('Code scanning')).toHaveTextContent('Custom requirement packs and native pull-request review comments are not configured here');
    expect(screen.queryByRole('spinbutton', { name: 'Run deadline (seconds)' })).not.toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: 'Save setup' })).toHaveLength(1);
    expect(screen.getByLabelText('Architecture input')).toBeVisible();
    expect(screen.getByLabelText('Repository', { exact: true })).toBeVisible();
    expect(screen.getByLabelText('Scan branch')).toBeVisible();
    expect(screen.getByLabelText('Daily UTC time for code_review')).toBeVisible();
    expect(screen.queryByText('Edit setup')).not.toBeInTheDocument();
  });

  it('keeps per-capability setup Tasks mounted and instructions separate from unsaved native edits', async () => {
    mount();
    const threat = await screen.findByRole('region', { name: 'Threat modeling setup' });
    const label = await within(threat).findByText('Set up with ADP Agent');
    await userEvent.click(label);
    await userEvent.type(within(threat).getByLabelText('Instructions for ADP Agent (optional)'), 'Inspect the design before proposing values');
    await edit('Code scanning');
    expect(within(threat).getByLabelText('Instructions for ADP Agent (optional)')).toHaveValue('Inspect the design before proposing values');
    expect(screen.queryByText(/You have unsaved changes/)).not.toBeInTheDocument();
    expect(readSetupDraft).toHaveBeenCalledWith('product-one', 'project-one', 'threat_model', expect.any(AbortSignal));
    expect(readSetupDraft).toHaveBeenCalledWith('product-one', 'project-one', 'code_review', expect.any(AbortSignal));
    expect(saveSecurityConfiguration).not.toHaveBeenCalled();
  });

  it('saves without changing any retained trigger or implicitly adopting the suggested default branch', async () => {
    mount(); await screen.findByRole('region', { name: 'Threat modeling setup' }); await save();
    expect(savedSettings().triggers).toEqual(configurationValue.settings.triggers);
    expect(savedSettings()).not.toHaveProperty('code_review_branch_selector');
    expect(savedSettings()).not.toHaveProperty('continuum_branch_selector');
    expect(savedSettings()).not.toHaveProperty('limits');
  });

  it('edits the code schedule without changing the threat schedule or creating a second manual trigger', async () => {
    mount(); await edit('Code scanning');
    await userEvent.clear(screen.getByLabelText('Daily UTC time for code_review'));
    await userEvent.type(screen.getByLabelText('Daily UTC time for code_review'), '04:45');
    await save();
    expect(savedSettings().triggers).toContainEqual(configurationValue.settings.triggers[0]);
    expect(savedSettings().triggers).toContainEqual({ ...configurationValue.settings.triggers[1], schedule: '45 4 * * *' });
    expect(savedSettings().triggers).toHaveLength(2);
  });

  it('keeps a separate manual source unchanged when only its capability schedule time is edited', async () => {
    const second = { ...commitSource, record_revision: 'different-reviewed-commit' };
    const manual = { trigger_id: 'manual-code', kind: 'manual', enabled: true, capability: 'code_review', binding_id: 'binding-code', source_refs: [second], debounce_seconds: 30 };
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options, sources: [...options.sources, second] } as never);
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configurationValue, settings: { ...configurationValue.settings,
      source_refs: [...configurationValue.settings.source_refs, second], triggers: [...configurationValue.settings.triggers, manual],
      code_review_branch_selector: { ...commitSource, record_type: 'repository_branch', record_revision: 'trunk' },
    } }, etag: '"configuration-four"' } as never);
    mount(); await edit('Code scanning');
    await userEvent.clear(screen.getByLabelText('Daily UTC time for code_review'));
    await userEvent.type(screen.getByLabelText('Daily UTC time for code_review'), '06:00'); await save();
    expect(savedSettings().triggers).toContainEqual(manual);
    expect(savedSettings().triggers).toContainEqual({ ...configurationValue.settings.triggers[1], schedule: '0 6 * * *' });
  });

  it('changes only one capability to on demand and retains its disabled schedule identity', async () => {
    mount(); await edit('Threat modeling');
    await userEvent.selectOptions(screen.getByLabelText('Run frequency for Threat modeling'), 'once'); await save();
    expect(savedSettings().triggers).toContainEqual({ ...configurationValue.settings.triggers[0], enabled: false });
    expect(savedSettings().triggers).toContainEqual(configurationValue.settings.triggers[1]);
    expect(savedSettings().triggers).toContainEqual(expect.objectContaining({ kind: 'manual', capability: 'threat_model', binding_id: 'binding-model', source_refs: [documentSource] }));
  });

  it('changes a threat document without overwriting the existing code manual trigger', async () => {
    const other = { ...documentSource, record_id: 'other-design', record_revision: '12' };
    const manual = { trigger_id: 'manual-code', kind: 'manual', enabled: true, capability: 'code_review', binding_id: 'binding-code', source_refs: [commitSource], debounce_seconds: 30 };
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options, sources: [...options.sources, other] } as never);
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configurationValue, settings: { ...configurationValue.settings, triggers: [...configurationValue.settings.triggers, manual] } }, etag: '"configuration-four"' } as never);
    mount(); await edit('Threat modeling');
    await userEvent.selectOptions(screen.getByLabelText('Architecture input'), '2'); await save();
    expect(savedSettings().source_refs).toContainEqual(other);
    expect(savedSettings().triggers).toContainEqual(manual);
    expect(savedSettings().triggers).toContainEqual(expect.objectContaining({ kind: 'manual', capability: 'threat_model', source_refs: [other] }));
    expect(savedSettings().triggers).toContainEqual(configurationValue.settings.triggers[1]);
  });

  it('retains separate code repositories, branches and manual identities through save and reload', async () => {
    const other = { ...commitSource, record_id: 'repo-two' };
    const selector = (ref: typeof commitSource, branch: string) => ({ ...ref, record_type: 'repository_branch', record_revision: branch });
    const manuals = [
      { trigger_id: 'manual-code', kind: 'manual', enabled: true, capability: 'code_review', binding_id: 'binding-code', source_refs: [commitSource], debounce_seconds: 30 },
      { trigger_id: 'manual-continuum', kind: 'manual', enabled: true, capability: 'vulnerability_remediation', binding_id: 'binding-code', source_refs: [other], debounce_seconds: 60 },
    ];
    const value = { ...configurationValue, settings: { ...configurationValue.settings, capabilities: ['code_review', 'vulnerability_remediation'],
      source_refs: [commitSource, other], triggers: manuals, code_review_branch_selector: selector(commitSource, 'trunk'), continuum_branch_selector: selector(other, 'release/stable') } };
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options, capabilities: ['code_review', 'vulnerability_remediation'], sources: [commitSource, other] } as never);
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value, etag: '"configuration-four"' } as never);
    vi.mocked(getSecurityContinuumBranches).mockImplementation(async (_p, _j, ref) => ({ source_connection_id: ref.source_connection_id, repository_id: ref.record_id, repository: 'example/' + ref.record_id,
      default_branch: 'trunk', branches: [{ name: 'trunk', commit_sha: 'a'.repeat(40) }, { name: 'release/stable', commit_sha: 'b'.repeat(40) }], page: 1, next_page: null }));
    vi.mocked(saveSecurityConfiguration).mockImplementation(async (_p, _j, settings) => ({ value: { ...value, settings: { ...value.settings, ...settings } }, etag: '"configuration-five"' }) as never);
    mount(); await edit('Code scanning'); await edit('Code vulnerabilities');
    await waitFor(() => expect(screen.getByLabelText('Scan branch')).toHaveValue('trunk'));
    expect(screen.getByLabelText('Scan and PR target branch')).toHaveValue('release/stable');
    await userEvent.selectOptions(screen.getByLabelText('Scan branch'), 'release/stable'); await save();
    expect(savedSettings().code_review_branch_selector).toEqual(selector(commitSource, 'release/stable'));
    expect(savedSettings()).not.toHaveProperty('continuum_branch_selector');
    expect(savedSettings().triggers).toEqual(manuals);
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...value, settings: { ...value.settings, ...savedSettings() } }, etag: '"configuration-five"' } as never);
    await userEvent.click(screen.getByRole('button', { name: 'Reload setup' }));
    await waitFor(() => expect(screen.getByLabelText('Scan branch')).toHaveValue('release/stable'));
    expect(screen.getByLabelText('Scan and PR target branch')).toHaveValue('release/stable');
    expect(screen.getByLabelText('Continuum repository')).toHaveValue(JSON.stringify([other.tenant_id, other.project_id, other.source_connection_id, other.record_id]));
    expect(screen.getByLabelText('Repository')).toHaveValue(JSON.stringify([commitSource.tenant_id, commitSource.project_id, commitSource.source_connection_id, commitSource.record_id]));
  });

  it('clears a branch selector explicitly when switching to a registered GitLab revision', async () => {
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options, capabilities: ['code_review'], registered_revision_sources: [commitSource] } as never);
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configurationValue, settings: { ...configurationValue.settings,
      capabilities: ['code_review'], code_review_branch_selector: { ...commitSource, record_type: 'repository_branch', record_revision: 'trunk' },
    } }, etag: '"configuration-four"' } as never);
    mount(); await edit('Code scanning');
    await userEvent.click(screen.getByRole('button', { name: 'Use registered revision' })); await save();
    expect(savedSettings().code_review_branch_selector).toBeNull();
    expect(getSecurityContinuumBranches).not.toHaveBeenCalled();
  });

  it('allows another capability to save when an untouched saved branch cannot be read', async () => {
    vi.mocked(getSecurityContinuumBranches).mockRejectedValue({ status: 503 });
    mount(); await edit('Threat modeling');
    await userEvent.clear(screen.getByLabelText('Daily UTC time for threat_model'));
    await userEvent.type(screen.getByLabelText('Daily UTC time for threat_model'), '05:00'); await save();
    expect(savedSettings().triggers).toContainEqual(configurationValue.settings.triggers[1]);
    expect(savedSettings()).not.toHaveProperty('code_review_branch_selector');
  });

  it('does not allow an unverified edited branch to be saved', async () => {
    mount(); await edit('Code scanning');
    await waitFor(() => expect(screen.getByLabelText('Scan branch')).toHaveValue('trunk'));
    await userEvent.selectOptions(screen.getByLabelText('Scan branch'), 'release/stable');
    vi.mocked(getSecurityContinuumBranches).mockRejectedValue({ status: 503 });
    await userEvent.click(within(card('Code scanning')).getByRole('button', { name: 'Reload branches' }));
    await within(card('Code scanning')).findByRole('alert');
    expect(screen.getByRole('button', { name: 'Save setup' })).toBeDisabled();
  });

  it('disables Security without changing saved schedules, source selection or branches', async () => {
    vi.mocked(getSecurityContinuumBranches).mockRejectedValue({ status: 503 });
    mount(); await screen.findByLabelText('Enable Security for this Product');
    await userEvent.click(screen.getByLabelText('Enable Security for this Product')); await save();
    expect(savedSettings()).toMatchObject({ enabled: false, triggers: configurationValue.settings.triggers });
  });

  it.each(['Code scanning', 'Threat modeling'])('disables only %s and preserves all trigger identities', async title => {
    mount(); await screen.findByLabelText(`Enable ${title}`);
    await userEvent.click(screen.getByLabelText(`Enable ${title}`)); await save();
    const capability = title === 'Code scanning' ? 'code_review' : 'threat_model';
    expect(savedSettings().triggers).toEqual(expect.arrayContaining(configurationValue.settings.triggers.map(t => t.capability === capability ? { ...t, enabled: false } : t)));
    expect(savedSettings().capabilities).not.toContain(capability);
  });

  it('does not choose among multiple workspaces for an unbound capability', async () => {
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configurationValue, settings: { ...configurationValue.settings, triggers: [] } }, etag: '"configuration-four"' } as never);
    mount(); await edit('Threat modeling');
    await userEvent.selectOptions(screen.getByLabelText('Architecture input'), '0'); await save();
    expect(savedSettings().triggers).toEqual([]);
  });

  it('retains an unbound architecture selection after saving and reloading without changing repository inputs', async () => {
    const other = { ...documentSource, record_id: 'other-design' };
    const initial = { ...configurationValue, settings: { ...configurationValue.settings, source_refs: [...options.sources, other], triggers: [] } };
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options, sources: [...options.sources, other] } as never);
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: initial, etag: '"configuration-four"' } as never);
    vi.mocked(listSecurityBindings).mockResolvedValue({ items: [] });
    vi.mocked(listSecurityRuns).mockResolvedValue({ items: [] });
    mount(); await edit('Threat modeling');
    await userEvent.selectOptions(screen.getByLabelText('Architecture input'), '2'); await save();
    expect(savedSettings().source_refs).toEqual([commitSource, other]);
    expect(savedSettings().triggers).toEqual([]);
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...initial, settings: { ...initial.settings, ...savedSettings() } }, etag: '"configuration-five"' } as never);
    await userEvent.click(screen.getByRole('button', { name: 'Reload setup' }));
    await waitFor(() => expect(screen.getByLabelText('Architecture input')).toHaveValue('2'));
  });

  it('saves a first setup using unique Product defaults before a workspace or integration exists', async () => {
    vi.mocked(getSecurityConfiguration).mockRejectedValue({ status: 404 });
    vi.mocked(listSecurityBindings).mockResolvedValue({ items: [] });
    vi.mocked(listSecurityRuns).mockResolvedValue({ items: [] });
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options, capabilities: ['vulnerability_remediation'] } as never);
    mount(); await screen.findByLabelText('Enable Code vulnerabilities');
    expect(screen.getByLabelText('AWS account')).toHaveValue('0');
    expect(screen.getByLabelText('AWS region')).toHaveValue('us-east-1');
    await userEvent.click(screen.getByLabelText('Enable Code vulnerabilities'));
    await waitFor(() => expect(screen.getByLabelText('Scan and PR target branch')).toHaveValue('trunk')); await save();
    expect(savedSettings()).toMatchObject({ capabilities: ['vulnerability_remediation'], connection_ref: connection, region: 'us-east-1', triggers: [], continuum_branch_selector: expect.objectContaining({ record_revision: 'trunk' }) });
    expect(savedSettings()).not.toHaveProperty('continuum');
  });

  it('shows a schedule validation error in its own card and keeps other fields editable', async () => {
    mount(); await edit('Threat modeling');
    await userEvent.clear(screen.getByLabelText('Daily UTC time for threat_model'));
    await userEvent.click(screen.getByRole('button', { name: 'Save setup' }));
    expect(within(card('Threat modeling')).getByRole('alert')).toHaveTextContent('A daily schedule needs');
    expect(saveSecurityConfiguration).not.toHaveBeenCalled();
    expect(screen.getByLabelText('Enable Code scanning')).toBeEnabled();
  });

  it('keeps rescan off by default and saves its explicit choice with the current ETag', async () => {
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options, capabilities: ['vulnerability_remediation'] } as never);
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configurationValue, settings: { ...configurationValue.settings, capabilities: ['vulnerability_remediation'], triggers: [] } }, etag: '"configuration-four"' } as never);
    mount(); const fields = await edit('Code vulnerabilities');
    expect(fields.getByLabelText('Run a Continuum verification rescan after each repair')).not.toBeChecked();
    await userEvent.click(fields.getByLabelText('Run a Continuum verification rescan after each repair')); await save();
    expect(savedSettings().continuum_auto_rescan).toBe(true);
    expect(vi.mocked(saveSecurityConfiguration).mock.calls[0][3]).toBe('"configuration-four"');
    expect(savedSettings()).not.toHaveProperty('limits');
  });

  it('preserves multi-source schedules and reordered reference fields on unrelated saves', async () => {
    const reversed = <T extends object,>(ref: T): T => Object.fromEntries(Object.entries(ref).reverse()) as T;
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configurationValue, settings: { ...configurationValue.settings,
      source_refs: configurationValue.settings.source_refs.map(reversed), connection_ref: reversed(connection),
      triggers: configurationValue.settings.triggers.map(t => ({ ...t, source_refs: t.source_refs.map(reversed) })),
    } }, etag: '"configuration-four"' } as never);
    mount(); await screen.findByLabelText('AWS account'); await save();
    expect(savedSettings().overrides).toEqual([]);
    expect(savedSettings().triggers).toEqual(configurationValue.settings.triggers);
  });
});
