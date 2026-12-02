import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import DevOpsIncidentSetup from '@/pages/products/services/DevOpsIncidentSetup';
import { apiClient } from '@/services/api';
import { listOwnerGrants } from '@/services/l5OwnerConsent';
import { saveDevOpsConfiguration, type DevOpsConfiguration } from '@/services/l5Services';
vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), requestWithEtag: vi.fn(), requestWithOptionalEtag: vi.fn(), request: vi.fn() } }));
vi.mock('@/services/l5OwnerConsent', () => ({ listOwnerGrants: vi.fn() }));
vi.mock('@/services/l5Services', async original => ({ ...await original<typeof import('@/services/l5Services')>(), saveDevOpsConfiguration: vi.fn() }));
vi.mock('@/pages/products/services/DevOpsReleaseSetup', () => ({ ReleaseForm: ({ children }: { children: React.ReactNode }) => <>{children}<p>ADP Agent setup progress</p></> }));
const arn = 'arn:aws:cloudwatch:us-east-1:123456789012:alarm:adp-devops-errors';
const environment = { record_id: 'environment', record_type: 'environment' };
const manual = { trigger_id: 'manual', kind: 'manual', capability: 'investigation', binding_id: 'binding', environment_ref: environment,
  resource_refs: [{ record_id: 'arn:aws:lambda:us-east-1:123456789012:function:app' }], telemetry_refs: [] };
