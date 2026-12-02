import { listProductAws } from '@/services/productAws';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import ProductProfileSections from '@/pages/products/ProductProfileSections';
import { apiClient } from '@/services/api';
import { getInsightSourcesStatus } from '@/services/insightsEvents';
vi.mock('@/services/insightsEvents', () => ({ getInsightSourcesStatus: vi.fn() }));
import { getInsightsPolicy, getSharedProductProfile, putInsightsPolicy, updateSharedProductProfile, type InsightsPolicy, type SharedProductProfile } from '@/services/products';

vi.mock('@/services/products', async original => ({ ...await original<typeof import('@/services/products')>(), getSharedProductProfile: vi.fn(), updateSharedProductProfile: vi.fn(), getInsightsPolicy: vi.fn(), putInsightsPolicy: vi.fn() }));
vi.mock('@/pages/products/ProductSources', () => ({ default: ({ projectId, intent, onSaved }: { projectId: string; intent?: string; onSaved: () => void }) => <><p>Connections for {projectId}{intent && ` (${intent})`}</p>{intent === 'github' && <button onClick={onSaved}>Finish repository addition</button>}</> }));
vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), post: vi.fn() } }));
const fixture: SharedProductProfile = {
  product_id: 'product', revision: 7, base_project_id: 'base', can_edit: true, not_applicable: [], knowledge_count: 2,
  resources: [
    { id: 'repo', kind: 'repository', provider: 'github', label: 'example/product', namespace: 'org', native_id: 'repo', purpose: 'product_code', default: false, bindings: [{ id: 'binding', project_id: 'base', status: 'degraded', generation: 1, revision: 2, relationship_revision: 1 }] },
    { id: 'account', kind: 'environment', provider: 'aws', label: 'Shared account', namespace: 'account', native_id: 'region', bindings: [] },
  ],
  environments: [{ id: 'dev', name: 'Dev', environment_class: 'development', resource_id: 'account', deployment_target: 'cluster/dev' }],
  completion: { completed: 4, applicable: 5, percentage: 80, sections: [{ id: 'repositories', status: 'complete' }, { id: 'backlog', status: 'missing' }, { id: 'knowledge', status: 'complete' }] },
};
const props = { productId: 'product', projectId: 'launch', revision: 7, projects: { base: 'Base', launch: 'Launch' }, isOwner: true, onSaved: vi.fn(), children: <section id="product-details">Product details</section> };
const mount = () => render(<MemoryRouter><ProductProfileSections {...props} /></MemoryRouter>);
const insights: InsightsPolicy = {
  product_id: 'product', project_id: 'launch', enabled: false, revision: 0, interval_seconds: 600,
  feeds: [], setup_gaps: [], sources: [{ feed: 'jira', binding_id: 'source-one', binding_generation: 1, status: 'healthy' }],
};
vi.mock('@/services/productAws', () => ({ listProductAws: vi.fn(), productAwsSetup: vi.fn(), productAwsTrust: vi.fn(), shareProductAws: vi.fn() }));
beforeEach(() => {
  vi.resetAllMocks(); vi.mocked(getInsightSourcesStatus).mockResolvedValue({ schema_version: 'insights-sources-status/1.0', product_id: 'product', project_id: 'launch', enabled: false, sources: [] }); vi.mocked(listProductAws).mockResolvedValue([]);
  vi.mocked(getSharedProductProfile).mockResolvedValue(structuredClone(fixture));
  vi.mocked(updateSharedProductProfile).mockResolvedValue({ revision: 8 } as never);
  vi.mocked(apiClient.get).mockResolvedValue({ status: 'disabled' });
  vi.mocked(getInsightsPolicy).mockResolvedValue(structuredClone(insights));
  vi.mocked(putInsightsPolicy).mockResolvedValue({ ...insights, enabled: true, revision: 1 });
});
afterEach(() => { vi.unstubAllGlobals(); });

