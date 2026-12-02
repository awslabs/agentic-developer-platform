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

const superplaneTarget = {
  region: 'eu-west-1', cluster_name: 'example-cluster', vpc_id: 'vpc-00000000000000000',
  cluster_security_group_id: 'sg-00000000000000000', connection_name: 'example-connection',
};
const superplaneSetup = {
  role_arn: 'arn:aws:iam::123456789012:role/example', region: 'eu-west-1',
  launch_url: 'https://example.org/superplane', download_filename: 'setup.zip', download_base64: 'UEs=',
};

it('requires target details and freezes the Superplane purpose after preparing the role', async () => {
  vi.mocked(credentials.startAwsConnect).mockResolvedValue({ credential_id: 'connection', launch_url: superplaneSetup.launch_url });
  vi.mocked(aws.productAwsSetup).mockResolvedValue(superplaneSetup);
  vi.mocked(credentials.verifyAwsConnect).mockResolvedValue({ status: 'failed', reason: 'superplane_target_mismatch' });
  vi.spyOn(window, 'open').mockReturnValue(null);
  render(<ProductAwsSetup productId="product" onConnected={vi.fn()} />);
  fireEvent.change(screen.getByLabelText('Purpose'), { target: { value: 'superplane' } });
  expect(screen.queryByLabelText('Access')).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText(/Nickname/), { target: { value: 'example' } });
  fireEvent.change(screen.getByLabelText(/AWS Account ID/), { target: { value: '123456789012' } });
  expect(screen.getByRole('button', { name: 'Create role in AWS' })).toBeDisabled();
  for (const [label, value] of [
    ['AWS region', superplaneTarget.region], ['EKS cluster name', superplaneTarget.cluster_name],
    ['Cluster VPC ID', superplaneTarget.vpc_id], ['Cluster security group ID', superplaneTarget.cluster_security_group_id],
    ['Networking connection name', superplaneTarget.connection_name],
  ]) fireEvent.change(screen.getByLabelText(label), { target: { value } });
  fireEvent.click(screen.getByRole('button', { name: 'Create role in AWS' }));
  await waitFor(() => expect(aws.productAwsSetup).toHaveBeenCalledWith('product', 'connection'));
  expect(credentials.startAwsConnect).toHaveBeenCalledWith({
    nickname: 'example', account_id: '123456789012', product_id: 'product', permission_tier: 'read-only',
    purpose: 'superplane', superplane_target: superplaneTarget,
  });
  expect(screen.getByLabelText('Purpose')).toBeDisabled();
  expect(screen.getByLabelText('AWS region')).toBeDisabled();
  fireEvent.click(screen.getByRole('button', { name: /Verify & Save/ }));
  expect(await screen.findByText(/does not match the saved account/)).toBeVisible();
});

it('restores saved Superplane scope when resuming and uses the existing package download', async () => {
  vi.mocked(aws.listProductAws).mockResolvedValue([{ ...account, can_manage: true, scopes: {
    ...account.scopes, status: 'pending', purpose: 'superplane', source: 'product_role',
    ...Object.fromEntries(Object.entries(superplaneTarget).map(([key, value]) => [`superplane_${key}`, value])),
  } }]);
  vi.mocked(aws.productAwsSetup).mockResolvedValue(superplaneSetup);
  const createUrl = vi.fn().mockReturnValue('blob:example');
  vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: createUrl, revokeObjectURL: vi.fn() }));
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  render(<ProductAwsSetup productId="product" onConnected={vi.fn()} />);
  fireEvent.change(await screen.findByLabelText('Resume setup'), { target: { value: 'connection' } });
  await waitFor(() => expect(screen.getByRole('button', { name: 'Download CloudFormation package' })).toBeEnabled());
  expect(screen.getByLabelText('Purpose')).toHaveValue('superplane');
  expect(screen.getByLabelText('AWS region')).toHaveValue('eu-west-1');
  expect(screen.getByLabelText('EKS cluster name')).toHaveValue('example-cluster');
  expect(screen.getByLabelText('Cluster VPC ID')).toBeDisabled();
  fireEvent.click(screen.getByRole('button', { name: 'Download CloudFormation package' }));
  await waitFor(() => expect(createUrl).toHaveBeenCalled());
  expect(credentials.startAwsConnect).not.toHaveBeenCalled();
  vi.unstubAllGlobals();
});

it('shows the Superplane target and uses its region in the shared CLI profile', async () => {
  vi.mocked(aws.listProductAws).mockResolvedValue([{ ...account, scopes: {
    ...account.scopes, purpose: 'superplane', superplane_region: 'eu-west-1', superplane_cluster_name: 'example-cluster',
  } }]);
  render(<ProductAwsAccess productId="product" projectId="base" revision={1} />);
  expect(await screen.findByText('Superplane · example-cluster · eu-west-1')).toBeVisible();
  fireEvent.click(screen.getByRole('button', { name: 'Use with AWS CLI' }));
  expect(screen.getByText(/credential_process = adp aws session/)).toHaveTextContent('region = eu-west-1');
});

it('resumes a legacy general connection without inheriting the new form purpose', async () => {
  vi.mocked(aws.listProductAws).mockResolvedValue([{ ...account, can_manage: true, scopes: {
    ...account.scopes, status: 'pending', permission_tier: 'read-only', source: 'product_role',
  } }]);
  vi.mocked(aws.productAwsSetup).mockResolvedValue(superplaneSetup);
  render(<ProductAwsSetup productId="product" onConnected={vi.fn()} />);
  fireEvent.change(screen.getByLabelText('Purpose'), { target: { value: 'superplane' } });
  fireEvent.change(await screen.findByLabelText('Resume setup'), { target: { value: 'connection' } });
  expect(screen.getByLabelText('Purpose')).toHaveValue('general');
  expect(screen.getByLabelText('Access')).toHaveValue('read-only');
  expect(screen.queryByLabelText('EKS cluster name')).not.toBeInTheDocument();
  await waitFor(() => expect(aws.productAwsSetup).toHaveBeenCalledWith('product', 'connection'));
});