const value = { configuration_id: 'config', revision: 1, hash: 'hash', settings: { enabled: true, source_refs: [environment],
  devops: { hosting_connection_ref: { record_id: 'connection' }, region: 'us-east-1', trigger_policies: [manual], incident_sources: [] } } } as unknown as DevOpsConfiguration;
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(listOwnerGrants).mockResolvedValue({ items: [] });
  vi.mocked(apiClient.get).mockResolvedValue({ configuration_revision: 1, receiver: { state: 'ready' }, alarms: [{ alarm_arn: arn, name: 'Application errors', state: 'OK', alarm_revision: 'revision' }] });
  vi.mocked(apiClient.requestWithEtag).mockResolvedValue({ value: { budget_amount_usd: '5', exposure_usd: '0', policy_ref: { record_id: 'product-allowance' } }, etag: 'budget' });
  vi.mocked(apiClient.requestWithOptionalEtag).mockResolvedValue({ value: { budget_amount_usd: '5', exposure_usd: '0', policy_ref: { record_id: 'product-allowance' } }, etag: 'budget' });
});
afterEach(cleanup);
it('preserves code-review setup and uses the investigation environment when manual triggers and sources are reordered', async () => {
  const repository = { record_id: 'repository', record_type: 'repository_commit' };
  const release = { kind: 'manual', capability: 'release_readiness', trigger_id: 'review', binding_id: 'repository-binding', source_refs: [repository] };
  const selected = { ...value, settings: { ...value.settings, source_refs: [repository, environment],
    capabilities: ['release_readiness', 'prevention', 'investigation'],
    devops: { ...value.settings.devops, code_review: { repository_ref: repository }, operational_review: { mode: 'read_only', schedule_mode: 'bounded_once' },
      trigger_policies: [release, manual] } } } as unknown as DevOpsConfiguration;
  render(<DevOpsIncidentSetup productId="p" projectId="j" tenantId="t" configuration={{ value: selected, etag: 'etag' }} onSaved={vi.fn()} onManageAccess={vi.fn()} />);
  await userEvent.click(await screen.findByLabelText(/Application errors/));
  expect(apiClient.get).toHaveBeenCalledWith('/v1/products/p/projects/j/services/devops/bindings/binding/alarms', expect.any(AbortSignal));
  await userEvent.click(screen.getByLabelText('Automatically investigate selected alarms'));
  await userEvent.click(screen.getByRole('button', { name: 'Save alarm routing' }));
  await waitFor(() => expect(saveDevOpsConfiguration).toHaveBeenCalledOnce());
  const saved = vi.mocked(saveDevOpsConfiguration).mock.calls[0][2];
  expect(saved.capabilities).toEqual(selected.settings.capabilities);
  expect(saved.devops?.code_review).toEqual(selected.settings.devops.code_review);
  expect(saved.devops?.operational_review).toEqual(selected.settings.devops.operational_review);
  expect(saved.devops?.trigger_policies).toEqual([release, manual, expect.objectContaining({ kind: 'native_event', capability: 'investigation',
    binding_id: 'binding', environment_ref: environment, environment_refs: [environment] })]);
  expect(saved.devops?.incident_sources).toEqual([expect.objectContaining({ source_ref: environment, environment_ref: environment })]);
});
it('creates a first allowance without an existing revision, using create-only preconditions', async () => {
  vi.mocked(apiClient.requestWithOptionalEtag).mockResolvedValue({ value: { budget_amount_usd: null, exposure_usd: '0', policy_ref: null }, etag: null });
  render(<DevOpsIncidentSetup productId="p" projectId="j" tenantId="t" configuration={{ value, etag: 'etag' }} onSaved={vi.fn()} onManageAccess={vi.fn()} />);
  await waitFor(() => expect(apiClient.requestWithOptionalEtag).toHaveBeenCalled());
  expect(screen.queryByText(/did not return a revision token/)).not.toBeInTheDocument();
  await userEvent.click(await screen.findByLabelText(/Application errors/));
  await userEvent.click(screen.getByLabelText('Automatically investigate selected alarms'));
  await userEvent.type(screen.getByLabelText(/Daily allowance/), '5');
  await userEvent.click(screen.getByRole('button', { name: 'Save alarm routing' }));
  await waitFor(() => expect(apiClient.requestWithEtag).toHaveBeenCalledWith(expect.stringContaining('/budget/daily'), expect.objectContaining({
    method: 'PUT', headers: { 'If-None-Match': '*' },
  })));
  expect(saveDevOpsConfiguration).toHaveBeenCalled();
});
it('still rejects an existing allowance without its revision token', async () => {
  vi.mocked(apiClient.requestWithOptionalEtag).mockResolvedValue({ value: { budget_amount_usd: '5', exposure_usd: '0', policy_ref: { record_id: 'product-allowance' } }, etag: null });
  render(<DevOpsIncidentSetup productId="p" projectId="j" tenantId="t" configuration={{ value, etag: 'etag' }} onSaved={vi.fn()} onManageAccess={vi.fn()} />);
  expect(await screen.findByRole('alert')).toHaveTextContent('did not return a revision token');
  expect(apiClient.requestWithEtag).not.toHaveBeenCalled();
});
it.each([
  ['lambda:us-east-1:123456789012:function:app', 'Create error alarm', 'Errors', 0, 1],
  ['ecs:us-east-1:123456789012:service/cluster/service', 'Create CPU alarm', 'CPUUtilization', 80, 3],
] as const)('creates the appropriate alarm for the selected %s workload', async (resource, label, metric, threshold, evaluations) => {
  vi.mocked(apiClient.get).mockResolvedValue({ configuration_revision: 1, receiver: { state: 'ready' }, alarms: [] });
  const selected = { ...value, settings: { ...value.settings, devops: { ...value.settings.devops,
    trigger_policies: [{ ...manual, resource_refs: [{ record_id: `arn:aws:${resource}` }] }] } } } as unknown as DevOpsConfiguration;
  render(<DevOpsIncidentSetup productId="p" projectId="j" tenantId="t" configuration={{ value: selected, etag: 'etag' }} onSaved={vi.fn()} onManageAccess={vi.fn()} />);
  await userEvent.click(await screen.findByText('Create a workload alarm'));
  await userEvent.click(screen.getByRole('button', { name: label }));
  await waitFor(() => expect(apiClient.request).toHaveBeenCalledWith('/v1/products/p/projects/j/services/devops/bindings/binding/alarms', {
    method: 'POST', headers: { 'Idempotency-Key': expect.any(String) },
    body: { configuration_revision: 1, metric, threshold, period_seconds: 60, evaluation_periods: evaluations },
  }));
  expect(saveDevOpsConfiguration).not.toHaveBeenCalled();
});
it('saves selected workload alarms and retains the same request after a lost response', async () => {
  vi.mocked(saveDevOpsConfiguration).mockRejectedValueOnce(new Error('Response lost')).mockResolvedValueOnce({ value, etag: 'next' });
  render(<DevOpsIncidentSetup productId="p" projectId="j" tenantId="t" configuration={{ value, etag: 'etag' }} onSaved={vi.fn()} onManageAccess={vi.fn()} />);
  await userEvent.click(await screen.findByLabelText(/Application errors/));
  await userEvent.click(screen.getByLabelText('Automatically investigate selected alarms'));
  await userEvent.click(screen.getByRole('button', { name: 'Save alarm routing' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Response lost');
  await userEvent.click(screen.getByRole('button', { name: 'Retry save' }));
  expect(vi.mocked(saveDevOpsConfiguration).mock.calls[1]).toEqual(vi.mocked(saveDevOpsConfiguration).mock.calls[0]);
  const settings = vi.mocked(saveDevOpsConfiguration).mock.calls[0][2];
  expect(settings.devops.incident_sources).toEqual([expect.objectContaining({ alarm_arn: arn, alarm_revision: 'revision', environment_ref: environment })]);
  expect(settings.devops.trigger_policies).toEqual([manual, expect.objectContaining({ kind: 'native_event', paused: false })]);
  expect(apiClient.request).not.toHaveBeenCalled();
});
it('shows missing permission and keeps the controlled alarm test unavailable until access is granted', async () => {
  const onManageAccess = vi.fn();
  const selected = { ...value, settings: { ...value.settings, devops: { ...value.settings.devops,
    trigger_policies: [manual, { ...manual, kind: 'native_event', paused: false }], incident_sources: [{ alarm_arn: arn }] } } } as unknown as DevOpsConfiguration;
  render(<DevOpsIncidentSetup productId="p" projectId="j" tenantId="t" configuration={{ value: selected, etag: 'etag' }} onSaved={vi.fn()} onManageAccess={onManageAccess} />);
  await waitFor(() => expect(listOwnerGrants).toHaveBeenCalled());
  expect(screen.getByText(/Access approval needed/)).toBeVisible();
  await userEvent.click(screen.getByRole('button', { name: 'Approve access' }));
  expect(onManageAccess).toHaveBeenCalledOnce();
  await userEvent.click(screen.getByText('Test alarm delivery'));
  expect(screen.getByRole('button', { name: 'Send controlled test alarm' })).toBeDisabled();
});

it('refreshes saved routing on a new configuration revision while retaining user edits', async () => {
  const props = { productId: 'p', projectId: 'j', tenantId: 't', onSaved: vi.fn(), onManageAccess: vi.fn() };
  const { rerender } = render(<DevOpsIncidentSetup {...props} configuration={{ value, etag: 'etag' }} />);
  await screen.findByLabelText(/Application errors/);
  await userEvent.type(screen.getByLabelText('Investigation guidance'), 'Keep my guidance');
  const saved = { ...value, revision: 2, settings: { ...value.settings, devops: { ...value.settings.devops,
    trigger_policies: [manual, { ...manual, kind: 'native_event', paused: false }],
    incident_sources: [{ alarm_arn: arn, investigation_guidance: 'Agent guidance' }] } } } as unknown as DevOpsConfiguration;
  rerender(<DevOpsIncidentSetup {...props} configuration={{ value: saved, etag: 'new' }} />);
  await waitFor(() => expect(screen.getByLabelText('Automatically investigate selected alarms')).toBeChecked());
  expect(screen.getByLabelText(/Application errors/)).toBeChecked();
  expect(screen.getByLabelText('Investigation guidance')).toHaveValue('Keep my guidance');
});

it('retains original save preconditions when configuration refreshes after a lost response', async () => {
  vi.mocked(saveDevOpsConfiguration).mockRejectedValue(new Error('Response lost'));
  const props = { productId: 'p', projectId: 'j', tenantId: 't', onSaved: vi.fn(), onManageAccess: vi.fn() };
  const { rerender } = render(<DevOpsIncidentSetup {...props} configuration={{ value, etag: 'original-etag' }} />);
  await userEvent.click(await screen.findByLabelText(/Application errors/));
  await userEvent.click(screen.getByLabelText('Automatically investigate selected alarms'));
  await userEvent.click(screen.getByRole('button', { name: 'Save alarm routing' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Response lost');
  vi.mocked(apiClient.get).mockResolvedValue({ configuration_revision: 2, receiver: { state: 'ready' },
    alarms: [{ alarm_arn: arn, name: 'Application errors', state: 'OK', alarm_revision: 'revision' }] });
  rerender(<DevOpsIncidentSetup {...props} configuration={{ value: { ...value, revision: 2 }, etag: 'new-etag' }} />);
  await waitFor(() => expect(apiClient.get).toHaveBeenCalledTimes(2));
  await userEvent.click(screen.getByRole('button', { name: 'Retry save' }));
  expect(vi.mocked(saveDevOpsConfiguration).mock.calls[1]).toEqual(vi.mocked(saveDevOpsConfiguration).mock.calls[0]);
});
