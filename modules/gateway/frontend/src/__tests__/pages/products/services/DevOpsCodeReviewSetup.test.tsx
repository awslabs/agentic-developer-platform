import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, expect, it, vi } from 'vitest';
import DevOpsCodeReviewSetup from '@/pages/products/services/DevOpsCodeReviewSetup';
import * as native from '@/services/devopsCodeReview';
import * as api from '@/services/l5Services';
vi.mock('@/services/devopsCodeReview', () => ({ connectReviewRepository: vi.fn(), inspectReviewChange: vi.fn(), prepareReviewCredential: vi.fn(), readReviewCredentials: vi.fn(), readReviewOperations: vi.fn() }));
vi.mock('@/services/l5Services', () => ({ listDevOpsBindings: vi.fn(), saveDevOpsConfiguration: vi.fn(), submitDevOpsRun: vi.fn() }));
const reference = { tenant_id: 'tenant', project_id: 'project', source_connection_id: 'product', record_type: 'repository_commit', record_id: '31', record_revision: 'b'.repeat(40) };
const selection: native.CodeReviewSelection = { repository_ref: reference, provider: 'gitlab', registration_id: 'native-service', association_id: 'association',
  native_endpoint: 'https://gitlab.example', automatic_review: false, verification_testing: true, review_depth: 'verification-testing' };
const checked: native.InspectedChange = { repository_ref: reference, base_revision: 'a'.repeat(40), head_revision: 'b'.repeat(40), change_number: 4,
  source_branch: 'candidate', target_branch: 'demos-2-3', reference_url: 'https://gitlab.example/team/repo/-/merge_requests/4', review_depth: 'verification-testing', target_revision: 'c'.repeat(40) };
const config = (saved = false) => ({ etag: 'etag', value: { configuration_id: 'config', revision: 5, settings: { enabled: true,
  capabilities: saved ? ['investigation', 'release_readiness'] : ['investigation'],
  source_refs: saved ? [{ ...reference, record_revision: 'a'.repeat(40) }, reference] : [reference],
  devops: { code_review: saved ? { ...selection, change_number: 4 } : undefined, trigger_policies: [], region: 'us-east-1' } } } } as api.Versioned<api.DevOpsConfiguration>);
