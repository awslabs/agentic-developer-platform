import { beforeEach, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import ProductReleaseAgent from '@/pages/products/ProductReleaseAgent';
import { ProductAgents } from '@/pages/products/ProductLifecycle';
import { getLatestReleaseTask, getProduct, getSharedProductProfile, runReleaseAgent, saveReleaseAgentSetup } from '@/services/products';

vi.mock('@/components/TaskEventStream', () => ({ TaskEventStream: ({ taskId }: { taskId: string }) => <div>Task progress {taskId}</div> }));

vi.mock('@/services/products', async importOriginal => ({ ...await importOriginal<typeof import('@/services/products')>(),
  getProduct: vi.fn(), getSharedProductProfile: vi.fn(), getLatestReleaseTask: vi.fn(),
  saveReleaseAgentSetup: vi.fn(), runReleaseAgent: vi.fn(),
}));

const original = { revision: 2, configuration: { basic: { repositories: [] } } };
const shared = { can_edit: true, resources: [{ id: 'repo', kind: 'repository', label: 'Example API' }],
  environments: [{ id: 'staging', name: 'Staging' }],
  delivery: { pipelines: [{ id: 'deploy', name: 'Deploy staging', purpose: 'deployment', environment_id: 'staging', repository_id: 'repo' }] } };

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(getProduct).mockResolvedValue(original as never);
  vi.mocked(getSharedProductProfile).mockResolvedValue(shared as never);
  vi.mocked(getLatestReleaseTask).mockResolvedValue({ latest: null });
});

it('submits the saved setup and links the latest scheduled or manual Task', async () => {
  const user = userEvent.setup();
  const configured = { ...original, configuration: { release_agent_setup: {
    target_environment_id: 'staging', pipeline_id: 'deploy', critical_checks: [], schedule: '02:30', timezone: 'UTC',
    schedule_enabled: true, source_branch: null, allow_repair: false, max_repair_attempts: 2,
  } } };
  const task = { task_id: 'tsk_10000000-0000-4000-8000-000000000001', status_url: '/v1/tasks/tsk_10000000-0000-4000-8000-000000000001', scheduled: false };
  vi.mocked(getProduct).mockResolvedValue(configured as never);
  vi.mocked(runReleaseAgent).mockResolvedValue(task);
  const view = render(<ProductReleaseAgent productId="product" projectId="project" isOwner />);
  expect(await screen.findByText(/Next release:/)).toHaveTextContent('(UTC)');
  await user.click(screen.getByRole('button', { name: 'Run now' }));
  await waitFor(() => expect(runReleaseAgent).toHaveBeenCalledWith('product', 'project', 2));
  expect(await screen.findByRole('link', { name: `Latest Task ${task.task_id}` })).toHaveAttribute('href', `#release-task-${task.task_id}`);
  expect(screen.getByText(`Task progress ${task.task_id}`)).toBeVisible();
  view.unmount();
  vi.mocked(getLatestReleaseTask).mockResolvedValue({ latest: { ...task, scheduled: true } });
  render(<ProductReleaseAgent productId="product" projectId="project" isOwner />);
  expect(await screen.findByRole('link', { name: `Latest Task ${task.task_id}` })).toBeVisible();
});

