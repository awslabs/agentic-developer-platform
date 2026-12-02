import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, expect, it, vi } from 'vitest';
import SecuritySetupAgent from '@/pages/products/services/SecuritySetupAgent';
import * as api from '@/services/l5SetupAgent';
import { readTaskEvents, type TaskUpdate } from '@/services/taskActivity';
vi.mock('@/services/taskActivity', () => ({ readTaskEvents: vi.fn() }));
vi.mock('@/services/l5SetupAgent', async original => ({ ...await original<typeof api>(), readSetupDraft: vi.fn(),
  prepareSetupTask: vi.fn(), submitSetupTask: vi.fn(), readSetupTask: vi.fn(), downloadSetupDocument: vi.fn() }));
const connection = { tenant_id: 'tenant', project_id: 'project', source_connection_id: 'aws', record_type: 'connection', record_id: 'aws', record_revision: '1' };
const source = { ...connection, source_connection_id: 'github', record_type: 'repository_commit', record_id: 'repo', record_revision: 'a'.repeat(40) };
const selection = { repository_binding_id: 'repo-binding', environment_binding_id: 'env' };
const evidence = [{ id: 'target', kind: 'security_target', value: { connection_id: 'aws', region: 'us-east-1', reference: connection } },
  { id: 'source', kind: 'security_source', value: { source_id: 'source', reference: source, repository_binding_id: 'repo-binding' } }];
const task: api.SetupTask = { task_id: 'tsk_10000000-0000-4000-8000-000000000001', idempotency_key: 'prepared', status: 'completed',
  request: { persona: 'agent-task-gpt-l5-service-setup', inputs: { l5_setup: { service_id: 'security', context_id: 'ctx', capability: 'code_review',
    selection, current_values: {}, evidence, discovery: { version: 3 } } } }, discovery_reads: [{ kind: 'security_configuration' }, { kind: 'repository_file' }] };
const document: api.SetupDocument = { schema_version: 'l5.setup-autofill.v1', context_id: 'ctx', capability: 'code_review',
  values: { connection_id: 'aws', region: 'us-east-1', source_id: 'source', branch: 'main' },
  sources: { connection_id: 'target', region: 'target', source_id: 'source', branch: 'repository' }, notes: ['Saved setup requires native verification.'] };
const draft: api.SetupDraft = { schema_version: 'l5.setup-autofill.v1', capability: 'code_review', revision: 1, values: {}, selection, task,
  options: [{ binding_id: 'repo-binding', kind: 'repository', provider: 'github', connection_id: 'github', label: 'App', native_id: 'repo', namespace: 'example', revision: 1, status: 'healthy' },
    { binding_id: 'env', kind: 'environment', provider: 'aws', connection_id: 'aws', label: 'Development', native_id: 'us-east-1', namespace: '123456789012', revision: 1, status: 'healthy' }],
  fields: Object.keys(document.values), profile_revision: 1, runtime_ready: false, runtime_gaps: [] };
const props = { productId: 'product', projectId: 'project', tenantId: 'tenant', capability: 'code_review' as const,
  options: { sources: [source], connections: [connection], regions: ['us-east-1'], capabilities: ['code_review' as const], unavailable_reasons: [] } };
let update: (event: TaskUpdate) => void;
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.readSetupDraft).mockResolvedValue(draft);
  vi.mocked(api.prepareSetupTask).mockResolvedValue({ ...draft, task: { ...task, task_id: null, status: 'prepared' } });
  vi.mocked(api.submitSetupTask).mockResolvedValue({ task_id: task.task_id!, status: 'running' });
  vi.mocked(api.readSetupTask).mockResolvedValue({ task_id: task.task_id!, status: 'completed', input_request: null, error: null, result: { artifact_ids: [] } });
  vi.mocked(api.downloadSetupDocument).mockResolvedValue(document);
  vi.mocked(readTaskEvents).mockImplementation(async (_id, _cursor, signal, callback) => {
    update = callback;
    await new Promise<void>(resolve => signal.addEventListener('abort', () => resolve(), { once: true }));
  });
});
it('applies typed setup to the actual Security fields and displays completion without executing a scan', async () => {
  const populate = vi.fn(() => true);
  render(<SecuritySetupAgent {...props} current={{ connection, region: 'us-east-1', source }} onPopulate={populate} />);
  await waitFor(() => expect(populate).toHaveBeenCalledWith({ branch: { ...source, record_type: 'repository_branch', record_revision: 'main' } }));
  expect(screen.getByText('Set up with ADP Agent').closest('summary')).toHaveTextContent('Completed');
  expect(screen.queryByText('Configure and test automatically')).not.toBeInTheDocument();
  expect(api.submitSetupTask).not.toHaveBeenCalled();
});
it('retains user edits made while the Task result is loading', async () => {
  let complete!: (value: api.SetupDocument) => void;
  vi.mocked(api.downloadSetupDocument).mockImplementation(() => new Promise(resolve => { complete = resolve; }));
  const populate = vi.fn(() => true);
  const view = render(<SecuritySetupAgent {...props} current={{ connection, region: 'us-east-1', source }} onPopulate={populate} />);
  await waitFor(() => expect(api.downloadSetupDocument).toHaveBeenCalled());
  view.rerender(<SecuritySetupAgent {...props} current={{ connection, region: 'us-west-2', source,
    branch: { ...source, record_type: 'repository_branch', record_revision: 'release' } }} onPopulate={populate} />);
  await act(async () => complete(document));
  expect(populate).not.toHaveBeenCalled();
  expect(await screen.findByText('The Task finished for the previous selection. Your current fields were kept.')).toBeVisible();
});
it('submits the prepared Task with instructions and streams its activity in the same card', async () => {
  vi.mocked(api.readSetupDraft).mockResolvedValue({ ...draft, task: null });
  vi.mocked(api.prepareSetupTask).mockResolvedValue({ ...draft, task: { ...task, task_id: null, status: 'prepared' } });
  vi.mocked(api.submitSetupTask).mockResolvedValue({ task_id: task.task_id!, status: 'running' });
  vi.mocked(api.readSetupTask).mockResolvedValue({ task_id: task.task_id!, status: 'running', input_request: null, error: null, result: null });
  render(<SecuritySetupAgent {...props} current={{ connection, region: 'us-east-1', source }} onPopulate={() => true} />);
  await userEvent.click(await screen.findByText('Set up with ADP Agent'));
  await userEvent.type(await screen.findByLabelText('Instructions for ADP Agent (optional)'), 'Check the API source.');
  await userEvent.click(screen.getByRole('button', { name: 'Populate setup' }));
  await waitFor(() => expect(api.submitSetupTask).toHaveBeenCalled());
  expect(api.prepareSetupTask).toHaveBeenCalledWith('product', 'project', 'code_review', expect.objectContaining({ instructions: 'Check the API source.', values: { connection_id: 'aws', region: 'us-east-1' } }), expect.any(String));
  expect(vi.mocked(api.prepareSetupTask).mock.calls[0][3]).not.toHaveProperty('execution');
  await act(async () => update({ kind: 'event', event: { sequence: 1, type: 'task.progress', timestamp: '2026-11-24T00:00:00Z', data: { message: 'Inspecting the selected repository.' } } } as TaskUpdate));
  expect(screen.getByRole('list', { name: 'Setup activity' })).toHaveTextContent('Inspecting the selected repository.');
});

