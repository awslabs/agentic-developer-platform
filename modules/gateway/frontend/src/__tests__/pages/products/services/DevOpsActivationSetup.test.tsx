import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import DevOpsActivationSetup from '@/pages/products/services/DevOpsActivationSetup';
import { getDevOpsBindingOperation, getDevOpsConfiguration, saveDevOpsConfiguration } from '@/services/l5Services';
import { listOwnerGrants } from '@/services/l5OwnerConsent';
import * as api from '@/services/devOpsActivation';
import * as setupApi from '@/services/l5SetupAgent';
import { readTaskEvents } from '@/services/taskActivity';
import { binding, configuration, consent, grant, limits, policy, resources, selection, storageKey } from '../../../fixtures/devOpsActivation';

vi.mock('@/services/taskActivity', () => ({ readTaskEvents: vi.fn().mockResolvedValue(undefined) }));
vi.mock('@/services/l5SetupAgent', async importOriginal => ({ ...await importOriginal<typeof setupApi>(),
  readSetupDraft: vi.fn(), prepareSetupTask: vi.fn(), submitSetupTask: vi.fn(), readSetupTask: vi.fn(), downloadSetupDocument: vi.fn(),
}));

vi.mock('@/services/l5Services', async importOriginal => ({ ...await importOriginal<typeof import('@/services/l5Services')>(),
  getDevOpsConfiguration: vi.fn(), getDevOpsBindingOperation: vi.fn(), saveDevOpsConfiguration: vi.fn() }));
vi.mock('@/services/l5OwnerConsent', async importOriginal => ({ ...await importOriginal<typeof import('@/services/l5OwnerConsent')>(), listOwnerGrants: vi.fn() }));
vi.mock('@/services/devOpsActivation', async importOriginal => ({ ...await importOriginal<typeof import('@/services/devOpsActivation')>(),
  listResourceBindings: vi.fn(), readResourceBinding: vi.fn(), previewResourceConsent: vi.fn(), grantResourceConsent: vi.fn(),
  prepareResourceSelection: vi.fn(), discoverWorkloads: vi.fn(),
  verifyResource: vi.fn(), readVerifiedResources: vi.fn(), readResourceAccessPolicy: vi.fn(), activateInvestigation: vi.fn(), readDevOpsConfigurationVersion: vi.fn() }));

const current = { value: configuration, etag: '"config-hash"' };
const operation = { operation_id: 'operation', action: 'check' as const, binding_id: 'binding', revision: 1, state: 'succeeded', gaps: [] };
const renderSetup = () => {
  const onActivated = vi.fn();
  return { ...render(<DevOpsActivationSetup productId="product" projectId="project" configuration={current} onActivated={onActivated} />), onActivated };
};
const click = (name: string) => userEvent.click(screen.getByRole('button', { name }));
const read = () => click('Load workload setup');
async function prepareConsent() {
  await read();
  await userEvent.selectOptions(screen.getByLabelText('Resource verification binding'), 'binding');
  await userEvent.selectOptions(screen.getByLabelText('Workload type'), 'lambda');
  await userEvent.click(screen.getByRole('checkbox', { name: 'Let ADP create the scoped workload reader' }));
  fireEvent.change(screen.getByLabelText('Existing resource IAM role ARN'), { target: { value: selection.role_arn } });
  fireEvent.change(screen.getByLabelText('Lambda function ARN'), { target: { value: selection.resource_arn } });
  fireEvent.change(screen.getByLabelText('CloudWatch log-group ARN ending in :*'), { target: { value: selection.telemetry_arn } });
  await click('Review resource consent scope');
  fireEvent.change(screen.getByLabelText('Resource consent expiry (UTC)'), { target: { value: consent.body.expires_at } });
  await userEvent.click(screen.getByRole('checkbox', { name: 'I reviewed the complete resource scope and its expiry.' }));
}
beforeEach(() => {
  vi.resetAllMocks(); sessionStorage.clear();
  vi.mocked(readTaskEvents).mockImplementation(async (_id, _cursor, signal) => new Promise<void>(resolve => signal.addEventListener('abort', () => resolve(), { once: true })));
  vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2030-01-01T00:01:00Z'));
  vi.mocked(getDevOpsConfiguration).mockResolvedValue(current);
  vi.mocked(listOwnerGrants).mockResolvedValue({ items: [] });
  vi.mocked(api.listResourceBindings).mockResolvedValue({ items: [binding] });
  vi.mocked(api.discoverWorkloads).mockResolvedValue({ binding_id: 'binding', configuration_hash: configuration.hash, items: [], suggested_selection: null });
  vi.mocked(api.readResourceBinding).mockResolvedValue({ value: binding, etag: '"binding-4"' });
  vi.mocked(api.prepareResourceSelection).mockResolvedValue({ resource_selection: selection, managed_role: null });
  vi.mocked(api.previewResourceConsent).mockResolvedValue({ value: { scope: consent.scope, scope_digest: consent.body.scope_digest, maximum_lifetime_seconds: 86400 }, etag: consent.etag });
  vi.mocked(api.grantResourceConsent).mockResolvedValue({ value: grant, etag: '"1"' });
  vi.mocked(api.verifyResource).mockResolvedValue({ value: operation, etag: '"1"' });
  vi.mocked(getDevOpsBindingOperation).mockResolvedValue(operation);
  vi.mocked(api.readVerifiedResources).mockResolvedValue(resources);
  vi.mocked(api.readResourceAccessPolicy).mockResolvedValue(policy);
  vi.mocked(setupApi.readSetupDraft).mockResolvedValue({ schema_version: 'l5.setup-autofill.v1', capability: 'investigation', revision: 0,
    values: {}, selection: null, task: null, fields: ['binding_id', 'workload_kind', 'resource_arn', 'telemetry_arn', 'reader_mode', 'role_arn'],
    options: [{ binding_id: 'env', kind: 'environment', provider: 'aws', label: 'Application', native_id: 'us-east-1', namespace: '123456789012', connection_id: configuration.settings.devops.hosting_connection_ref.record_id, revision: 1, status: 'healthy' }],
    profile_revision: 1, runtime_ready: false, runtime_gaps: [] });
});
afterEach(() => vi.restoreAllMocks());

