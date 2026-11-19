import { listProductAws } from '@/services/productAws';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import ProductProfileSections from '@/pages/products/ProductProfileSections';
import { getSharedProductProfile, updateSharedProductProfile, type SharedProductProfile } from '@/services/products';

vi.mock('@/services/products', async original => ({ ...await original<typeof import('@/services/products')>(), getSharedProductProfile: vi.fn(), updateSharedProductProfile: vi.fn() }));
vi.mock('@/pages/products/ProductSources', () => ({ default: ({ projectId, intent, onSaved }: { projectId: string; intent?: string; onSaved: () => void }) => <><p>Connections for {projectId}{intent && ` (${intent})`}</p>{intent === 'github' && <button onClick={onSaved}>Finish repository addition</button>}</> }));
vi.mock('@/pages/products/ProductGitlabHome', () => ({ default: () => null }));
const fixture: SharedProductProfile = {
  product_id: 'product', revision: 7, base_project_id: 'base', can_edit: true, not_applicable: [], knowledge_count: 2,
  resources: [
    { id: 'repo', kind: 'repository', provider: 'github', label: 'example/product', namespace: 'org', native_id: 'repo', purpose: 'product_code', default: false, bindings: [{ id: 'binding', project_id: 'base', status: 'degraded', generation: 1, revision: 2, relationship_revision: 1 }] },
    { id: 'account', kind: 'environment', provider: 'aws', label: 'Shared account', namespace: 'account', native_id: 'region', bindings: [] },
  ],
  environments: [{ id: 'dev', name: 'Dev', environment_class: 'development', resource_id: 'account', deployment_target: 'cluster/dev' }],
  completion: { completed: 4, applicable: 5, percentage: 80, sections: [{ id: 'repositories', status: 'complete' }, { id: 'backlog', status: 'missing' }, { id: 'knowledge', status: 'complete' }] },
};
const props = { productId: 'product', projectId: 'launch', revision: 7, projects: { base: 'Base', launch: 'Launch' }, onSaved: vi.fn(), children: <section id="product-details">Product details</section> };
const mount = () => render(<MemoryRouter><ProductProfileSections {...props} /></MemoryRouter>);
vi.mock('@/services/productAws', () => ({ listProductAws: vi.fn(), productAwsSetup: vi.fn(), productAwsTrust: vi.fn(), shareProductAws: vi.fn() }));
beforeEach(() => {
  vi.resetAllMocks(); vi.mocked(listProductAws).mockResolvedValue([]);
  vi.mocked(getSharedProductProfile).mockResolvedValue(structuredClone(fixture));
  vi.mocked(updateSharedProductProfile).mockResolvedValue({ revision: 8 } as never);
});

