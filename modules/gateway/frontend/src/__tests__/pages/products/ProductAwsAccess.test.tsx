import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import ProductAwsAccess from '@/pages/products/ProductAwsAccess';
import ProductAwsSetup from '@/pages/products/ProductAwsSetup';
import * as aws from '@/services/productAws';
import * as credentials from '@/services/credentials';

vi.mock('@/services/productAws', () => ({ listProductAws: vi.fn(), setProductAwsAgentAccess: vi.fn(), disconnectProductAws: vi.fn(), productAwsSetup: vi.fn(), productAwsTrust: vi.fn(), shareProductAws: vi.fn() }));
vi.mock('@/services/credentials', () => ({ listCredentials: vi.fn(), startAwsConnect: vi.fn(), verifyAwsConnect: vi.fn() }));
const account = { id: 'connection', label: 'Development', scopes: { status: 'verified', account_id: '123456789012' }, agent_consent: true, can_manage: false } as aws.ProductAwsConnection;
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(aws.listProductAws).mockResolvedValue([account]);
  vi.mocked(credentials.listCredentials).mockResolvedValue([]);
});

it('gives members a product and project scoped CLI profile without exposing secrets or owner controls', async () => {
  render(<ProductAwsAccess productId="product" projectId="base" revision={1} />);
  expect(await screen.findByText(/Shared with product team and agents/)).toBeVisible();
  expect(screen.queryByText('Manage access')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Use with AWS CLI' }));
  expect(screen.getByText(/credential_process = adp aws session/)).toHaveTextContent('--product product --project base --credential-process');
  expect(screen.queryByText(/SecretAccessKey/)).not.toBeInTheDocument();
});

it('lets the owner disable agent access while retaining team access', async () => {
  vi.mocked(aws.listProductAws).mockResolvedValueOnce([{ ...account, can_manage: true }]).mockResolvedValue([{ ...account, can_manage: true, agent_consent: false }]);
  render(<ProductAwsAccess productId="product" projectId="base" revision={1} />);
  fireEvent.click(await screen.findByRole('button', { name: 'Turn off agent access', hidden: true }));
  await waitFor(() => expect(aws.setProductAwsAgentAccess).toHaveBeenCalledWith('product', 'connection', false));
  expect(await screen.findByText('Connected · Shared with product team')).toBeInTheDocument();
});

it('always saves a product connection and defaults to read-only access', async () => {
  vi.mocked(credentials.startAwsConnect).mockResolvedValue({ credential_id: 'connection', launch_url: 'https://example.org/aws' });
  vi.spyOn(window, 'open').mockReturnValue(null);
  render(<ProductAwsSetup productId="product" onConnected={vi.fn()} />);
  expect(screen.getByLabelText('Access')).toHaveValue('read-only');
  fireEvent.change(screen.getByLabelText(/Nickname/), { target: { value: 'dev' } });
  fireEvent.change(screen.getByLabelText(/AWS Account ID/), { target: { value: '123456789012' } });
  fireEvent.click(screen.getByRole('button', { name: 'Create role in AWS' }));
  await waitFor(() => expect(credentials.startAwsConnect).toHaveBeenCalledWith({ nickname: 'dev', account_id: '123456789012', product_id: 'product', permission_tier: 'read-only' }));
});

it('resumes a converted personal role after the setup page was closed', async () => {
  vi.mocked(aws.listProductAws).mockResolvedValue([{ ...account, can_manage: true, scopes: { ...account.scopes, status: 'pending', source: 'imported_role' } }]);
  vi.mocked(aws.productAwsTrust).mockResolvedValue({ credential_id: 'connection', trust_policy: { Statement: [] } });
  vi.mocked(credentials.verifyAwsConnect).mockResolvedValue({ status: 'verified' });
  const done = vi.fn();
  render(<ProductAwsSetup productId="product" onConnected={done} />);
  fireEvent.change(await screen.findByLabelText('Resume setup'), { target: { value: 'connection' } });
  fireEvent.click(await screen.findByRole('button', { name: 'Verify shared access' }));
  await waitFor(() => expect(done).toHaveBeenCalledOnce());
  expect(credentials.verifyAwsConnect).toHaveBeenCalledWith({ credential_id: 'connection', product_id: 'product' });
  expect(credentials.startAwsConnect).not.toHaveBeenCalled();
});
