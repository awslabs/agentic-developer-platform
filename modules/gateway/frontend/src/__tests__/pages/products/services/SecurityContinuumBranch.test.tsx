import { useState } from 'react';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import SecurityContinuumBranch from '@/pages/products/services/SecurityContinuumBranch';
import { getSecurityContinuumBranches, type SecurityContinuumBranches } from '@/services/l5Services';
import type { RecordReference } from '@/services/products';

vi.mock('@/services/l5Services', () => ({ getSecurityContinuumBranches: vi.fn() }));
const source: RecordReference = { tenant_id: 'tenant', project_id: 'project', source_connection_id: 'connection',
  record_type: 'repository_commit', record_id: '123', record_revision: 'a'.repeat(40) };
const second = { ...source, record_id: '456' };
const page: SecurityContinuumBranches = { source_connection_id: source.source_connection_id, repository_id: source.record_id,
  repository: 'example/app', default_branch: 'trunk', branches: [
    { name: 'trunk', commit_sha: 'b'.repeat(40) }, { name: 'release/stable', commit_sha: 'c'.repeat(40) },
  ], page: 1, next_page: null };
function mount(initial?: RecordReference, sources = [source], disabled = false, capability: 'code_review' | 'vulnerability_remediation' = 'vulnerability_remediation', registeredRevisionSources: RecordReference[] = [], initialSource?: RecordReference) {
  const changed = vi.fn();
  function Form() {
    const [value, setValue] = useState(initial);
    const [ready, setReady] = useState(false);
    const [selectedSource, setSelectedSource] = useState(initialSource);
    return <><SecurityContinuumBranch capability={capability} productId="product" projectId="project" sources={sources} value={value}
      registeredRevisionSources={registeredRevisionSources} source={selectedSource} onSourceChange={setSelectedSource}
      disabled={disabled} sourceName={ref => ref.record_id === '123' ? 'example/app' : 'example/other'}
      onChange={next => { changed(next); setValue(next); }} onReadyChange={setReady} />
      <button disabled={!ready}>Save</button></>;
  }
  return { ...render(<Form />), changed };
}
beforeEach(() => { vi.resetAllMocks(); vi.mocked(getSecurityContinuumBranches).mockResolvedValue(page); });