describe('Shared Product Profile', () => {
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
    await userEvent.click(screen.getByRole('button', { name: 'Add AWS account' }));
    expect(screen.getByRole('dialog', { name: 'Add AWS account' })).toBeVisible();
    expect(screen.getByText('Connections for base (aws)')).toBeVisible();
  });

  it('disables additions when the shared Profile is read-only', async () => {
    vi.mocked(getSharedProductProfile).mockResolvedValue({ ...fixture, can_edit: false });
    mount(); await screen.findByText('4 of 5 sections complete');
    expect(screen.getByRole('button', { name: 'Add repository' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Add AWS account' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Add backlog link' })).toBeDisabled();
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
    await userEvent.type(screen.getByRole('textbox', { name: 'Deployment target (optional)' }), 'cluster/prod');
    await userEvent.click(screen.getByRole('button', { name: 'Save environment' }));
    await waitFor(() => expect(updateSharedProductProfile).toHaveBeenCalled());
    const patch = vi.mocked(updateSharedProductProfile).mock.calls[0][2];
    expect(Object.values(patch.environments!)).toEqual([{ name: 'Prod', environment_class: 'production', resource_id: 'account', deployment_target: 'cluster/prod' }]);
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

  it('adds labelled Jira, GitHub and GitLab links without requiring a connection', async () => {
    const state: SharedProductProfile = structuredClone({ ...fixture, backlog_links: [] });
    vi.mocked(updateSharedProductProfile).mockImplementation(async (_product, _revision, patch) => {
      state.backlog_links!.push(...Object.entries(patch.backlog_links!).map(([id, link]) => ({ id, ...link! })));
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
      await userEvent.click(screen.getByRole('button', { name: 'Add backlog link' }));
      const dialog = within(screen.getByRole('dialog', { name: 'Backlog link' }));
      await userEvent.type(dialog.getByRole('textbox', { name: 'Name' }), label);
      await userEvent.selectOptions(dialog.getByRole('combobox', { name: 'Source' }), provider);
      await userEvent.type(dialog.getByRole('textbox', { name: 'Link' }), url);
      await userEvent.click(dialog.getByRole('button', { name: 'Save backlog link' }));
      const link = await screen.findByRole('link', { name: label });
      expect(link).toHaveAttribute('href', url);
      expect(link).toHaveAttribute('rel', 'noopener noreferrer');
      const call = vi.mocked(updateSharedProductProfile).mock.lastCall!;
      expect(call[0]).toBe('product');
      expect(Object.values(call[2].backlog_links!)).toEqual([{ label, provider, url }]);
      expect(Object.keys(call[2])).toEqual(['backlog_links']);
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

  it('keeps backlog edits and retries the original write when its result is uncertain', async () => {
    vi.mocked(updateSharedProductProfile).mockRejectedValueOnce(new Error('response lost')).mockResolvedValueOnce({ revision: 8 } as never);
    mount(); await screen.findByText('4 of 5 sections complete');
    await userEvent.click(screen.getByRole('button', { name: 'Add backlog link' }));
    const dialog = within(screen.getByRole('dialog', { name: 'Backlog link' }));
    await userEvent.type(dialog.getByRole('textbox', { name: 'Name' }), 'Platform');
    await userEvent.selectOptions(dialog.getByRole('combobox', { name: 'Source' }), 'gitlab');
    await userEvent.type(dialog.getByRole('textbox', { name: 'Link' }), 'https://gitlab.example.test/example/platform/-/issues');
    await userEvent.click(dialog.getByRole('button', { name: 'Save backlog link' }));
    expect(await dialog.findByRole('button', { name: 'Check save status' })).toBeEnabled();
    expect(dialog.getByRole('textbox', { name: 'Name' })).toBeDisabled();
    expect(dialog.getByRole('combobox', { name: 'Source' })).toHaveValue('gitlab');
    expect(dialog.getByRole('button', { name: 'Cancel' })).toBeDisabled();
    await userEvent.click(dialog.getByRole('button', { name: 'Check save status' }));
    await waitFor(() => expect(updateSharedProductProfile).toHaveBeenCalledTimes(2));
    expect(vi.mocked(updateSharedProductProfile).mock.calls[1]).toEqual(vi.mocked(updateSharedProductProfile).mock.calls[0]);
  });

  it('rejects a credential-bearing URL before saving', async () => {
    mount(); await screen.findByText('4 of 5 sections complete');
    await userEvent.click(screen.getByRole('button', { name: 'Add backlog link' }));
    const dialog = within(screen.getByRole('dialog', { name: 'Backlog link' }));
    await userEvent.type(dialog.getByRole('textbox', { name: 'Name' }), 'Support');
    await userEvent.type(dialog.getByRole('textbox', { name: 'Link' }), 'https://user:secret@jira.example.test/board');
    await userEvent.click(dialog.getByRole('button', { name: 'Save backlog link' }));
    expect(dialog.getByRole('alert')).toHaveTextContent('Enter an HTTPS link without embedded credentials.');
    expect(updateSharedProductProfile).not.toHaveBeenCalled();
  });
});
