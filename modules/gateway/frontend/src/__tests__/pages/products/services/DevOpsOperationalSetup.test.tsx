import { beforeEach, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import DevOpsOperationalSetup from '@/pages/products/services/DevOpsOperationalSetup';
import { listOwnerGrants, type OwnerGrant } from '@/services/l5OwnerConsent';
import { saveDevOpsConfiguration, type DevOpsBinding, type DevOpsConfiguration, type Versioned } from '@/services/l5Services';

vi.mock('@/services/l5OwnerConsent', async original => ({ ...await original<typeof import('@/services/l5OwnerConsent')>(), listOwnerGrants: vi.fn() }));
vi.mock('@/services/l5Services', async original => ({ ...await original<typeof import('@/services/l5Services')>(), saveDevOpsConfiguration: vi.fn() }));
vi.mock('@/pages/products/services/OperationalReviewCard', () => ({ default: ({ enabled, authorized, onEnable, onAuthorize }: {
  enabled: boolean; authorized: boolean; onEnable: () => void; onAuthorize: () => void;
}) => <div>{enabled ? authorized ? 'Ready to schedule' : <button onClick={onAuthorize}>Authorize review</button>
  : <button onClick={onEnable}>Enable reviews</button>}</div> }));

const scope = { tenant_id: 'tenant', product_id: 'product', project_id: 'project', owner_id: 'owner', relationship_revision: '1' };
const config = (enabled = true) => ({ value: {
  scope, configuration_id: 'configuration', revision: 2, hash: 'current-hash',
  settings: { enabled: true, capabilities: enabled ? ['investigation', 'release_readiness', 'prevention'] : ['investigation', 'release_readiness'], devops: {
    trigger_policies: [], code_review: { mode: 'gitlab_merge_request' },
    ...(enabled ? { operational_review: { mode: 'read_only', schedule_mode: 'bounded_once' } } : {}),
  } },
}, etag: '"current-hash"' }) as unknown as Versioned<DevOpsConfiguration>;
const binding = { binding_id: 'binding', generation: 3 } as DevOpsBinding;
const grant = () => ({ ...scope, service_id: 'l5-devops-worker', active: true, revoked_at: null,
  expires_at: new Date(Date.now() + 60_000).toISOString(), operations: ['credential:session'], capabilities: ['prevention'],
  execution_scope: { ...scope, service_id: 'l5-devops-worker', configuration_id: 'configuration',
    configuration_revision: 2, configuration_hash: 'current-hash', created_by: 'owner', binding_id: 'binding',
    binding_generation: 3, operations: ['credential:session'], capabilities: ['prevention'] },
}) as OwnerGrant;
const saved = vi.fn();
const access = vi.fn();
const props = () => ({ productId: 'product', projectId: 'project', configuration: config(), binding,
  refreshKey: 0, onSaved: saved, onManageAccess: access });

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(listOwnerGrants).mockResolvedValue({ items: [] });
  vi.mocked(saveDevOpsConfiguration).mockResolvedValue(config());
  saved.mockResolvedValue(undefined);
});

it('adds the review capability without discarding the existing investigation and code review setup', async () => {
  render(<DevOpsOperationalSetup {...props()} configuration={config(false)} />);
  await userEvent.click(screen.getByRole('button', { name: 'Enable reviews' }));
  await waitFor(() => expect(saved).toHaveBeenCalledOnce());
  expect(saveDevOpsConfiguration).toHaveBeenCalledWith('product', 'project', {
    capabilities: ['investigation', 'release_readiness', 'prevention'],
    devops: { trigger_policies: [], code_review: { mode: 'gitlab_merge_request' },
      operational_review: { mode: 'read_only', schedule_mode: 'bounded_once' } },
  }, '"current-hash"');
});

it.each(['current', 'old revision', 'other binding', 'expired', 'revoked', 'control only'])(
  'checks current run consent before showing an authorized schedule (%s)', async condition => {
    const selected = grant();
    if (condition === 'old revision') selected.execution_scope!.configuration_revision = 1;
    if (condition === 'other binding') selected.execution_scope!.binding_id = 'another-binding';
    if (condition === 'expired') selected.expires_at = new Date(Date.now() - 1000).toISOString();
    if (condition === 'revoked') selected.revoked_at = new Date().toISOString();
    if (condition === 'control only') selected.execution_scope!.purpose = 'devops_setup';
    vi.mocked(listOwnerGrants).mockResolvedValue({ items: [selected] });
    render(<DevOpsOperationalSetup {...props()} />);
    await waitFor(() => expect(listOwnerGrants).toHaveBeenCalledWith('product', 'project', 'devops'));
    if (condition === 'current') await screen.findByText('Ready to schedule');
    else {
      await userEvent.click(screen.getByRole('button', { name: 'Authorize review' }));
      expect(access).toHaveBeenCalledOnce();
      expect(screen.queryByText('Ready to schedule')).not.toBeInTheDocument();
    }
  },
);
