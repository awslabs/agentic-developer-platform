import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ProductComponents, ProductEnvironmentSources } from '@/pages/products/ProductDeliveryMappings';
import { discoverRepositoryEnvironments, pipelineEnvironment, type SharedProductProfile } from '@/services/products';
vi.mock('@/services/products', async original => ({ ...await original<typeof import('@/services/products')>(), discoverRepositoryEnvironments: vi.fn() }));
const profile = { revision: 1, resources: [{ id: 'web', kind: 'repository', provider: 'github', label: 'team/web', bindings: [] }, { id: 'api', kind: 'repository', provider: 'gitlab', label: 'team/api', bindings: [] }],
  environments: [{ id: 'prod', name: 'Production', environment_class: 'production', resource_id: null }],
  delivery: { pipelines: [], components: [], environment_sources: [], promotion: [], editable: true },
} as unknown as SharedProductProfile;
const save = vi.fn();
const props = { productId: 'product', profile, disabled: false, onSave: save, message: '', retryWrite: false, saving: false, onRetry: save };
beforeEach(() => { vi.resetAllMocks(); save.mockResolvedValue(true); });

describe('Shared Product environment mappings', () => {
  it.each(['web', 'api'])('discovers %s environments and maps them to the existing product environment', async repository => {
    vi.mocked(discoverRepositoryEnvironments).mockResolvedValue({ schema_version: 'repository-environments/1.0', repository_id: repository,
      provider: repository === 'web' ? 'github' : 'gitlab', items: [{ native_id: '7', name: 'live', url: 'https://app.example.com/', suggested_class: 'production', observed_at: 'now' }], next_cursor: null });
    render(<ProductEnvironmentSources {...props} environmentId="prod" />);
    await userEvent.click(screen.getByRole('button', { name: 'Connect repository environment' }));
    await userEvent.selectOptions(screen.getByLabelText('Repository', { exact: true }), repository);
    await screen.findByRole('option', { name: 'live' });
    await userEvent.selectOptions(screen.getByLabelText('Repository environment'), '7');
    expect(screen.getByLabelText('Product environment')).toHaveValue('prod');
    await userEvent.click(screen.getByRole('button', { name: 'Save connection' }));
    await waitFor(() => expect(save).toHaveBeenCalled());
    expect(save.mock.calls[0][0].environments).toBeUndefined();
    expect(Object.values(save.mock.calls[0][0].delivery.environment_sources)[0]).toEqual({ repository_id: repository, environment_id: 'prod', native_id: '7', name: 'live', url: 'https://app.example.com/', target_resource_id: null });
  });
  it('preserves saved mappings when discovery is unavailable', async () => {
    vi.mocked(discoverRepositoryEnvironments).mockRejectedValue(new Error('denied'));
    const source = { id: 'saved', repository_id: 'api', environment_id: 'prod', native_id: '7', name: 'live', url: '' };
    render(<ProductEnvironmentSources {...props} profile={{ ...profile, delivery: { ...profile.delivery!, environment_sources: [source] } }} environmentId="prod" />);
    await userEvent.click(screen.getByText('Repository environments (1)'));
    await userEvent.click(screen.getByRole('button', { name: 'Edit team/api environment live' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Existing mappings are preserved');
    expect(screen.getByRole('option', { name: 'live (saved mapping)' })).toBeInTheDocument();
    expect(save).not.toHaveBeenCalled();
  });
  it('updates a renamed native environment without changing its stable ID or application URL', async () => {
    vi.mocked(discoverRepositoryEnvironments).mockResolvedValue({ schema_version: 'repository-environments/1.0', repository_id: 'web', provider: 'github', items: [{ native_id: '7', name: 'renamed-production', url: '', suggested_class: null, observed_at: 'now' }], next_cursor: null });
    const source = { id: 'saved', repository_id: 'web', environment_id: 'prod', native_id: '7', name: 'old-production', url: 'https://app.example.com/' };
    render(<ProductEnvironmentSources {...props} profile={{ ...profile, delivery: { ...profile.delivery!, environment_sources: [source] } }} environmentId="prod" />);
    await userEvent.click(screen.getByText('Repository environments (1)'));
    await userEvent.click(screen.getByRole('button', { name: 'Edit team/web environment old-production' }));
    await screen.findByRole('option', { name: 'renamed-production' });
    await userEvent.click(screen.getByRole('button', { name: 'Save connection' }));
    expect(save.mock.calls[0][0].delivery.environment_sources.saved).toEqual({ repository_id: 'web', environment_id: 'prod', native_id: '7', name: 'renamed-production', url: 'https://app.example.com/' });
  });
  it('keeps components optional and allows several repositories in a component', async () => {
    render(<ProductComponents {...props} />);
    expect(screen.getByText('Components (optional)').closest('details')).not.toHaveAttribute('open');
    await userEvent.click(screen.getByText('Components (optional)'));
    await userEvent.click(screen.getByRole('button', { name: 'Add component' }));
    const editor = within(screen.getByRole('dialog', { name: 'Component' }));
    await userEvent.type(editor.getByLabelText('Component name'), 'Application');
    await userEvent.click(editor.getByRole('checkbox', { name: 'team/web' }));
    await userEvent.click(editor.getByRole('checkbox', { name: 'team/api' }));
    await userEvent.click(editor.getByRole('button', { name: 'Save component' }));
    expect(Object.values(save.mock.calls[0][0].delivery.components)[0]).toEqual({ name: 'Application', repository_ids: ['web', 'api'] });
  });
  it('uses the connected native environment as the canonical Insights mapping', () => {
    const source = { id: 'mapped', repository_id: 'web', environment_id: 'prod', native_id: '7', name: 'live', url: '' };
    const pipeline = { id: 'deploy', name: 'Deploy', repository_id: 'web', workflow_id: '1', purpose: 'deployment' as const, environment_id: 'prod', environment_source_id: 'mapped', deployment_environment: 'old-name' };
    expect(pipelineEnvironment({ ...profile, delivery: { ...profile.delivery!, environment_sources: [source] } }, pipeline)).toBe('live');
    expect(pipelineEnvironment(profile, pipeline)).toBe(''); // A hidden source never falls back to a stale name.
    expect(pipelineEnvironment(profile, { ...pipeline, environment_source_id: null })).toBe('old-name');
  });
});
