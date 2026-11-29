import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import ProductDeliveryProfile from '@/pages/products/ProductDeliveryProfile';
import { inspectProductPipelines, listSourceBindings, type SharedProductProfile } from '@/services/products';
vi.mock('@/services/products', async original => ({ ...await original<typeof import('@/services/products')>(), inspectProductPipelines: vi.fn(), listSourceBindings: vi.fn() }));
const profile = { resources: [{ id: 'repo', kind: 'repository', provider: 'github', label: 'example/app', native_id: '42', bindings: [{ id: 'binding', project_id: 'base' }] }],
  environments: [{ id: 'dev', name: 'Dev', environment_class: 'development' }, { id: 'prod', name: 'Customer demo', environment_class: 'production' }],
  delivery: { pipelines: [], promotion: [], artifact_strategy: 'same_artifact', editable: true },
} as unknown as SharedProductProfile;
const save = vi.fn();
const props = { productId: 'product', profile, disabled: false, onEditEnvironment: vi.fn(), onSave: save, message: '', retryWrite: false, saving: false, onRetry: save };
beforeEach(() => {
  vi.resetAllMocks(); save.mockResolvedValue(true);
  vi.mocked(listSourceBindings).mockResolvedValue({ items: [{ id: 'binding', project_id: 'base', status: 'healthy', selection: {
    kind: 'repository', provider: 'github', namespace: 'org', native_id: '42', connection_ref: { kind: 'github_installation', id: 'connection' },
  } }] });
  vi.mocked(inspectProductPipelines).mockResolvedValue({ items: [{ provider: 'github', label: 'GitHub', health: 'healthy', capabilities: [], coverage: 'complete',
    connection_ref: { kind: 'github_installation', id: 'connection' }, resources: [{ kind: 'pipeline', native_id: '99', repository_id: '42', namespace: 'org', name: 'Deploy app', source_revision: 'revision' }],
  }] });
});
describe('Delivery & releases', () => {
  it('groups by environment type and places pipelines under their targets even when accounts are shared', async () => {
    const environments = [
      { id: 'dev', name: 'Team sandbox', environment_class: 'development' as const, resource_id: 'account', deployment_target: '' },
      { id: 'prod', name: 'Customer demo', environment_class: 'production' as const, resource_id: 'account', deployment_target: '' },
      { id: 'stage', name: 'Preview', environment_class: 'staging' as const, resource_id: 'account', deployment_target: '' },
      { id: 'dev2', name: 'Second sandbox', environment_class: 'development' as const, resource_id: 'account', deployment_target: '' },
    ];
    const pipeline = { repository_id: 'repo', workflow_id: '99', deployment_environment: '' };
    render(<ProductDeliveryProfile {...props} profile={{ ...profile, environments, delivery: { ...profile.delivery!, pipelines: [
      { ...pipeline, id: 'smoke', name: 'Customer checks', purpose: 'test', environment_id: 'prod' },
      { ...pipeline, id: 'deploy', name: 'Ship sandbox', purpose: 'deployment', environment_id: 'dev' },
      { ...pipeline, id: 'build', name: 'Package release', purpose: 'build', environment_id: null },
    ] } }} />);
    const production = within(screen.getByRole('region', { name: 'Production environments' }));
    expect(production.getByText('Customer checks')).toBeVisible();
    expect(production.getByText('Test')).toBeVisible();
    expect(production.getByText('No deployment pipeline selected')).toBeVisible();
    expect(production.queryByText('Ship sandbox')).not.toBeInTheDocument();
    const dev = within(screen.getByRole('region', { name: 'Dev environments' }));
    expect(dev.getByText('Ship sandbox')).toBeVisible();
    expect(dev.getByText('Second sandbox')).toBeVisible();
    expect(within(screen.getByRole('region', { name: 'Staging environments' })).getByText('Preview')).toBeVisible();
    expect(within(screen.getByRole('region', { name: 'Test environments' })).getByText('No test environments available.')).toBeVisible();
    expect(within(screen.getByRole('region', { name: 'Shared build and test pipelines' })).getByText('Package release')).toBeVisible();
    await userEvent.click(production.getByRole('button', { name: 'Edit environment Customer demo' }));
    expect(props.onEditEnvironment).toHaveBeenCalledWith(environments[1]);
  });
  it('keeps production visible when unconfigured without inventing staging or other environments', () => {
    render(<ProductDeliveryProfile {...props} profile={{ ...profile, environments: [] }} />);
    expect(within(screen.getByRole('region', { name: 'Production environments' })).getByText('No production environments available.')).toBeVisible();
    expect(screen.queryByRole('region', { name: 'Staging environments' })).not.toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Other environments' })).not.toBeInTheDocument();
  });
  it('discovers a workflow and saves a deployment mapping without dispatching it', async () => {
    render(<ProductDeliveryProfile {...props} />);
    await userEvent.click(screen.getByRole('button', { name: 'Add pipeline' }));
    await userEvent.selectOptions(screen.getByLabelText('Repository'), 'repo');
    await screen.findByRole('option', { name: 'Deploy app' });
    await userEvent.selectOptions(screen.getByLabelText('Workflow'), '99');
    await userEvent.selectOptions(screen.getByLabelText('Target environment'), 'prod');
    await userEvent.click(screen.getByText('Insights mapping & display name'));
    await userEvent.type(screen.getByLabelText('Environment reported by the pipeline'), 'customer-demo');
    await userEvent.click(screen.getByRole('button', { name: 'Save pipeline' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    const mapping = Object.values(save.mock.calls[0][0].delivery.pipelines)[0];
    expect(mapping).toEqual({ name: 'Deploy app', repository_id: 'repo', workflow_id: '99', purpose: 'deployment', environment_id: 'prod', deployment_environment: 'customer-demo', component_id: null, environment_source_id: null });
  });
  it('keeps failed edits and provides recovery for an uncertain save', async () => {
    const saved = { id: 'deploy', name: 'Ship', repository_id: 'repo', workflow_id: '99', purpose: 'deployment' as const, environment_id: 'prod', deployment_environment: 'production' };
    save.mockResolvedValue(false);
    const { rerender } = render(<ProductDeliveryProfile {...props} profile={{ ...profile, delivery: { ...profile.delivery!, pipelines: [saved] } }} />);
    await userEvent.click(screen.getByRole('button', { name: 'Edit Ship' }));
    await screen.findByRole('option', { name: 'Deploy app' });
    await userEvent.click(screen.getByRole('button', { name: 'Save pipeline' }));
    expect(screen.getByRole('dialog')).toBeVisible();
    rerender(<ProductDeliveryProfile {...props} disabled retryWrite profile={{ ...profile, delivery: { ...profile.delivery!, pipelines: [saved] } }} />);
    expect(within(screen.getByRole('dialog')).getByRole('button', { name: 'Check save status' })).toBeEnabled();
  });
  it('orders environments with explicit approval and keeps artifact settings secondary', async () => {
    render(<ProductDeliveryProfile {...props} />);
    await userEvent.click(screen.getByRole('button', { name: 'Edit promotion order' }));
    await userEvent.selectOptions(screen.getByLabelText('Add environment'), 'prod');
    await userEvent.selectOptions(screen.getByLabelText('Add environment'), 'dev');
    await userEvent.click(screen.getByRole('button', { name: 'Move Dev earlier' }));
    expect(screen.getByText('Release artifacts').closest('details')).not.toHaveAttribute('open');
    await userEvent.click(screen.getByRole('button', { name: 'Save promotion order' }));
    expect(save).toHaveBeenCalledWith({ delivery: { promotion: [{ environment_id: 'dev', approval_required: true }, { environment_id: 'prod', approval_required: true }], artifact_strategy: 'same_artifact' } });
  });
  it('does not allow editing when a saved source is hidden', () => {
    render(<ProductDeliveryProfile {...props} profile={{ ...profile, delivery: { ...profile.delivery!, editable: false } }} />);
    expect(screen.getByRole('button', { name: 'Add pipeline' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Edit promotion order' })).toBeDisabled();
    expect(within(screen.getByRole('region', { name: 'Customer demo environment' })).getByText('Some pipeline settings are unavailable.')).toBeVisible();
    expect(screen.queryByText('No deployment pipeline selected')).not.toBeInTheDocument();
  });
});
