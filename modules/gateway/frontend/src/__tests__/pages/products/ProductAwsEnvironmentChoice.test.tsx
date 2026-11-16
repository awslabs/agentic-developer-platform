import { beforeEach, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import ProductAddResource from '@/pages/products/ProductAddResource';
import { bindProductSource, getProduct, inspectProductSource, listProductSources, listSourceBindings, type ProductSource } from '@/services/products';

vi.mock('@/pages/products/ProductConnectionSetup', () => ({
  default: ({ onClose }: { onClose: () => void }) => <button onClick={onClose}>Continue to AWS accounts</button>,
}));
vi.mock('@/pages/products/ProductGitlabHome', () => ({ default: () => null }));
vi.mock('@/pages/products/ProductGitlabCreate', () => ({ default: () => null }));
vi.mock('@/services/products', () => ({
  bindProductSource: vi.fn(), getProduct: vi.fn(), inspectProductSource: vi.fn(),
  listProductSources: vi.fn(), listSourceBindings: vi.fn(),
  productReceipt: () => 'environment-choice-receipt',
}));

const source: ProductSource = {
  connection_ref: { kind: 'credential', id: 'shared-aws' }, provider: 'aws', label: 'Shared AWS',
  health: 'healthy', coverage: 'complete', capabilities: ['environment'],
};
const saved = vi.fn();
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(listProductSources).mockResolvedValue({ items: [source], next_cursor: null });
  vi.mocked(listSourceBindings).mockResolvedValue({ items: [] });
  vi.mocked(inspectProductSource).mockResolvedValue({ items: [{ ...source, resources: [{
    kind: 'environment', namespace: '123456789012', native_id: 'us-east-1', name: 'Shared AWS · us-east-1', source_revision: 'verified-revision',
  }] }] });
  vi.mocked(getProduct).mockResolvedValue({ product_id: 'product', project_id: 'base', tenant_id: 'tenant', revision: 7,
    product: { name: 'Example', purpose: 'Build', intended_users: ['Team'], owner_ref: { kind: 'user', id: 'owner' } }, configuration: {} });
  vi.mocked(bindProductSource).mockImplementation(async () => {
    vi.mocked(listSourceBindings).mockResolvedValue({ items: [{ id: 'binding', project_id: 'base', status: 'healthy' }] });
    return { id: 'binding', project_id: 'base', status: 'healthy' };
  });
});

function mount() {
  return render(<MemoryRouter><ProductAddResource productId="product" projectId="base" kind="aws" onSaved={saved} onClose={vi.fn()} /></MemoryRouter>);
}

async function browse() {
  fireEvent.click(await screen.findByRole('button', { name: 'Browse Shared AWS' }));
  return screen.findByRole('button', { name: 'Add to product' });
}

it('offers the environment before AWS setup and retains Integration test when returning to account selection', async () => {
  mount();
  const environment = screen.getByRole('combobox', { name: 'Environment' });
  expect(environment).toHaveValue('');
  fireEvent.change(environment, { target: { value: 'integration_test' } });
  fireEvent.click(screen.getByRole('button', { name: 'Connect a new AWS account' }));
  expect(screen.getByRole('combobox', { name: 'Environment' })).toHaveValue('integration_test');
  fireEvent.click(screen.getByRole('button', { name: 'Continue to AWS accounts' }));
  fireEvent.click(await browse());
  await waitFor(() => expect(bindProductSource).toHaveBeenCalledWith('product', 'base', 7, expect.objectContaining({
    provider: 'aws', namespace: '123456789012', native_id: 'us-east-1', connection_ref: source.connection_ref,
    environment: { name: 'Integration test', environment_class: 'test', production: false },
  }), 'environment-choice-receipt'));
  expect(await screen.findByText('Added AWS account to this product.')).toBeVisible();
  expect(saved).toHaveBeenCalledOnce();
});

it('allows connection setup before choosing an environment, but does not silently classify an account as Dev', async () => {
  mount();
  expect(screen.getByRole('button', { name: 'Connect a new AWS account' })).toBeEnabled();
  expect(await browse()).toBeDisabled();
  expect(screen.getByText('Choose an environment above to add this account to the product.')).toBeVisible();
  expect(bindProductSource).not.toHaveBeenCalled();
});

it.each([
  ['development', 'Dev', 'development', false],
  ['test', 'Test', 'test', false],
  ['staging', 'Staging', 'staging', false],
  ['production', 'Prod', 'production', true],
])('persists the %s environment using the existing classification', async (preset, name, environmentClass, production) => {
  mount();
  fireEvent.change(screen.getByRole('combobox', { name: 'Environment' }), { target: { value: preset } });
  fireEvent.click(await browse());
  await waitFor(() => expect(bindProductSource).toHaveBeenCalledWith('product', 'base', 7, expect.objectContaining({
    environment: { name, environment_class: environmentClass, production },
  }), 'environment-choice-receipt'));
});

it('requires a custom name and saves it without inventing another environment class', async () => {
  mount();
  fireEvent.change(screen.getByRole('combobox', { name: 'Environment' }), { target: { value: 'custom' } });
  const add = await browse();
  expect(add).toBeDisabled();
  fireEvent.change(screen.getByRole('textbox', { name: 'Environment name' }), { target: { value: '  Performance test  ' } });
  expect(add).toBeEnabled();
  fireEvent.click(add);
  await waitFor(() => expect(bindProductSource).toHaveBeenCalledWith('product', 'base', 7, expect.objectContaining({
    environment: { name: 'Performance test', environment_class: 'other', production: false },
  }), 'environment-choice-receipt'));
});

it('freezes the environment and retries an uncertain write with the same selection and receipt', async () => {
  vi.mocked(bindProductSource).mockRejectedValueOnce(new Error('Response lost'));
  mount();
  const environment = screen.getByRole('combobox', { name: 'Environment' });
  fireEvent.change(environment, { target: { value: 'production' } });
  fireEvent.click(await browse());
  const retry = await screen.findByRole('button', { name: 'Check source selection' });
  expect(environment).toBeDisabled();
  expect(saved).not.toHaveBeenCalled();
  fireEvent.click(retry);
  await waitFor(() => expect(bindProductSource).toHaveBeenCalledTimes(2));
  expect(vi.mocked(bindProductSource).mock.calls[1]).toEqual(vi.mocked(bindProductSource).mock.calls[0]);
  await waitFor(() => expect(environment).toBeEnabled());
});