describe('Continuum Product branch selection', () => {
  it.each(['code_review', 'vulnerability_remediation'] as const)('uses the registered managed GitLab source for %s without an unsupported branch read', async capability => {
    const view = mount(undefined, [source, second], false, capability, [source], source);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Save', exact: true })).toBeEnabled());
    expect(screen.getByText(source.record_revision)).toBeVisible();
    expect(screen.queryByRole('combobox', { name: /Scan.*branch/ })).not.toBeInTheDocument();
    expect(getSecurityContinuumBranches).not.toHaveBeenCalled();
    expect(view.changed).not.toHaveBeenCalled();
    vi.mocked(getSecurityContinuumBranches).mockResolvedValue({ ...page, repository_id: second.record_id });
    await userEvent.selectOptions(screen.getByRole('combobox', { name: capability === 'code_review' ? 'Repository' : 'Continuum repository' }), screen.getByRole('option', { name: 'example/other' }));
    await waitFor(() => expect(screen.getByRole('combobox', { name: /Scan.*branch/ })).toHaveValue('trunk'));
    await userEvent.selectOptions(screen.getByRole('combobox', { name: capability === 'code_review' ? 'Repository' : 'Continuum repository' }), screen.getByRole('option', { name: 'example/app' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Save', exact: true })).toBeEnabled());
    expect(view.changed).toHaveBeenLastCalledWith(undefined);
    expect(getSecurityContinuumBranches).toHaveBeenCalledTimes(1);
  });

  it('retains an existing branch choice until the user explicitly selects the registered revision', async () => {
    const view = mount({ ...source, record_type: 'repository_branch', record_revision: 'release' }, [source], false, 'code_review', [source]);
    expect(await screen.findByRole('alert')).toHaveTextContent('Review the existing branch choice');
    expect(view.changed).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Save', exact: true })).toBeDisabled();
    await userEvent.click(screen.getByRole('button', { name: 'Use registered revision' }));
    expect(view.changed).toHaveBeenLastCalledWith(undefined);
    expect(screen.getByRole('button', { name: 'Save', exact: true })).toBeEnabled();
    expect(getSecurityContinuumBranches).not.toHaveBeenCalled();
  });

  it('uses code scanning discovery without promising a repair or PR target', async () => {
    mount(undefined, [source], false, 'code_review');
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Scan branch' })).toHaveValue('trunk'), { timeout: 5000 });
    expect(getSecurityContinuumBranches).toHaveBeenCalledExactlyOnceWith('product', 'project', source, 1, undefined, 'code_review');
    expect(screen.getByRole('combobox', { name: 'Repository' })).toBeVisible();
    expect(screen.queryByText(/Repairs target/)).not.toBeInTheDocument();
    expect(screen.queryByRole('combobox', { name: 'Scan and PR target branch' })).not.toBeInTheDocument();
  });
  it('selects the actual repository default and saves only a branch reference after an explicit alternative choice', async () => {
    const view = mount(undefined, [{ ...source, record_type: 'document' }, source, { ...source, record_revision: 'b'.repeat(40) }]);
    const select = screen.getByRole('combobox', { name: 'Scan and PR target branch' });
    await waitFor(() => expect(select).toHaveValue('trunk'), { timeout: 5000 });
    expect(screen.getByRole('option', { name: 'trunk (repository default)' })).toBeVisible();
    expect(screen.getAllByRole('option', { name: 'example/app' })).toHaveLength(1);
    expect(view.changed).toHaveBeenLastCalledWith({ ...source, record_type: 'repository_branch', record_revision: 'trunk' });
    expect(screen.getByRole('button', { name: 'Save', exact: true })).toBeEnabled();
    await userEvent.selectOptions(select, 'release/stable');
    expect(view.changed).toHaveBeenLastCalledWith({ ...source, record_type: 'repository_branch', record_revision: 'release/stable' });
    expect(getSecurityContinuumBranches).toHaveBeenCalledExactlyOnceWith('product', 'project', source, 1, undefined, undefined);
  });

  it('keeps the saved branch when the repository default differs and includes it in discovery', async () => {
    const selector = { ...source, record_type: 'repository_branch', record_revision: 'release/stable' };
    const view = mount(selector);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Save', exact: true })).toBeEnabled(), { timeout: 5000 });
    expect(screen.getByRole('combobox', { name: 'Scan and PR target branch' })).toHaveValue('release/stable');
    expect(getSecurityContinuumBranches).toHaveBeenCalledExactlyOnceWith('product', 'project', source, 1, 'release/stable', undefined);
    expect(view.changed).not.toHaveBeenCalled();
  });

  it('requires a repository choice when several are configured, then loads its authorized branches', async () => {
    const view = mount(undefined, [source, second]);
    expect(getSecurityContinuumBranches).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Save', exact: true })).toBeDisabled();
    vi.mocked(getSecurityContinuumBranches).mockResolvedValue({ ...page, repository_id: second.record_id, repository: 'example/other' });
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Continuum repository' }), screen.getByRole('option', { name: 'example/other' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Save', exact: true })).toBeEnabled(), { timeout: 5000 });
    expect(view.changed).toHaveBeenLastCalledWith({ ...second, record_type: 'repository_branch', record_revision: 'trunk' });
  });

  it('ignores a late branch response from the previous repository', async () => {
    let resolve!: (value: SecurityContinuumBranches) => void;
    vi.mocked(getSecurityContinuumBranches).mockImplementationOnce(() => new Promise(done => { resolve = done; }))
      .mockResolvedValueOnce({ ...page, repository_id: second.record_id, repository: 'example/other', default_branch: 'production',
        branches: [{ name: 'production', commit_sha: 'd'.repeat(40) }] });
    const view = mount({ ...source, record_type: 'repository_branch', record_revision: '' }, [source, second]);
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Continuum repository' }), screen.getByRole('option', { name: 'example/other' }));
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Scan and PR target branch' })).toHaveValue('production'), { timeout: 5000 });
    await act(async () => resolve(page));
    expect(screen.queryByRole('option', { name: 'trunk (repository default)' })).not.toBeInTheDocument();
    expect(view.changed).toHaveBeenLastCalledWith({ ...second, record_type: 'repository_branch', record_revision: 'production' });
  });

  it.each(['missing', 'foreign', 'error'])('does not replace the saved choice after %s branch evidence', async failure => {
    if (failure === 'missing') vi.mocked(getSecurityContinuumBranches).mockResolvedValue({ ...page, branches: [page.branches[0]] });
    if (failure === 'foreign') vi.mocked(getSecurityContinuumBranches).mockResolvedValue({ ...page, source_connection_id: 'foreign' });
    if (failure === 'error') vi.mocked(getSecurityContinuumBranches).mockRejectedValue({ status: 403 });
    const view = mount({ ...source, record_type: 'repository_branch', record_revision: 'release/stable' });
    await screen.findByRole('alert');
    expect(screen.getByRole('combobox', { name: 'Scan and PR target branch' })).toHaveValue('release/stable');
    expect(screen.getByRole('button', { name: 'Save', exact: true })).toBeDisabled();
    expect(view.changed).not.toHaveBeenCalled();
  });

  it('loads another branch page without changing the selected branch', async () => {
    vi.mocked(getSecurityContinuumBranches).mockResolvedValueOnce({ ...page, next_page: 2 })
      .mockResolvedValueOnce({ ...page, page: 2, branches: [page.branches[0], { name: 'maintenance', commit_sha: 'e'.repeat(40) }] });
    const view = mount();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Load more branches' })).toBeEnabled(), { timeout: 5000 });
    await userEvent.click(screen.getByRole('button', { name: 'Load more branches' }));
    await screen.findByRole('option', { name: 'maintenance' });
    expect(screen.getByRole('combobox', { name: 'Scan and PR target branch' })).toHaveValue('trunk');
    expect(screen.getAllByRole('option', { name: 'trunk (repository default)' })).toHaveLength(1);
    expect(view.changed).toHaveBeenCalledTimes(1);
    expect(getSecurityContinuumBranches).toHaveBeenLastCalledWith('product', 'project', source, 2, undefined, undefined);
  });
});