const options = { sources: [reference], connections: [], regions: ['us-east-1'], capabilities: ['investigation', 'release_readiness'], unavailable_reasons: [] } as api.DevOpsOptions;
const props = { productId: 'product', projectId: 'project', tenantId: 'tenant', configuration: config(), options, onSaved: vi.fn(async () => undefined), onRun: vi.fn() };
beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(api.listDevOpsBindings).mockResolvedValue({ items: [{ state: 'ready', binding_id: 'binding', configuration_id: 'config',
    scope: { tenant_id: 'tenant', project_id: 'project', product_id: 'product' } } as api.DevOpsBinding] });
  vi.mocked(native.readReviewCredentials).mockResolvedValue({ available: true, repositories: [{ native_project_id: 31, enabled: true, revision: 1, status: 'ready', repository: 'team/repo' }] });
  vi.mocked(native.readReviewOperations).mockResolvedValue({ items: [] });
  vi.mocked(native.inspectReviewChange).mockResolvedValue(checked);
});
async function inspect() {
  await userEvent.type(screen.getByRole('spinbutton', { name: 'Merge request number' }), '4');
  await waitFor(() => expect(screen.getByRole('button', { name: 'Check merge request' })).toBeEnabled());
  await userEvent.click(screen.getByRole('button', { name: 'Check merge request' }));
  await screen.findByText('Risk analysis with verification testing');
}
it('keeps optional repository setup local until a Product repository is selected', () => {
  render(<DevOpsCodeReviewSetup {...props} options={{ ...options, sources: [] }} />);
  expect(native.readReviewCredentials).not.toHaveBeenCalled();
  expect(api.listDevOpsBindings).not.toHaveBeenCalled();
  expect(screen.getByRole('button', { name: 'Check merge request' })).toBeDisabled();
});
it('derives comparison and depth without registering or launching analysis', async () => {
  render(<DevOpsCodeReviewSetup {...props} />);
  await inspect();
  expect(screen.getByText(/candidate → demos-2-3/)).toBeVisible();
  expect(screen.getByText(/target branch’s .aws-code-review.yaml/)).toBeVisible();
  expect(native.connectReviewRepository).not.toHaveBeenCalled();
  expect(api.submitDevOpsRun).not.toHaveBeenCalled();
  expect(screen.getByRole('button', { name: 'Connect repository to AWS' })).toBeDisabled();
});
it('retains original setup request and key after a lost response', async () => {
  vi.mocked(native.connectReviewRepository).mockRejectedValueOnce(new Error('Response lost')).mockResolvedValue({ operation_id: 'operation',
    state: 'succeeded', revision: 4, selection, gaps: [], native: { service_id: 'native-service', association_id: 'association' } });
  render(<DevOpsCodeReviewSetup {...props} />);
  await inspect();
  await userEvent.click(screen.getByRole('checkbox', { name: /Allow AWS DevOps Agent/ }));
  await userEvent.click(screen.getByRole('button', { name: 'Connect repository to AWS' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Response lost');
  await userEvent.click(screen.getByRole('button', { name: 'Connect repository to AWS' }));
  await waitFor(() => expect(native.connectReviewRepository).toHaveBeenCalledTimes(2));
  expect(vi.mocked(native.connectReviewRepository).mock.calls[0]).toEqual(vi.mocked(native.connectReviewRepository).mock.calls[1]);
  expect(api.submitDevOpsRun).not.toHaveBeenCalled();
});
it('submits the saved exact merge-request contract and opens the real run', async () => {
  vi.mocked(api.submitDevOpsRun).mockResolvedValue({ value: { run_id: 'actual-run' }, etag: 'run-etag' } as api.Versioned<api.DevOpsRun>);
  render(<DevOpsCodeReviewSetup {...props} configuration={config(true)} />);
  await inspect();
  await userEvent.click(screen.getByRole('button', { name: 'Run code change review' }));
  await waitFor(() => expect(props.onRun).toHaveBeenCalledWith('actual-run'));
  expect(api.submitDevOpsRun).toHaveBeenCalledWith('product', 'project', expect.objectContaining({ configuration_revision: 5,
    capability: 'release_readiness', binding_id: 'binding', devops_input: { kind: 'release_readiness', repository_ref: reference,
      base_revision: 'a'.repeat(40), head_revision: 'b'.repeat(40), code_review: { change_number: 4, review_depth: 'verification-testing' } } }), expect.any(String));
  expect(native.connectReviewRepository).not.toHaveBeenCalled();
});

it('saves the inspected MR number and source override while retaining unrelated choices', async () => {
  const configuration = config(true);
  delete configuration.value.settings.devops.code_review!.change_number;
  configuration.value.settings.overrides = [{ field: 'purpose', value: 'Existing purpose', reason: 'Existing user choice' }];
  vi.mocked(api.saveDevOpsConfiguration).mockResolvedValue(configuration);
  render(<DevOpsCodeReviewSetup {...props} configuration={configuration} />);
  await inspect();
  expect(screen.getByRole('button', { name: 'Run code change review' })).toBeDisabled();
  await userEvent.click(screen.getByRole('button', { name: 'Save selected change' }));
  await waitFor(() => expect(api.saveDevOpsConfiguration).toHaveBeenCalled());
  const request = vi.mocked(api.saveDevOpsConfiguration).mock.calls[0][2];
  expect(request.devops?.code_review).toEqual({ ...selection, change_number: 4 });
  expect(request.source_refs).toEqual([{ ...reference, record_revision: checked.base_revision }, reference]);
  expect(request.overrides).toEqual([configuration.value.settings.overrides[0],
    { field: 'source_refs', value: request.source_refs, reason: expect.any(String) }]);
  expect(api.submitDevOpsRun).not.toHaveBeenCalled();
});

it('reconciles the original connection without a current credential or merge-request recheck', async () => {
  const request: native.CodeReviewSetupRequest = { configuration_revision: 3, credential_revision: 1, repository_ref: reference,
    automatic_review: false, verification_testing: true, review_depth: 'verification-testing', acknowledge_credential_export: true };
  vi.mocked(native.readReviewCredentials).mockResolvedValue({ available: true,
    repositories: [{ native_project_id: 31, enabled: true, revision: 2, status: 'expired', repository: 'team/repo' }] });
  vi.mocked(native.readReviewOperations).mockResolvedValue({ items: [{ operation_id: 'original', state: 'associating', revision: 3,
    selection: null, gaps: [], native: { service_id: 'native-service' }, request, idempotency_key: 'original-operation-key' }] });
  vi.mocked(native.connectReviewRepository).mockResolvedValue({ operation_id: 'original', state: 'succeeded', revision: 4,
    selection, gaps: [], native: { service_id: 'native-service', association_id: 'association' } });
  render(<DevOpsCodeReviewSetup {...props} />);
  await userEvent.click(await screen.findByRole('button', { name: 'Check existing connection operation' }));
  await waitFor(() => expect(native.connectReviewRepository).toHaveBeenCalledWith('product', 'project', 'binding', request, 'original-operation-key', true));
  expect(native.inspectReviewChange).not.toHaveBeenCalled();
  expect(native.prepareReviewCredential).not.toHaveBeenCalled();
  expect(api.submitDevOpsRun).not.toHaveBeenCalled();
});
