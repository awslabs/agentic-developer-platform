import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import ProductDeliveryProfile from '@/pages/products/ProductDeliveryProfile';
import { inspectProductPipelines, listSourceBindings, type SharedProductProfile } from '@/services/products';
vi.mock('@/services/products', () => ({ inspectProductPipelines: vi.fn(), listSourceBindings: vi.fn() }));
const profile = { resources: [{ id: 'repo', kind: 'repository', provider: 'github', label: 'example/app', native_id: '42', bindings: [{ id: 'binding', project_id: 'base' }] }],
  environments: [{ id: 'dev', name: 'Dev', environment_class: 'development' }, { id: 'prod', name: 'Customer demo', environment_class: 'production' }],
  delivery: { pipelines: [], promotion: [], artifact_strategy: 'same_artifact', editable: true },
} as unknown as SharedProductProfile;
const save = vi.fn();
const props = { productId: 'product', profile, disabled: false, onSave: save, message: '', retryWrite: false, saving: false, onRetry: save };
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
    expect(mapping).toEqual({ name: 'Deploy app', repository_id: 'repo', workflow_id: '99', purpose: 'deployment', environment_id: 'prod', deployment_environment: 'customer-demo' });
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
  });
});