describe('explicit DevOps resource and activation setup', () => {
  it.each([false, true])('refreshes access Task readback without changing configuration and rejects a blocked binding (%s)', async blockedBinding => {
    const task: setupApi.SetupTask = { task_id: 'task', status: 'running', idempotency_key: 'key',
      execution: { phase: 'ready' }, request: { inputs: { l5_setup: {
        context_id: 'context', capability: 'investigation', selection: { environment_binding_id: 'env', repository_binding_id: null },
        execution: { mode: 'configure_access' }, evidence: [{ id: 'incident_setup', value: {
          configuration_hash: configuration.hash, binding_id: binding.binding_id, binding_generation: binding.generation,
        } }],
      } } } };
    const draft = await setupApi.readSetupDraft('product', 'project', 'investigation');
    vi.mocked(setupApi.readSetupDraft).mockResolvedValue({ ...draft, task, selection: task.request.inputs.l5_setup.selection });
    let finish!: (snapshot: setupApi.SetupTaskSnapshot) => void;
    vi.mocked(setupApi.readSetupTask).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    vi.mocked(setupApi.downloadSetupDocument).mockResolvedValue({ schema_version: 'l5.setup-autofill.v1',
      context_id: 'context', capability: 'investigation', values: {}, sources: {}, notes: [] });
    const { onActivated } = renderSetup();
    await read();
    await waitFor(() => expect(setupApi.readSetupTask).toHaveBeenCalled());
    const verified = { ...binding, generation: 3, revision: 5, ...(blockedBinding ? { state: 'blocked', gaps: ['access_denied'] } : {}) };
    vi.mocked(api.listResourceBindings).mockResolvedValue({ items: [verified] });
    vi.mocked(api.readResourceBinding).mockResolvedValue({ value: verified, etag: '"binding-5"' });
    vi.mocked(api.readResourceAccessPolicy).mockResolvedValue({ ...policy, document: { ...policy.document, binding_generation: 3, binding_revision: 5 } });
    await act(async () => finish({ task_id: 'task', status: 'completed', input_request: null, result: { artifact_ids: ['artifact'] }, error: null }));
    if (blockedBinding) {
      expect(await screen.findByRole('alert')).toHaveTextContent('Resolve the selected binding gaps');
      expect(api.readVerifiedResources).not.toHaveBeenCalled();
    } else {
      expect(await screen.findByText(/Verified workload references and access policy read/)).toBeVisible();
      expect(api.readResourceAccessPolicy).toHaveBeenCalledWith('product', 'project', 'binding');
    }
    expect(onActivated).not.toHaveBeenCalled();
    expect(api.grantResourceConsent).not.toHaveBeenCalled();
    expect(api.verifyResource).not.toHaveBeenCalled();
    expect(api.activateInvestigation).not.toHaveBeenCalled();
  });
  it('allows discovery of active setup without exposing mutation controls', async () => {
    const activeConfig = { ...current, value: { ...configuration, settings: { ...configuration.settings, enabled: true } } };
    vi.mocked(getDevOpsConfiguration).mockResolvedValue(activeConfig);
    render(<DevOpsActivationSetup productId="product" projectId="project" configuration={activeConfig} onActivated={vi.fn()} />);
    await read();
    expect(await screen.findByRole('button', { name: 'Populate setup' })).toBeVisible();
    expect(screen.getByText('ADP Agent can inspect this setup without changing your active investigations.')).toBeVisible();
    expect(screen.queryByLabelText('Resource verification binding')).not.toBeInTheDocument();
    expect(api.grantResourceConsent).not.toHaveBeenCalled();
    expect(api.verifyResource).not.toHaveBeenCalled();
    expect(api.activateInvestigation).not.toHaveBeenCalled();
  });
  it.each(['populate', 'edited', 'stale_binding'])('populates current workload controls and preserves newer setup (%s)', async mode => {
    const edited = mode === 'edited';
    const values = { binding_id: 'binding', workload_kind: 'lambda', resource_arn: selection.resource_arn,
      telemetry_arn: selection.telemetry_arn, reader_mode: 'existing', role_arn: selection.role_arn };
    const task: setupApi.SetupTask = { task_id: 'task', status: 'running', idempotency_key: 'key', request: { inputs: { l5_setup: {
      context_id: 'context', capability: 'investigation', selection: { environment_binding_id: 'env', repository_binding_id: null },
      evidence: [{ id: 'incident_setup', value: { configuration_hash: configuration.hash, binding_id: binding.binding_id,
        binding_generation: binding.generation - (mode === 'stale_binding' ? 1 : 0) } }],
    } } } };
    const doc: setupApi.SetupDocument = { schema_version: 'l5.setup-autofill.v1', context_id: 'context', capability: 'investigation', values,
      sources: Object.fromEntries(Object.keys(values).map(key => [key, 'saved_workload'])), notes: [] };
    let finish!: (snapshot: setupApi.SetupTaskSnapshot) => void;
    vi.mocked(setupApi.readSetupTask).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    vi.mocked(setupApi.downloadSetupDocument).mockResolvedValue(doc);
    vi.mocked(setupApi.prepareSetupTask).mockImplementation(async () => ({ ...(await setupApi.readSetupDraft('product', 'project', 'investigation')), task }));
    vi.mocked(setupApi.submitSetupTask).mockResolvedValue({ task_id: 'task', status: 'running' });
    renderSetup(); await read();
    await userEvent.click(await screen.findByRole('button', { name: 'Populate setup' }));
    await waitFor(() => expect(setupApi.readSetupTask).toHaveBeenCalled());
    if (edited) fireEvent.change(screen.getByLabelText('ECS service ARN'), { target: { value: 'my-edited-service' } });
    await act(async () => finish({ task_id: 'task', status: 'completed', input_request: null, result: { artifact_ids: ['artifact'] }, error: null }));
    await waitFor(() => expect(setupApi.downloadSetupDocument).toHaveBeenCalled());
    if (mode === 'stale_binding') {
      expect(await screen.findByText(/The setup changed while ADP Agent was running/)).toBeVisible();
      expect(screen.getByLabelText('ECS service ARN')).toHaveValue('');
    } else if (edited) expect(screen.getByLabelText('ECS service ARN')).toHaveValue('my-edited-service');
    else {
      await waitFor(() => expect(screen.getByLabelText('Lambda function ARN')).toHaveValue(selection.resource_arn));
      expect(screen.getByLabelText('CloudWatch log-group ARN ending in :*')).toHaveValue(selection.telemetry_arn);
      expect(screen.getByLabelText('Existing resource IAM role ARN')).toHaveValue(selection.role_arn);
    }
    expect(api.grantResourceConsent).not.toHaveBeenCalled();
    expect(api.verifyResource).not.toHaveBeenCalled();
    expect(api.activateInvestigation).not.toHaveBeenCalled();
  });
  it('fills one discovered workload and logs for review without starting setup or investigation', async () => {
    const suggestion = { workload_kind: 'lambda' as const, resource_arn: selection.resource_arn, telemetry_arn: selection.telemetry_arn, manage_role: true as const };
    vi.mocked(api.discoverWorkloads).mockResolvedValue({ binding_id: 'binding', configuration_hash: configuration.hash,
      items: [{ arn: suggestion.resource_arn, kind: 'lambda', label: 'Application' }, { arn: suggestion.telemetry_arn, kind: 'logs', label: 'Application' }],
      suggested_selection: suggestion });
    renderSetup(); await read();
    expect(screen.getByLabelText('Resource verification binding')).toHaveValue('binding');
    expect(screen.getByLabelText('Lambda function ARN')).toHaveValue(selection.resource_arn);
    expect(screen.getByLabelText('Lambda function ARN')).toBeVisible();
    expect(screen.getByLabelText('CloudWatch log-group ARN ending in :*')).toBeVisible();
    expect(screen.getByLabelText('CloudWatch log-group ARN ending in :*')).toHaveValue(selection.telemetry_arn);
    expect(screen.getByText(/Workload and logs filled from the Product AWS environment/)).toBeVisible();
    expect(api.grantResourceConsent).not.toHaveBeenCalled();
    expect(api.verifyResource).not.toHaveBeenCalled();
    await click('Review resource consent scope');
    expect(api.prepareResourceSelection).toHaveBeenCalledWith('product', 'project', 'binding', current.etag, suggestion);
    expect(api.activateInvestigation).not.toHaveBeenCalled();
  });
  it('requires workspace selection when more than one matches the saved configuration', async () => {
    vi.mocked(api.listResourceBindings).mockResolvedValue({ items: [binding, { ...binding, binding_id: 'second' }] });
    renderSetup(); await read();
    expect(screen.getByLabelText('Resource verification binding')).toHaveValue('');
    expect(api.discoverWorkloads).not.toHaveBeenCalled();
  });
  it('does not overwrite an entered workload when discovery runs again', async () => {
    renderSetup(); await read();
    const custom = 'arn:aws:ecs:us-east-1:123456789012:service/cluster/selected';
    fireEvent.change(screen.getByLabelText('ECS service ARN'), { target: { value: custom } });
    vi.mocked(api.discoverWorkloads).mockResolvedValue({ binding_id: 'binding', configuration_hash: configuration.hash,
      items: [{ arn: selection.resource_arn, kind: 'lambda', label: 'Other' }, { arn: selection.telemetry_arn, kind: 'logs', label: 'Other' }],
      suggested_selection: { workload_kind: 'lambda', resource_arn: selection.resource_arn, telemetry_arn: selection.telemetry_arn, manage_role: true } });
    await click('Find Product workloads');
    expect(screen.getByLabelText('ECS service ARN')).toHaveValue(custom);
    expect(screen.getByLabelText('CloudWatch log-group ARN ending in :*')).toHaveValue('');
  });
  it('prepares the managed ECS selection through the API before consent, without starting work', async () => {
    const ecs = { ...selection, workload_kind: 'ecs' as const, cluster_name: 'application', manage_role: true as const,
      resource_arn: 'arn:aws:ecs:us-east-1:123456789012:service/application/api' };
    vi.mocked(api.prepareResourceSelection).mockResolvedValue({ resource_selection: ecs, managed_role: {} });
    vi.mocked(api.previewResourceConsent).mockResolvedValue({ value: { scope: { ...consent.scope, resource_selection: ecs },
      scope_digest: consent.body.scope_digest, maximum_lifetime_seconds: 86400 }, etag: consent.etag });
    renderSetup();
    await read();
    await userEvent.selectOptions(screen.getByLabelText('Resource verification binding'), 'binding');
    fireEvent.change(screen.getByLabelText('ECS service ARN'), { target: { value: ecs.resource_arn } });
    fireEvent.change(screen.getByLabelText('CloudWatch log-group ARN ending in :*'), { target: { value: ecs.telemetry_arn } });
    await click('Review resource consent scope');
    expect(api.prepareResourceSelection).toHaveBeenCalledWith('product', 'project', 'binding', current.etag,
      { workload_kind: 'ecs', resource_arn: ecs.resource_arn, telemetry_arn: ecs.telemetry_arn, manage_role: true });
    expect(api.previewResourceConsent).toHaveBeenCalledWith('product', 'project', expect.objectContaining({ resource_selection: ecs }));
    expect(api.grantResourceConsent).not.toHaveBeenCalled();
    expect(api.verifyResource).not.toHaveBeenCalled();
  });
  it('shows the denied provider step and the action needed to recover verification', async () => {
    vi.mocked(api.verifyResource).mockResolvedValue({ value: { ...operation, state: 'blocked',
      gaps: ['association_readback_denied'] }, etag: '"2"' });
    renderSetup(); await prepareConsent(); await click('Grant resource-verification consent');
    vi.mocked(listOwnerGrants).mockResolvedValue({ items: [grant] });
    await read();
    await userEvent.click(screen.getByRole('checkbox', { name: 'Verify the workload in the retained resource consent scope.' }));
    await click('Verify resource access');
    expect(screen.getAllByText(/AWS denied reading the workload connection/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/aidevops:GetAssociation access to the selected agent space/).length).toBeGreaterThan(0);
    expect(api.verifyResource).toHaveBeenCalledOnce();
    expect(api.activateInvestigation).not.toHaveBeenCalled();
  });
  it('performs no reads, grants, provider operations or configuration changes on mount', () => {
    renderSetup();
    expect(getDevOpsConfiguration).not.toHaveBeenCalled();
    expect(api.listResourceBindings).not.toHaveBeenCalled();
    expect(api.grantResourceConsent).not.toHaveBeenCalled();
    expect(api.verifyResource).not.toHaveBeenCalled();
    expect(api.activateInvestigation).not.toHaveBeenCalled();
  });
  it('persists explicit scope before granting and keeps verification a separate action', async () => {
    renderSetup(); await prepareConsent();
    expect(api.grantResourceConsent).not.toHaveBeenCalled();
    vi.mocked(api.grantResourceConsent).mockImplementation(async (_, __, receipt) => {
      expect(JSON.parse(sessionStorage.getItem(storageKey)!).consent).toEqual(receipt);
      return { value: grant, etag: '"1"' };
    });
    await click('Grant resource-verification consent');
    expect(api.grantResourceConsent).toHaveBeenCalledWith('product', 'project', expect.objectContaining({ body: consent.body, scope: consent.scope }));
    expect(api.verifyResource).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Verify resource access' })).toBeDisabled();
    vi.mocked(listOwnerGrants).mockResolvedValue({ items: [grant] });
    await read();
    await userEvent.click(screen.getByRole('checkbox', { name: 'Verify the workload in the retained resource consent scope.' }));
    await click('Verify resource access');
    expect(api.verifyResource).toHaveBeenCalledWith('product', 'project', expect.objectContaining({ etag: '"binding-4"', body: {
      action: 'check', configuration_revision: 3, binding_id: 'binding', resource_selection: selection } }));
    expect(api.activateInvestigation).not.toHaveBeenCalled();
  });
  it('permits separate resource consent while native UI consent remains active', async () => {
    vi.mocked(listOwnerGrants).mockResolvedValue({ items: [{ ...grant, delegation_id: 'native-grant', execution_scope: {
      ...consent.scope, purpose: 'devops_native_ui', control_action: 'devops_native_ui', operations: ['credential:session', 'browser:launch'],
    } }] });
    renderSetup(); await prepareConsent();
    expect(screen.getByRole('button', { name: 'Grant resource-verification consent' })).toBeEnabled();
    await click('Grant resource-verification consent');
    expect(api.grantResourceConsent).toHaveBeenCalledOnce();
    expect(api.verifyResource).not.toHaveBeenCalled();
  });
  it('reconciles lost consent responses and reuses the original key, expiry and reviewed scope', async () => {
    vi.mocked(api.grantResourceConsent).mockRejectedValueOnce({ status: 503 });
    renderSetup(); await prepareConsent(); await click('Grant resource-verification consent');
    const original = vi.mocked(api.grantResourceConsent).mock.calls[0][2];
    expect(await screen.findByRole('alert')).toHaveTextContent('Consent was not confirmed');
    expect(JSON.parse(sessionStorage.getItem(storageKey)!).consent.state).toBe('pending');
    await read(); await click('Review resource consent scope');
    expect(screen.getByLabelText('Resource consent expiry (UTC)')).toBeDisabled();
    await userEvent.click(screen.getByRole('checkbox', { name: 'I reviewed the complete resource scope and its expiry.' }));
    await click('Retry original resource consent');
    expect(vi.mocked(api.grantResourceConsent).mock.calls[1][2]).toEqual(original);
  });
  it('recovers an uncertain verification from storage and never replaces its original binding revision', async () => {
    const check = { key: 'original_verify_key', etag: '"original-binding-4"', state: 'pending',
      body: { action: 'check', configuration_revision: 3, binding_id: 'binding', resource_selection: selection } };
    sessionStorage.setItem(storageKey, JSON.stringify({ consent, check }));
    vi.mocked(listOwnerGrants).mockResolvedValue({ items: [grant] });
    vi.mocked(api.listResourceBindings).mockResolvedValue({ items: [{ ...binding, generation: 3, revision: 6 }] });
    renderSetup(); await read();
    await userEvent.click(screen.getByRole('checkbox', { name: 'Verify the workload in the retained resource consent scope.' }));
    await click('Retry original resource verification');
    expect(api.verifyResource).toHaveBeenCalledWith('product', 'project', check);
    expect(api.readResourceBinding).not.toHaveBeenCalled();
  });
  it('requires verified references and reviewed bounds before activating and stores the exact activation request', async () => {
    const { onActivated } = renderSetup(); await read();
    await userEvent.selectOptions(screen.getByLabelText('Resource verification binding'), 'binding');
    await click('Read verified workload references');
    fireEvent.change(screen.getByLabelText('Investigation classification'), { target: { value: 'internal' } });
    fireEvent.change(screen.getByLabelText('Cost estimate (USD)'), { target: { value: '1.25' } });
    fireEvent.change(screen.getByLabelText('Deadline in seconds (60–3600)'), { target: { value: '300' } });
    fireEvent.change(screen.getByLabelText('Maximum polls (1–60)'), { target: { value: '10' } });
    await click('Review Investigation activation');
    expect(screen.getByRole('button', { name: 'Activate manual Investigation' })).toBeDisabled();
    expect(api.activateInvestigation).not.toHaveBeenCalled();
    vi.mocked(api.activateInvestigation).mockImplementation(async (_, __, receipt) => {
      expect(JSON.parse(sessionStorage.getItem(storageKey)!).activation).toEqual(receipt);
      return { value: { ...configuration, hash: 'activated-hash', revision: 4, settings: receipt.body }, etag: '"activated-hash"' };
    });
    await userEvent.click(screen.getByRole('checkbox', { name: 'I reviewed these saved resources and run limits.' }));
    await click('Activate manual Investigation');
    expect(onActivated).toHaveBeenCalledTimes(1);
    expect(api.activateInvestigation).toHaveBeenCalledWith('product', 'project', expect.objectContaining({ etag: '"config-hash"', previous_revision: 3,
      body: expect.objectContaining({ enabled: true, limits: expect.objectContaining({ max_cost: '1.25', concurrency: 1 }) }) }));
    expect(api.verifyResource).not.toHaveBeenCalled();
  });
  it('confirms an activation lost across reload from exact configuration readback without another PUT', async () => {
    const body = api.buildActivation(configuration, binding, resources, policy, limits, Date.now());
    sessionStorage.setItem(storageKey, JSON.stringify({ activation: { key: 'original_activation_key', etag: current.etag, body,
      state: 'pending', configuration_id: 'config', previous_revision: 3 } }));
    vi.mocked(getDevOpsConfiguration).mockResolvedValue({ value: { ...configuration, revision: 4, hash: 'activated', settings: body }, etag: '"activated"' });
    const { onActivated } = renderSetup(); await read();
    expect(onActivated).toHaveBeenCalledTimes(1);
    expect(api.activateInvestigation).not.toHaveBeenCalled();
    expect(api.listResourceBindings).not.toHaveBeenCalled();
    expect(JSON.parse(sessionStorage.getItem(storageKey)!).activation.state).toBe('confirmed');
  });
  it('does not mark an already loaded activation revision stale when its receipt is recovered again', async () => {
    const body = api.buildActivation(configuration, binding, resources, policy, limits, Date.now());
    sessionStorage.setItem(storageKey, JSON.stringify({ activation: { key: 'original_activation_key', etag: current.etag, body,
      state: 'pending', configuration_id: 'config', previous_revision: 3 } }));
    const activated = { value: { ...configuration, revision: 4, hash: 'activated', settings: body }, etag: '"activated"' };
    vi.mocked(getDevOpsConfiguration).mockResolvedValue(activated);
    const onActivated = vi.fn();
    render(<DevOpsActivationSetup productId="product" projectId="project" configuration={activated} onActivated={onActivated} />);
    await read();
    expect(JSON.parse(sessionStorage.getItem(storageKey)!).activation.state).toBe('confirmed');
    await read();
    expect(onActivated).not.toHaveBeenCalled();
    expect(api.activateInvestigation).not.toHaveBeenCalled();
  });
  it('reconciles the original activation from history when later configuration edits already exist', async () => {
    const body = api.buildActivation(configuration, binding, resources, policy, limits, Date.now());
    sessionStorage.setItem(storageKey, JSON.stringify({ activation: { key: 'original_activation_key', etag: current.etag, body,
      state: 'pending', configuration_id: 'config', previous_revision: 3 } }));
    const latest = { value: { ...configuration, revision: 6, hash: 'latest' }, etag: '"latest"' };
    vi.mocked(getDevOpsConfiguration).mockResolvedValue(latest);
    vi.mocked(api.readDevOpsConfigurationVersion).mockResolvedValue({ value: { ...configuration, revision: 4, hash: 'activated', settings: body }, etag: '"activated"' });
    const { onActivated } = renderSetup(); await read();
    expect(api.readDevOpsConfigurationVersion).toHaveBeenCalledWith('product', 'project', 4);
    expect(onActivated).toHaveBeenCalledWith(latest, 4);
    expect(JSON.parse(sessionStorage.getItem(storageKey)!).activation.state).toBe('confirmed');
    expect(api.activateInvestigation).not.toHaveBeenCalled();
  });
  it.each(['changed', 'unavailable'])('keeps activation unresolved when historical evidence is %s', async kind => {
    const body = api.buildActivation(configuration, binding, resources, policy, limits, Date.now());
    sessionStorage.setItem(storageKey, JSON.stringify({ activation: { key: 'original_activation_key', etag: current.etag, body,
      state: 'pending', configuration_id: 'config', previous_revision: 3 } }));
    const latest = { value: { ...configuration, revision: 6, hash: 'latest' }, etag: '"latest"' };
    vi.mocked(getDevOpsConfiguration).mockResolvedValue(latest);
    if (kind === 'unavailable') vi.mocked(api.readDevOpsConfigurationVersion).mockRejectedValue({ status: 403 });
    else vi.mocked(api.readDevOpsConfigurationVersion).mockResolvedValue({ value: { ...configuration, revision: 4, hash: 'different' }, etag: '"different"' });
    const onActivated = vi.fn();
    render(<DevOpsActivationSetup productId="product" projectId="project" configuration={latest} onActivated={onActivated} />);
    await read();
    expect(await screen.findByRole('alert')).toHaveTextContent('Original activation is unresolved');
    expect(screen.getByRole('alert')).toHaveTextContent('revision 4');
    expect(JSON.parse(sessionStorage.getItem(storageKey)!).activation.state).toBe('pending');
    expect(onActivated).not.toHaveBeenCalled();
    expect(api.activateInvestigation).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Retry original Investigation activation' })).not.toBeInTheDocument();
  });
  it.each(['resource scope', 'telemetry connection', 'policy scope', 'owner', 'generation', 'binding revision', 'native space'])('rejects changed %s before displaying verified references', async kind => {
    if (kind === 'resource scope') vi.mocked(api.readVerifiedResources).mockResolvedValue({ ...resources, resource_refs: [{ ...resources.resource_refs[0], tenant_id: 'other' }] });
    if (kind === 'telemetry connection') vi.mocked(api.readVerifiedResources).mockResolvedValue({ ...resources, telemetry_refs: [{ ...resources.telemetry_refs[0], source_connection_id: 'other' }] });
    if (kind === 'policy scope') vi.mocked(api.readResourceAccessPolicy).mockResolvedValue({ ...policy, policy_ref: { ...policy.policy_ref, project_id: 'other' } });
    if (kind === 'owner') vi.mocked(api.readResourceAccessPolicy).mockResolvedValue({ ...policy, document: { ...policy.document, scope: { ...policy.document.scope, owner_id: 'other' } } });
    if (kind === 'generation') vi.mocked(api.readResourceAccessPolicy).mockResolvedValue({ ...policy, document: { ...policy.document, binding_generation: 3 } });
    if (kind === 'binding revision') vi.mocked(api.readResourceAccessPolicy).mockResolvedValue({ ...policy, document: { ...policy.document, binding_revision: 6 } });
    if (kind === 'native space') vi.mocked(api.readResourceAccessPolicy).mockResolvedValue({ ...policy, document: { ...policy.document, native_space_id: 'other' } });
    renderSetup(); await read();
    await userEvent.selectOptions(screen.getByLabelText('Resource verification binding'), 'binding');
    await click('Read verified workload references');
    expect(await screen.findByRole('alert')).toHaveTextContent('Verified resources are unavailable');
    expect(screen.queryByText('Verified workload and access policy')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Investigation classification')).not.toBeInTheDocument();
    expect(api.activateInvestigation).not.toHaveBeenCalled();
  });
  it('blocks a changed or denied configuration and retains draft entries during readback', async () => {
    renderSetup(); await prepareConsent();
    vi.mocked(getDevOpsConfiguration).mockRejectedValueOnce({ status: 403 });
    await read();
    expect(await screen.findByRole('alert')).toHaveTextContent('current Product and configuration owner');
    expect(screen.queryByRole('button', { name: 'Grant resource-verification consent' })).not.toBeInTheDocument();
    await read();
    expect(screen.getByLabelText('Lambda function ARN')).toHaveValue(selection.resource_arn);
    vi.mocked(api.previewResourceConsent).mockResolvedValueOnce({ value: { scope: { ...consent.scope, created_by: 'other-owner' }, scope_digest: consent.body.scope_digest, maximum_lifetime_seconds: 86400 }, etag: consent.etag });
    await click('Review resource consent scope');
    expect(await screen.findByRole('alert')).toHaveTextContent('consent scope changed');
    expect(api.grantResourceConsent).not.toHaveBeenCalled();
  });
  it('does not restore another owner’s pending receipts', async () => {
    sessionStorage.setItem(storageKey, JSON.stringify({ consent: { ...consent, state: 'pending' } }));
    const changed = { ...current, value: { ...configuration, scope: { ...configuration.scope, owner_id: 'new-owner' } } };
    vi.mocked(getDevOpsConfiguration).mockResolvedValue(changed);
    render(<DevOpsActivationSetup productId="product" projectId="project" configuration={changed} onActivated={vi.fn()} />);
    await read();
    expect(screen.queryByText(/outcome is uncertain/)).not.toBeInTheDocument();
    expect(api.grantResourceConsent).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Load workload setup' })).toBeEnabled());
  });
});


describe('editing an enabled investigation workload', () => {
  const activeConfiguration = () => ({ ...current, value: { ...configuration, settings: {
    ...api.buildActivation(configuration, binding, resources, policy, limits, Date.parse('2030-01-01T00:01:00Z')),
    devops: { ...api.buildActivation(configuration, binding, resources, policy, limits, Date.parse('2030-01-01T00:01:00Z')).devops,
      paused: true, browser_launch_policy: 'scoped_session' as const,
      incident_sources: [{ source_id: 'old-alarm' }],
    },
  } } });
  const newResource = 'arn:aws:lambda:us-east-1:123456789012:function:replacement';
  const newLogs = 'arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/replacement:*';
  const reviewChange = async () => {
    fireEvent.change(screen.getByLabelText('Lambda function ARN'), { target: { value: newResource } });
    fireEvent.change(screen.getByLabelText('CloudWatch log-group ARN ending in :*'), { target: { value: newLogs } });
    await userEvent.click(screen.getByRole('checkbox', { name: 'Pause new investigations and reset alarm selections for this workload change' }));
  };
  it('shows saved values as editable fields before any discovery and preserves edits during discovery', async () => {
    const configured = activeConfiguration();
    vi.mocked(getDevOpsConfiguration).mockResolvedValue(configured);
    render(<DevOpsActivationSetup productId="product" projectId="project" configuration={configured} onActivated={vi.fn()} />);
    expect(screen.getByLabelText('Lambda function ARN')).toHaveValue(selection.resource_arn);
    expect(screen.getByLabelText('Lambda function ARN')).toBeEnabled();
    expect(screen.getByLabelText('CloudWatch log-group ARN ending in :*')).toHaveValue(selection.telemetry_arn);
    await reviewChange(); await read(); await click('Find Product workloads');
    expect(api.discoverWorkloads).toHaveBeenCalledWith('product', 'project', 'binding');
    expect(screen.getByLabelText('Lambda function ARN')).toHaveValue(newResource);
    expect(screen.getByLabelText('CloudWatch log-group ARN ending in :*')).toHaveValue(newLogs);
    expect(saveDevOpsConfiguration).not.toHaveBeenCalled();
    expect(api.verifyResource).not.toHaveBeenCalled();
  });
  it('saves a disabled draft while retaining workspace, sign-in, pause and limits, then restores the unverified choices after reload', async () => {
    const configured = activeConfiguration();
    const onDraftSaved = vi.fn();
    vi.mocked(getDevOpsConfiguration).mockResolvedValue(configured);
    vi.mocked(saveDevOpsConfiguration).mockImplementation(async (_product, _project, body) => ({ value: {
      ...configured.value, revision: 4, hash: 'draft-hash', settings: body as typeof configured.value.settings,
    }, etag: '"draft-hash"' }));
    const view = render(<DevOpsActivationSetup productId="product" projectId="project" configuration={configured} onActivated={vi.fn()} onDraftSaved={onDraftSaved} />);
    await read(); await reviewChange(); await click('Save workload changes');
    await waitFor(() => expect(onDraftSaved).toHaveBeenCalledTimes(1));
    const saved = onDraftSaved.mock.calls[0][0];
    expect(saved.value.settings.enabled).toBe(false);
    expect(saved.value.settings.devops).toMatchObject({ incident_sources: [], trigger_policies: [], paused: true,
      browser_launch_policy: 'scoped_session', hosting_connection_ref: configured.value.settings.devops.hosting_connection_ref });
    expect(saved.value.settings.devops.access_policy_ref).toBeUndefined();
    expect(saved.value.settings.limits).toEqual(configured.value.settings.limits);
    expect(saved.value.settings.devops.accounts).toEqual(configuration.settings.devops.accounts);
    expect(JSON.stringify(saved.value.settings)).not.toContain('replacement');
    expect(api.verifyResource).not.toHaveBeenCalled();
    expect(api.activateInvestigation).not.toHaveBeenCalled();
    expect(api.grantResourceConsent).not.toHaveBeenCalled();
    view.unmount(); vi.mocked(getDevOpsConfiguration).mockResolvedValue(saved);
    render(<DevOpsActivationSetup productId="product" projectId="project" configuration={saved} onActivated={vi.fn()} />);
    await read();
    expect(screen.getByLabelText('Lambda function ARN')).toHaveValue(newResource);
    expect(screen.getByLabelText('CloudWatch log-group ARN ending in :*')).toHaveValue(newLogs);
    expect(screen.getByRole('button', { name: 'Review resource consent scope' })).toBeEnabled();
  });
  it('reconciles a saved change after a lost response without submitting twice', async () => {
    const configured = activeConfiguration();
    vi.mocked(getDevOpsConfiguration).mockResolvedValue(configured);
    vi.mocked(saveDevOpsConfiguration).mockRejectedValue({ status: 504 });
    const onDraftSaved = vi.fn();
    render(<DevOpsActivationSetup productId="product" projectId="project" configuration={configured} onActivated={vi.fn()} onDraftSaved={onDraftSaved} />);
    await read(); await reviewChange(); await click('Save workload changes');
    expect(await screen.findByRole('alert')).toHaveTextContent('Workload change was not confirmed');
    const receipt = JSON.parse(sessionStorage.getItem(storageKey)!).change as api.WorkloadChangeReceipt;
    expect(receipt.state).toBe('pending');
    vi.mocked(getDevOpsConfiguration).mockResolvedValue({ value: { ...configured.value, revision: 4, hash: 'draft-hash', settings: receipt.body }, etag: '"draft-hash"' });
    await read();
    expect(onDraftSaved).toHaveBeenCalledTimes(1);
    expect(saveDevOpsConfiguration).toHaveBeenCalledTimes(1);
    expect(JSON.parse(sessionStorage.getItem(storageKey)!).change.state).toBe('confirmed');
  });
  it('retains the original request key and body when retrying an uncommitted change', async () => {
    const configured = activeConfiguration();
    vi.mocked(getDevOpsConfiguration).mockResolvedValue(configured);
    vi.mocked(saveDevOpsConfiguration).mockRejectedValue({ status: 503 });
    render(<DevOpsActivationSetup productId="product" projectId="project" configuration={configured} onActivated={vi.fn()} />);
    await read(); await reviewChange(); await click('Save workload changes');
    await screen.findByRole('alert');
    expect(screen.getByLabelText('Lambda function ARN')).toBeDisabled();
    await read(); await click('Retry original workload change');
    expect(saveDevOpsConfiguration).toHaveBeenCalledTimes(2);
    expect(vi.mocked(saveDevOpsConfiguration).mock.calls[1]).toEqual(vi.mocked(saveDevOpsConfiguration).mock.calls[0]);
  });
  it.each(['stale', 'foreign'])('does not save a %s workload change', async mode => {
    const configured = activeConfiguration();
    vi.mocked(getDevOpsConfiguration).mockResolvedValue(configured);
    render(<DevOpsActivationSetup productId="product" projectId="project" configuration={configured} onActivated={vi.fn()} />);
    await read(); await reviewChange();
    if (mode === 'stale') vi.mocked(getDevOpsConfiguration).mockResolvedValue({ value: { ...configured.value, revision: 4, hash: 'changed' }, etag: '"changed"' });
    else {
      fireEvent.change(screen.getByLabelText('Lambda function ARN'), { target: { value: newResource.replace('123456789012', '999999999999') } });
      await userEvent.click(screen.getByRole('checkbox', { name: 'Pause new investigations and reset alarm selections for this workload change' }));
    }
    await click('Save workload changes');
    await screen.findByRole('alert');
    expect(saveDevOpsConfiguration).not.toHaveBeenCalled();
    expect(api.verifyResource).not.toHaveBeenCalled();
  });
});