it('prefills the repository behind the selected architecture document for grounded threat-model discovery', async () => {
  const architecture = { ...source, record_type: 'document', record_id: 'repo:ARCHITECTURE.md' };
  vi.mocked(api.readSetupDraft).mockResolvedValue({ ...draft, capability: 'threat_model', selection: null, task: null });
  render(<SecuritySetupAgent {...props} capability="threat_model" options={{ ...props.options, sources: [architecture], capabilities: ['threat_model'] }}
    current={{ source: architecture, connection, region: 'us-east-1' }} onPopulate={() => true} />);
  await userEvent.click(await screen.findByText('Set up with ADP Agent'));
  await userEvent.click(screen.getByRole('button', { name: 'Populate setup' }));
  expect(api.prepareSetupTask).toHaveBeenCalledWith('product', 'project', 'threat_model', expect.objectContaining({
    selection: { repository_binding_id: 'repo-binding', repository_branch: null, environment_binding_id: 'env' },
  }), expect.any(String));
  expect(screen.queryByRole('combobox')).not.toBeInTheDocument();
  expect(screen.queryByLabelText(/^Branch/)).not.toBeInTheDocument();
});

it.each(['code_review', 'vulnerability_remediation'] as const)('uses the visible %s target even when a draft saved another target', async capability => {
  const nextConnection = { ...connection, source_connection_id: 'other-aws', record_id: 'other-aws' };
  const nextSource = { ...source, source_connection_id: 'gitlab', record_id: 'other-repo' };
  const nextOptions = [...draft.options,
    { ...draft.options[0], binding_id: 'other-repo-binding', connection_id: 'gitlab', native_id: 'other-repo' },
    { ...draft.options[1], binding_id: 'other-env', connection_id: 'other-aws', native_id: 'us-west-2' }];
  vi.mocked(api.readSetupDraft).mockResolvedValue({ ...draft, capability, options: nextOptions, task: null });
  const view = render(<SecuritySetupAgent {...props} capability={capability} current={{ connection, region: 'us-east-1', source }} onPopulate={() => true} />);
  await userEvent.click(await screen.findByText('Set up with ADP Agent'));
  view.rerender(<SecuritySetupAgent {...props} capability={capability} current={{ connection: nextConnection, region: 'us-west-2', source: nextSource,
    branch: { ...nextSource, record_type: 'repository_branch', record_revision: 'release' } }} onPopulate={() => true} />);
  await userEvent.click(screen.getByRole('button', { name: 'Populate setup' }));
  expect(api.prepareSetupTask).toHaveBeenCalledWith('product', 'project', capability, expect.objectContaining({
    selection: { repository_binding_id: 'other-repo-binding', repository_branch: 'release', environment_binding_id: 'other-env' },
    values: { connection_id: 'other-aws', region: 'us-west-2', branch: 'release' },
  }), expect.any(String));
  expect(screen.queryByRole('combobox')).not.toBeInTheDocument();
});

it.each(['missing region', 'missing repository', 'duplicate environment', 'duplicate repository'])('does not use a stale draft when the visible target has %s', async scenario => {
  vi.mocked(api.readSetupDraft).mockResolvedValue({ ...draft, task: null, options: [...draft.options,
    ...(scenario === 'duplicate environment' ? [{ ...draft.options[1], binding_id: 'duplicate-env' }] : []),
    ...(scenario === 'duplicate repository' ? [{ ...draft.options[0], binding_id: 'duplicate-repo' }] : []),
  ] });
  render(<SecuritySetupAgent {...props} current={{ connection, region: scenario === 'missing region' ? '' : 'us-east-1',
    source: scenario === 'missing repository' ? undefined : source }} onPopulate={() => true} />);
  await userEvent.click(await screen.findByText('Set up with ADP Agent'));
  expect(screen.getByRole('button', { name: 'Populate setup' })).toBeDisabled();
  expect(api.prepareSetupTask).not.toHaveBeenCalled();
});
