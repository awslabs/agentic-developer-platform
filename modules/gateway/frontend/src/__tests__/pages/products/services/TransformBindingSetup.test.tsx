import { beforeEach, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import TransformBindingSetup from '@/pages/products/services/TransformBindingSetup';
import { getTransformBindingOperation, listTransformBindings, saveTransformConfiguration, startTransformBindingOperation } from '@/services/l5Services';

vi.mock('@/services/l5Services', async importOriginal => ({
  ...await importOriginal<typeof import('@/services/l5Services')>(),
  getTransformBinding: vi.fn(), getTransformBindingOperation: vi.fn(), listTransformBindings: vi.fn(),
  saveTransformConfiguration: vi.fn(), startTransformBindingOperation: vi.fn(),
}));
const scope = { tenant_id: 'tenant-a', product_id: 'product-a', project_id: 'project-a', relationship_revision: '1' };
const reference = { tenant_id: 'tenant-a', project_id: 'project-a', source_connection_id: 'connection-a', record_type: 'connection', record_id: 'connection-a', record_revision: '1' };
const source = { ...reference, record_type: 'repository_commit', record_id: 'repository-a', record_revision: 'a'.repeat(40) };
const goal = { kind: 'refactor', summary: 'Extract duplicated parser' };
const configuration = { etag: '"configuration-2"', value: { scope, configuration_id: 'config-a', revision: 2,
  settings: { enabled: true, capabilities: ['refactor'], source_refs: [source], overrides: [], triggers: [],
    transform: { connection_ref: reference, executor_binding_ref: { ...reference, record_type: 'executor_binding' },
      test_policy_ref: { ...reference, record_type: 'test_policy' }, definition_ref: { ...reference, record_type: 'transform_definition' }, goal_defaults: goal } } } };
const binding = { binding_id: 'binding-a', configuration_id: 'config-a', state: 'ready', scope };
const props = { productId: 'product-a', projectId: 'project-a', tenantId: 'tenant-a', configuration: configuration as never,
  onSaved: vi.fn(), onAccessDenied: vi.fn() };

beforeEach(() => { vi.resetAllMocks(); vi.mocked(listTransformBindings).mockResolvedValue({ items: [] }); });

it('links the selected definition, follows its operation, and saves explicit manual and pinned recurring triggers', async () => {
  vi.mocked(startTransformBindingOperation).mockResolvedValue({ etag: '"op"', value: { operation_id: 'setup-a', action: 'link', state: 'accepted', revision: 1, gaps: [] } });
  vi.mocked(getTransformBindingOperation).mockResolvedValue({ operation_id: 'setup-a', action: 'link', state: 'succeeded', revision: 2, gaps: [], binding_id: 'binding-a' });
  vi.mocked(saveTransformConfiguration).mockResolvedValue(configuration as never);
  render(<TransformBindingSetup {...props} />);
  await userEvent.click(screen.getByRole('button', { name: 'Link Transform definition' }));
  await waitFor(() => expect(startTransformBindingOperation).toHaveBeenCalledWith('product-a', 'project-a', {
    action: 'link', configuration_revision: 2, native_resource_ref: configuration.value.settings.transform.definition_ref,
  }, undefined, expect.any(String)));
  vi.mocked(listTransformBindings).mockResolvedValue({ items: [binding as never] });
  await userEvent.click(screen.getByRole('button', { name: 'Refresh Transform setup' }));
  await screen.findByText(/Setup setup-a: succeeded/);
  await userEvent.type(screen.getByLabelText(/Recurring Transform schedule/), '0 9 * * 1');
  await userEvent.click(screen.getByRole('button', { name: 'Save Transform triggers' }));
  await waitFor(() => expect(saveTransformConfiguration).toHaveBeenCalledWith('product-a', 'project-a', expect.objectContaining({
    triggers: [expect.objectContaining({ kind: 'manual', binding_id: 'binding-a', source_refs: [source] }),
      expect.objectContaining({ kind: 'schedule', schedule: '0 9 * * 1', source_policy: 'pinned', goal, source_refs: [source] })],
  }), '"configuration-2"'));
  expect(props.onSaved).toHaveBeenCalledOnce();
});

it('reuses the original request key after an uncertain setup acknowledgment', async () => {
  vi.mocked(startTransformBindingOperation).mockRejectedValue(new Error('network unavailable'));
  render(<TransformBindingSetup {...props} />);
  await userEvent.click(screen.getByRole('button', { name: 'Link Transform definition' }));
  await screen.findByRole('alert');
  await userEvent.click(screen.getByRole('button', { name: 'Link Transform definition' }));
  await waitFor(() => expect(startTransformBindingOperation).toHaveBeenCalledTimes(2));
  expect(vi.mocked(startTransformBindingOperation).mock.calls[0]).toEqual(vi.mocked(startTransformBindingOperation).mock.calls[1]);
});

it('removes access when a binding read returns a different Product scope', async () => {
  vi.mocked(listTransformBindings).mockResolvedValue({ items: [{ ...binding, scope: { ...scope, product_id: 'foreign' } } as never] });
  render(<TransformBindingSetup {...props} />);
  await waitFor(() => expect(props.onAccessDenied).toHaveBeenCalledOnce());
  expect(startTransformBindingOperation).not.toHaveBeenCalled();
});