it('saves only release-specific choices and reloads the same Product configuration without dispatch', async () => {
  const user = userEvent.setup();
  vi.mocked(saveReleaseAgentSetup).mockResolvedValue({ ...original, revision: 3, configuration: {
    ...original.configuration, release_agent_setup: {
      target_environment_id: 'staging', pipeline_id: 'deploy', critical_checks: ['smoke'], schedule: null, timezone: null,
      schedule_enabled: false, source_branch: null, allow_repair: false, max_repair_attempts: 2,
    },
  } } as never);
  const view = render(<ProductReleaseAgent productId="product" projectId="project" isOwner />);
  await user.selectOptions(await screen.findByLabelText('Target environment'), 'staging');
  await user.selectOptions(screen.getByLabelText('Deployment pipeline'), 'deploy');
  expect(screen.getByText('Inherited repository: Example API')).toBeVisible();
  await user.type(screen.getByLabelText('Critical checks (one per line)'), 'smoke');
  await user.click(screen.getByRole('button', { name: 'Save Release Agent setup' }));
  await waitFor(() => expect(saveReleaseAgentSetup).toHaveBeenCalledWith('product', 'project', 2,
    original.configuration, expect.objectContaining({ target_environment_id: 'staging', pipeline_id: 'deploy', critical_checks: ['smoke'] })));
  expect(await screen.findByText('Release Agent setup saved. No Task was started.')).toBeVisible();
  view.unmount();
  vi.mocked(getProduct).mockResolvedValue({ ...original, configuration: {
    ...original.configuration, release_agent_setup: { target_environment_id: 'staging', pipeline_id: 'deploy', critical_checks: ['smoke'] },
  } } as never);
  render(<ProductReleaseAgent productId="product" projectId="project" isOwner />);
  expect(await screen.findByLabelText('Target environment')).toHaveValue('staging');
  expect(screen.getByLabelText('Deployment pipeline')).toHaveValue('deploy');
  expect(screen.getByLabelText('Critical checks (one per line)')).toHaveValue('smoke');
  expect(saveReleaseAgentSetup).toHaveBeenCalledTimes(1);
});

it('retains a stale target rather than choosing a different environment', async () => {
  vi.mocked(getProduct).mockResolvedValue({ ...original, configuration: { release_agent_setup: { target_environment_id: 'removed', pipeline_id: 'deploy' } } } as never);
  render(<ProductReleaseAgent productId="product" projectId="project" isOwner />);
  expect(await screen.findByText(/saved target is no longer/)).toBeVisible();
  expect(screen.getByLabelText('Target environment')).toHaveValue('removed');
  expect(screen.getByRole('button', { name: 'Run now' })).toBeDisabled();
});

it('explains missing access when schedule activation is refused', async () => {
  const user = userEvent.setup();
  vi.mocked(saveReleaseAgentSetup).mockRejectedValue({ status: 422 });
  render(<ProductReleaseAgent productId="product" projectId="project" isOwner />);
  await user.selectOptions(await screen.findByLabelText('Target environment'), 'staging');
  await user.selectOptions(screen.getByLabelText('Deployment pipeline'), 'deploy');
  await user.type(screen.getByLabelText('Nightly release time'), '02:30');
  await user.type(screen.getByLabelText('Schedule timezone'), 'UTC');
  await user.click(screen.getByLabelText('Enable nightly releases'));
  await user.click(screen.getByRole('button', { name: 'Save Release Agent setup' }));
  expect(await screen.findByText(/Missing setup or target access/)).toBeVisible();
  expect(runReleaseAgent).not.toHaveBeenCalled();
});

it('does not offer mutation to a read-only member', async () => {
  render(<ProductReleaseAgent productId="product" projectId="project" isOwner={false} />);
  expect(await screen.findByRole('button', { name: 'Save Release Agent setup' })).toBeDisabled();
  expect(screen.getByRole('button', { name: 'Run now' })).toBeDisabled();
  expect(screen.getByLabelText('Enable nightly releases')).toBeDisabled();
  expect(saveReleaseAgentSetup).not.toHaveBeenCalled();
  expect(runReleaseAgent).not.toHaveBeenCalled();
});

it('shows one Release Agent in Product Agents without dispatching on navigation', async () => {
  render(<MemoryRouter><ProductAgents productId="product" projectId="project" isOwner /></MemoryRouter>);
  expect(await screen.findByRole('region', { name: 'Release Agent setup' })).toBeVisible();
  expect(screen.getAllByRole('heading', { name: 'Release Agent' })).toHaveLength(1);
  expect(saveReleaseAgentSetup).not.toHaveBeenCalled();
});