describe('Shared Product Profile', () => {
  it('opens GitLab directly from repositories for a read-only viewer without expanding advanced settings', async () => {
    vi.mocked(getSharedProductProfile).mockResolvedValue({ ...fixture, can_edit: false });
    vi.mocked(apiClient.get).mockResolvedValue({ status: 'ready', can_create: false, message: 'Ready' });
    vi.mocked(apiClient.post).mockResolvedValue({ redirect_url: 'https://gitlab.example.test/users/auth/jwt/callback?jwt=fixture' });
    const assign = vi.fn();
    vi.stubGlobal('location', { assign });
    mount();
    await screen.findByText('4 of 5 sections complete');
    const repositories = within(screen.getByRole('region', { name: 'Code repositories' }));
    const open = repositories.getByRole('button', { name: 'Open GitLab' });
    await waitFor(() => expect(open).toBeEnabled());
    expect(open).toBeVisible();
    expect(repositories.getByRole('button', { name: 'Add repository' })).toBeDisabled();
    expect(screen.getByText('Other tools and advanced settings').closest('details')).not.toHaveAttribute('open');
    expect(screen.getByRole('button', { name: 'Manage connections' })).toHaveAttribute('aria-expanded', 'false');
    expect(apiClient.get).toHaveBeenCalledWith('/v1/products/product/gitlab');
    expect(apiClient.post).not.toHaveBeenCalled();
    await userEvent.click(open);
    await waitFor(() => expect(assign).toHaveBeenCalledExactlyOnceWith('https://gitlab.example.test/users/auth/jwt/callback?jwt=fixture'));
    expect(apiClient.post).toHaveBeenCalledExactlyOnceWith('/v1/products/product/gitlab/launch');
  });

  it('omits the repositories GitLab action when the optional module is disabled', async () => {
    mount();
    await screen.findByText('4 of 5 sections complete');
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Open GitLab' })).not.toBeInTheDocument());
    expect(apiClient.get).toHaveBeenCalledWith('/v1/products/product/gitlab');
    expect(apiClient.post).not.toHaveBeenCalled();
  });

  it('uses product scope, retains completion with degraded health, and opens shared Knowledge and Base connections', async () => {
    mount();
    expect(await screen.findByText('4 of 5 sections complete')).toBeVisible();
    expect(screen.getByRole('progressbar', { name: 'Profile completion' })).toHaveValue(80);
    expect(screen.getByRole('link', { name: 'Backlog · Add details' })).toHaveAttribute('href', '#product-backlog');
    expect(screen.getByText('Connection: needs verification')).toBeVisible();
    expect(screen.getByRole('link', { name: 'Open Knowledge' })).toHaveAttribute('href', '/products/product/projects/launch/knowledge');
    expect(getSharedProductProfile).toHaveBeenCalledWith('product');
    await userEvent.click(screen.getByText('Other tools and advanced settings'));
    await userEvent.click(screen.getByRole('button', { name: 'Manage connections' }));
    expect(screen.getByText('Connections for base')).toBeVisible();
  });

  it('offers repository providers directly and adds AWS through the Base project', async () => {
    mount(); await screen.findByText('4 of 5 sections complete');
    expect(screen.queryByRole('button', { name: 'Add connection' })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Add repository' }));
    const dialog = screen.getByRole('dialog', { name: 'Add repository' });
    expect(within(dialog).getByRole('button', { name: /ADP GitLab/ })).toBeVisible();
    await userEvent.click(within(dialog).getByRole('button', { name: /GitHub/ }));
    expect(screen.getByText('Connections for base (github)')).toBeVisible();
    expect(screen.queryByRole('combobox', { name: 'Project using these connections' })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Done' }));
    expect(screen.getByText('AWS accounts & access').closest('details')).not.toHaveAttribute('open');
    await userEvent.click(screen.getByText('AWS accounts & access'));
    await userEvent.click(screen.getByRole('button', { name: 'Add AWS account' }));
    expect(screen.getByRole('dialog', { name: 'Add AWS account' })).toBeVisible();
    expect(screen.getByText('Connections for base (aws)')).toBeVisible();
  });

  it('disables additions when the shared Profile is read-only', async () => {
    vi.mocked(getSharedProductProfile).mockResolvedValue({ ...fixture, can_edit: false });
    mount(); await screen.findByText('4 of 5 sections complete');
    expect(screen.getByRole('button', { name: 'Add repository' })).toBeDisabled();
    await userEvent.click(screen.getByText('AWS accounts & access'));
    expect(screen.getByRole('button', { name: 'Add AWS account' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Add backlog link' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Add plan link' })).toBeDisabled();
    expect(screen.getByRole('region', { name: 'Engineering Insights collection' })).toBeVisible();
    expect(screen.queryByText('Collection settings')).not.toBeInTheDocument();
    expect(getInsightsPolicy).not.toHaveBeenCalled();
  });

  it('does not fetch owner policy for a non-owner who can edit the shared Profile', async () => {
    render(<MemoryRouter><ProductProfileSections {...props} isOwner={false} /></MemoryRouter>);
    expect(await screen.findByText('4 of 5 sections complete')).toBeVisible();
    expect(screen.getByRole('region', { name: 'Engineering Insights collection' })).toBeVisible();
    expect(screen.queryByText('Collection settings')).not.toBeInTheDocument();
    expect(getInsightsPolicy).not.toHaveBeenCalled();
  });

  it('saves owner-selected feeds and interval with the policy revision, not the Profile revision', async () => {
    mount();
    const panel = await screen.findByRole('region', { name: 'Engineering Insights collection' });
    await userEvent.click(within(panel).getByText('Collection settings'));
    await within(panel).findByRole('checkbox', { name: 'Backlog' });
    expect(getInsightsPolicy).toHaveBeenCalledWith('product', 'launch');
    await userEvent.click(within(panel).getByRole('checkbox', { name: 'Enable automatic collection' }));
    await userEvent.click(within(panel).getByRole('checkbox', { name: 'Backlog' }));
    await userEvent.clear(within(panel).getByRole('spinbutton', { name: 'Check for new activity every (minutes)' }));
    await userEvent.type(within(panel).getByRole('spinbutton', { name: 'Check for new activity every (minutes)' }), '5');
    await userEvent.click(within(panel).getByRole('button', { name: 'Save collection settings' }));
    await waitFor(() => expect(putInsightsPolicy).toHaveBeenCalledWith('product', 'launch', {
      expected_revision: 0, enabled: true, feeds: [{ feed: 'jira', binding_id: 'source-one', binding_generation: 1, mode: 'backlog.issue_snapshot.v1' }], interval_seconds: 300,
    }));
    expect(await within(panel).findByText('Collection settings saved.')).toBeVisible();
  });

  it('selects independent story and pipeline feeds on one repository', async () => {
    vi.mocked(getInsightsPolicy).mockResolvedValue({
      ...insights, sources: [{ feed: 'github', binding_id: 'repository-one', binding_generation: 2, status: 'healthy' }],
    });
    mount();
    const panel = await screen.findByRole('region', { name: 'Engineering Insights collection' });
    await userEvent.click(within(panel).getByText('Collection settings'));
    await userEvent.click(await within(panel).findByRole('checkbox', { name: 'Issues and pull requests' }));
    await userEvent.click(within(panel).getByRole('checkbox', { name: 'CI pipelines' }));
    await userEvent.click(within(panel).getByRole('button', { name: 'Save collection settings' }));
    await waitFor(() => expect(putInsightsPolicy).toHaveBeenCalledWith('product', 'launch', {
      expected_revision: 0, enabled: false, interval_seconds: 600, feeds: [
        { feed: 'github', binding_id: 'repository-one', binding_generation: 2, mode: 'repository.story_history.v1' },
        { feed: 'github', binding_id: 'repository-one', binding_generation: 2, mode: 'pipeline.runs.v1' },
      ],
    }));
  });

  it('shows missing source access and refreshes a conflicting revision before another save', async () => {
    const current = { ...insights, revision: 2, enabled: true, setup_gaps: [{ binding_id: 'source-one', reason: 'credential_or_scope_unavailable' }] };
    vi.mocked(getInsightsPolicy).mockResolvedValueOnce(current).mockResolvedValueOnce({ ...current, revision: 3 });
    vi.mocked(putInsightsPolicy).mockRejectedValueOnce({ status: 409 });
    mount();
    const panel = await screen.findByRole('region', { name: 'Engineering Insights collection' });
    await userEvent.click(within(panel).getByText('Collection settings'));
    expect(await within(panel).findByText(/Credential or source access is unavailable/)).toBeVisible();
    await userEvent.click(within(panel).getByRole('button', { name: 'Save collection settings' }));
    expect(await within(panel).findByRole('alert')).toHaveTextContent('Review the current settings');
    expect(getInsightsPolicy).toHaveBeenCalledTimes(2);
    expect(within(panel).getByRole('checkbox', { name: 'Enable automatic collection' })).toBeChecked();
  });

  it('keeps an unlinked selected source visible so the owner can remove it', async () => {
    vi.mocked(getInsightsPolicy).mockResolvedValue({
      ...insights, revision: 4, feeds: [{ feed: 'jira', binding_id: 'source-one', binding_generation: 1 }],
      sources: [], setup_gaps: [{ binding_id: 'source-one', reason: 'source_unlinked' }],
    });
    mount();
    const panel = await screen.findByRole('region', { name: 'Engineering Insights collection' });
    await userEvent.click(within(panel).getByText('Collection settings'));
    const stale = await within(panel).findByRole('checkbox', { name: /no longer available/ });
    expect(stale).toBeChecked();
    await userEvent.click(stale);
    await userEvent.click(within(panel).getByRole('button', { name: 'Save collection settings' }));
    await waitFor(() => expect(putInsightsPolicy).toHaveBeenCalledWith('product', 'launch', {
      expected_revision: 4, enabled: false, feeds: [], interval_seconds: 600,
    }));
  });

  it('reveals a newly added repository beyond the initial eight and clears a previous search', async () => {
    const resources = Array.from({ length: 9 }, (_, index) => ({ ...fixture.resources[0], id: `repo-${index}`, label: `example/existing-${index}` }));
    vi.mocked(getSharedProductProfile).mockResolvedValue({ ...fixture, resources });
    mount(); await screen.findByText('example/existing-0');
    expect(screen.queryByText('example/existing-8')).not.toBeInTheDocument();
    await userEvent.type(screen.getByRole('textbox', { name: 'Find a repository' }), 'existing-0');
    await userEvent.click(screen.getByRole('button', { name: 'Add repository' }));
    await userEvent.click(screen.getByRole('button', { name: /GitHub/ }));
    vi.mocked(getSharedProductProfile).mockResolvedValue({ ...fixture, resources: [...resources, { ...fixture.resources[0], id: 'new', label: 'example/new-repository' }] });
    await userEvent.click(screen.getByRole('button', { name: 'Finish repository addition' }));
    await userEvent.click(screen.getByRole('button', { name: 'Done' }));
    expect(await screen.findByText('example/new-repository')).toBeVisible();
    expect(screen.getByRole('textbox', { name: 'Find a repository' })).toHaveValue('');
  });

  it('saves repository purpose and default in one product-level write', async () => {
    mount();
    const repositories = await screen.findByRole('region', { name: 'Code repositories' });
    await screen.findByText('example/product');
    await userEvent.click(within(repositories).getByRole('button', { name: 'Edit' }));
    await userEvent.click(screen.getByRole('checkbox', { name: 'Default code repository' }));
    await userEvent.click(screen.getByRole('button', { name: 'Save repository' }));
    await waitFor(() => expect(updateSharedProductProfile).toHaveBeenCalledWith('product', 7, { repositories: { repo: { purpose: 'product_code', label: 'example/product' } }, default_repository: 'repo' }, expect.any(String)));
  });

  it('adds a production environment on the existing Dev account with a separate target', async () => {
    mount(); await screen.findByText('4 of 5 sections complete');
    await userEvent.click(screen.getByRole('button', { name: 'Add environment' }));
    await userEvent.type(screen.getByRole('textbox', { name: 'Name' }), 'Prod');
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Type' }), 'production');
    await userEvent.click(screen.getByText('Infrastructure (optional)'));
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Default account or deployment application' }), 'account');
    await userEvent.type(screen.getByRole('textbox', { name: 'Deployment target (optional)' }), 'cluster/prod');
    await userEvent.click(screen.getByRole('button', { name: 'Save environment' }));
    await waitFor(() => expect(updateSharedProductProfile).toHaveBeenCalled());
    const patch = vi.mocked(updateSharedProductProfile).mock.calls[0][2];
    expect(Object.values(patch.environments!)).toEqual([{ name: 'Prod', environment_class: 'production', resource_id: 'account', deployment_target: 'cluster/prod' }]);
  });

  it('creates a shared product environment without requiring an account or repository', async () => {
    vi.mocked(getSharedProductProfile).mockResolvedValue({ ...fixture, resources: [], environments: [] });
    mount(); await screen.findByText('4 of 5 sections complete');
    await userEvent.click(screen.getByRole('button', { name: 'Add environment' }));
    await userEvent.type(screen.getByRole('textbox', { name: 'Name' }), 'Production');
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Type' }), 'production');
    await userEvent.click(screen.getByRole('button', { name: 'Save environment' }));
    await waitFor(() => expect(updateSharedProductProfile).toHaveBeenCalled());
    expect(Object.values(vi.mocked(updateSharedProductProfile).mock.calls[0][2].environments!)[0]).toEqual({ name: 'Production', environment_class: 'production', resource_id: null, deployment_target: '' });
  });

  it('excludes optional sections without discarding saved resources', async () => {
    mount(); await screen.findByText('4 of 5 sections complete');
    await userEvent.click(within(screen.getByRole('region', { name: 'Backlog' })).getByRole('button', { name: 'Mark not applicable' }));
    expect(updateSharedProductProfile).toHaveBeenCalledWith('product', 7, { not_applicable: ['backlog'] }, expect.any(String));
  });

  it('retries an uncertain save with the original receipt and patch', async () => {
    vi.mocked(updateSharedProductProfile).mockRejectedValueOnce(new Error('response lost')).mockResolvedValueOnce({ revision: 8 } as never);
    mount(); await screen.findByText('4 of 5 sections complete');
    await userEvent.click(within(screen.getByRole('region', { name: 'Backlog' })).getByRole('button', { name: 'Mark not applicable' }));
    await userEvent.click(await screen.findByRole('button', { name: 'Check save status' }));
    await waitFor(() => expect(updateSharedProductProfile).toHaveBeenCalledTimes(2));
    expect(vi.mocked(updateSharedProductProfile).mock.calls[1]).toEqual(vi.mocked(updateSharedProductProfile).mock.calls[0]);
  });

  it.each(['backlog', 'plan'] as const)('adds labelled Jira, GitHub and GitLab %s links without requiring a connection', async kind => {
    const user = userEvent.setup();
    const field = kind === 'backlog' ? 'backlog_links' : 'plan_links';
    const title = kind === 'backlog' ? 'Backlog link' : 'Plan link';
    const state: SharedProductProfile = structuredClone({ ...fixture, [field]: [] });
    vi.mocked(updateSharedProductProfile).mockImplementation(async (_product, _revision, patch) => {
      state[field]!.push(...Object.entries(patch[field]!).map(([id, link]) => ({ id, ...link! })));
      state.revision++;
      vi.mocked(getSharedProductProfile).mockResolvedValue(structuredClone(state));
      return { revision: state.revision } as never;
    });
    mount(); await screen.findByText('4 of 5 sections complete');
    for (const [provider, label, url] of [
      ['jira', 'Support', 'https://jira.example.test/projects/SUP'],
      ['github', 'Engineering', 'https://github.example.test/orgs/example/projects/1'],
      ['gitlab', 'Platform', 'https://gitlab.example.test/example/platform/-/boards'],
    ]) {
      await user.click(screen.getByRole('button', { name: `Add ${kind} link` }));
      const dialog = within(screen.getByRole('dialog', { name: title }));
      expect(within(dialog.getByRole('combobox', { name: 'Source' })).getAllByRole('option').map(option => option.textContent)).toEqual(['Jira', kind === 'backlog' ? 'GitHub Projects' : 'GitHub', 'GitLab']);
      await user.type(dialog.getByRole('textbox', { name: 'Name' }), label);
      await user.selectOptions(dialog.getByRole('combobox', { name: 'Source' }), provider);
      await user.click(dialog.getByRole('textbox', { name: 'Link' }));
      await user.paste(url);
      await user.click(dialog.getByRole('button', { name: `Save ${kind} link` }));
      const link = await screen.findByRole('link', { name: label });
      expect(link).toHaveAttribute('href', url);
      expect(link).toHaveAttribute('rel', 'noopener noreferrer');
      const call = vi.mocked(updateSharedProductProfile).mock.lastCall!;
      expect(call[0]).toBe('product');
      expect(Object.values(call[2][field]!)).toEqual([{ label, provider, url }]);
      expect(Object.keys(call[2])).toEqual([field]);
    }
    for (const name of ['Support', 'Engineering', 'Platform']) expect(screen.getByRole('link', { name })).toBeVisible();
  });

  it('shows several labelled links beside connected backlogs and removes only the selected link', async () => {
    const backlog_links = [
      { id: 'engineering', label: 'Engineering', provider: 'github' as const, url: 'https://github.example.test/orgs/example/projects/1' },
      { id: 'support', label: 'Support', provider: 'jira' as const, url: 'https://jira.example.test/projects/SUP' },
    ];
    const tracker = { ...fixture.resources[0], id: 'tracker', kind: 'tracker', provider: 'atlassian-mcp', label: 'Connected Jira board' };
    vi.mocked(getSharedProductProfile).mockResolvedValue({ ...fixture, backlog_links, resources: [...fixture.resources, tracker] });
    mount(); await screen.findByRole('link', { name: 'Engineering' });
    const backlog = within(screen.getByRole('region', { name: 'Backlog' }));
    expect(backlog.getByRole('link', { name: 'Support' })).toBeVisible();
    expect(backlog.getByText('GitHub Projects')).toBeVisible();
    expect(backlog.getByText('Connected Jira board')).toBeVisible();
    await userEvent.click(backlog.getByRole('button', { name: 'Edit Support' }));
    const dialog = within(screen.getByRole('dialog', { name: 'Backlog link' }));
    expect(dialog.getByRole('textbox', { name: 'Name' })).toHaveValue('Support');
    await userEvent.click(dialog.getByRole('button', { name: 'Remove link' }));
    expect(updateSharedProductProfile).toHaveBeenCalledTimes(1);
    expect(updateSharedProductProfile).toHaveBeenCalledWith('product', 7, { backlog_links: { support: null } }, expect.any(String));
  });

  it.each(['backlog', 'plan'] as const)('keeps %s edits and retries the original write when its result is uncertain', async kind => {
    vi.mocked(updateSharedProductProfile).mockRejectedValueOnce(new Error('response lost')).mockResolvedValueOnce({ revision: 8 } as never);
    mount(); await screen.findByText('4 of 5 sections complete');
    await userEvent.click(screen.getByRole('button', { name: `Add ${kind} link` }));
    const dialog = within(screen.getByRole('dialog', { name: kind === 'backlog' ? 'Backlog link' : 'Plan link' }));
    await userEvent.type(dialog.getByRole('textbox', { name: 'Name' }), 'Platform');
    await userEvent.selectOptions(dialog.getByRole('combobox', { name: 'Source' }), 'gitlab');
    await userEvent.type(dialog.getByRole('textbox', { name: 'Link' }), 'https://gitlab.example.test/example/platform/-/issues');
    await userEvent.click(dialog.getByRole('button', { name: `Save ${kind} link` }));
    expect(await dialog.findByRole('button', { name: 'Check save status' })).toBeEnabled();
    expect(dialog.getByRole('textbox', { name: 'Name' })).toBeDisabled();
    expect(dialog.getByRole('combobox', { name: 'Source' })).toHaveValue('gitlab');
    expect(dialog.getByRole('button', { name: 'Cancel' })).toBeDisabled();
    await userEvent.click(dialog.getByRole('button', { name: 'Check save status' }));
    await waitFor(() => expect(updateSharedProductProfile).toHaveBeenCalledTimes(2));
    expect(vi.mocked(updateSharedProductProfile).mock.calls[1]).toEqual(vi.mocked(updateSharedProductProfile).mock.calls[0]);
  });

  it.each(['backlog', 'plan'] as const)('rejects a credential-bearing %s URL before saving', async kind => {
    mount(); await screen.findByText('4 of 5 sections complete');
    await userEvent.click(screen.getByRole('button', { name: `Add ${kind} link` }));
    const dialog = within(screen.getByRole('dialog', { name: kind === 'backlog' ? 'Backlog link' : 'Plan link' }));
    await userEvent.type(dialog.getByRole('textbox', { name: 'Name' }), 'Support');
    await userEvent.type(dialog.getByRole('textbox', { name: 'Link' }), 'https://user:secret@jira.example.test/board');
    await userEvent.click(dialog.getByRole('button', { name: `Save ${kind} link` }));
    expect(dialog.getByRole('alert')).toHaveTextContent('Enter an HTTPS link without embedded credentials.');
    expect(updateSharedProductProfile).not.toHaveBeenCalled();
  });

  it('edits and removes a plan independently of backlogs, and cancels without saving', async () => {
    const plan = { id: 'release', label: 'Release 2.0', provider: 'gitlab' as const, url: 'https://gitlab.example.test/example/platform/-/milestones/2' };
    const state = { ...structuredClone(fixture), plan_links: [plan], backlog_links: [{ ...plan, provider: 'jira' as const, url: 'https://jira.example.test/projects/REL' }] };
    vi.mocked(getSharedProductProfile).mockResolvedValue(state);
    mount(); await screen.findByText('4 of 5 sections complete');
    expect(screen.getByRole('link', { name: 'Plans & timelines' })).toHaveAttribute('href', '#product-plans');
    const plans = within(screen.getByRole('region', { name: 'Plans & timelines' }));
    const backlog = within(screen.getByRole('region', { name: 'Backlog', exact: true }));
    await userEvent.click(plans.getByRole('button', { name: 'Edit Release 2.0' }));
    let dialog = within(screen.getByRole('dialog', { name: 'Plan link' }));
    expect(dialog.getByRole('combobox', { name: 'Source' })).toHaveValue('gitlab');
    await userEvent.clear(dialog.getByRole('textbox', { name: 'Link' }));
    await userEvent.type(dialog.getByRole('textbox', { name: 'Link' }), 'https://gitlab.example.test/example/platform/-/milestones/3');
    await userEvent.click(dialog.getByRole('button', { name: 'Save plan link' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(updateSharedProductProfile).toHaveBeenCalledTimes(1);
    expect(updateSharedProductProfile).toHaveBeenLastCalledWith('product', 7, {
      plan_links: { release: { label: 'Release 2.0', provider: 'gitlab', url: 'https://gitlab.example.test/example/platform/-/milestones/3' } },
    }, expect.any(String));
    expect(backlog.getByRole('link', { name: 'Release 2.0' })).toHaveAttribute('href', 'https://jira.example.test/projects/REL');
    await userEvent.click(plans.getByRole('button', { name: 'Edit Release 2.0' }));
    dialog = within(screen.getByRole('dialog', { name: 'Plan link' }));
    await userEvent.click(dialog.getByRole('button', { name: 'Remove link' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(updateSharedProductProfile).toHaveBeenCalledTimes(2);
    expect(updateSharedProductProfile).toHaveBeenLastCalledWith('product', 7, { plan_links: { release: null } }, expect.any(String));
    await userEvent.click(plans.getByRole('button', { name: 'Add plan link' }));
    await userEvent.click(within(screen.getByRole('dialog', { name: 'Plan link' })).getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(updateSharedProductProfile).toHaveBeenCalledTimes(2);
  });
});
