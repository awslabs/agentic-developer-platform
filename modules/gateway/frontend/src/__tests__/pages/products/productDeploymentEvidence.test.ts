import { beforeEach, expect, it, vi } from 'vitest';
import { loadProductDeploymentEvidence } from '@/pages/products/productDeploymentEvidence';
import { getInsightEvents } from '@/services/insightsEvents';
import { listSourceBindings, type SharedProductProfile } from '@/services/products';
vi.mock('@/services/insightsEvents', () => ({ getInsightEvents: vi.fn() }));
vi.mock('@/services/products', async original => ({ ...await original<typeof import('@/services/products')>(), listSourceBindings: vi.fn() }));
beforeEach(() => vi.resetAllMocks());
it('matches admitted evidence by connection, provider, repository and mapped environment across projects', async () => {
  const profile = { resources: [{ id: 'web', kind: 'repository', provider: 'github', native_id: '42', bindings: [{ id: 'wb', project_id: 'web-project' }] }, { id: 'api', kind: 'repository', provider: 'gitlab', native_id: '42', bindings: [{ id: 'ab', project_id: 'api-project' }] }],
    delivery: { pipelines: ['web', 'api'].map(id => ({ id, repository_id: id, purpose: 'deployment', environment_source_id: id })),
      environment_sources: ['web', 'api'].map(id => ({ id, name: 'live' })) } } as unknown as SharedProductProfile;
  vi.mocked(listSourceBindings).mockImplementation(async (_, project) => ({ items: [{ id: project === 'web-project' ? 'wb' : 'ab', project_id: project, status: 'healthy', selection: { kind: 'repository', provider: project === 'web-project' ? 'github' : 'gitlab', native_id: '42', namespace: 'team', connection_ref: { kind: 'credential', id: project } } }] }));
  vi.mocked(getInsightEvents).mockImplementation(async (_, project) => ({ items: [
    { id: project, stage: 'admitted', source_system: project === 'web-project' ? 'github' : 'gitlab', source_scope: '42', source_connection_id: project, environment: 'live', event_type: 'deployment_attempt', event_time: '2026-01-01T10:00:00Z', status: 'success' },
    { id: 'wrong-connection', stage: 'admitted', source_system: 'github', source_scope: '42', source_connection_id: 'other', environment: 'live', event_type: 'deployment_attempt', event_time: '2026-01-02T10:00:00Z' },
    { id: 'unadmitted', stage: 'stored', source_system: 'github', source_scope: '42', source_connection_id: project, environment: 'live', event_type: 'deployment_attempt', event_time: '2026-01-03T10:00:00Z' },
  ], next_cursor: null } as never));
  const result = await loadProductDeploymentEvidence('product', profile);
  expect(result.rows.web?.id).toBe('web-project');
  expect(result.rows.api?.id).toBe('api-project');
  expect(result.limited).toBe(false);
});
