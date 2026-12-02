import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import Knowledge from '@/pages/Knowledge';
import * as api from '@/services/knowledge';
import { getContextStorage } from '@/services/contextStorage';
vi.mock('@/services/contextStorage', () => ({ getContextStorage: vi.fn() }));
import type { KnowledgeAsset } from '@/types';
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => ({ user: { id: 'owner', orgId: 'tenant' } }) }));
vi.mock('@/contexts/ToastContext', () => ({ useToast: () => ({ error: vi.fn(), success: vi.fn() }) }));
vi.mock('@/services/knowledge', () => ({ listAssets: vi.fn(), listProductKnowledgeSources: vi.fn(), getProductContextConfiguration: vi.fn(), setProductContextConfiguration: vi.fn(), deleteAsset: vi.fn(), reindexAsset: vi.fn(), indexProductSource: vi.fn(), getProductIndexRequest: vi.fn(), includeProductKnowledgeSource: vi.fn() }));
const requested: api.ProductContextConfiguration = {
  schema_version: 1, profile_sources: { enabled: false, excluded_binding_ids: ['excluded'] }, sources: [{ kind: 'binding', id: 'kept' }],
  capabilities: { search: true, structure: true, documentation: true, impact: false },
  engines: { search: 'search-v1', structure: 'scip-v1', documentation: 'markdown-v1' },
  refresh: { enabled: true, interval_minutes: 1440 }, limits: { compute_seconds: 120, model_tokens: 2048, concurrency: 2 },
};
const config: api.ProductContextConfigurationView = { product_id: 'coach', revision: 4, requested, effective: requested, availability: { search: true, structure: true, documentation: true, impact: false }, reasons: {}, source_availability: [], coverage: 'complete', can_configure: true };
const asset: KnowledgeAsset = { id: 'repo', assetType: 'repo', sourceRef: 'https://gitlab.example/coach', displayName: 'tenant-a/product-b/coach', productId: 'coach', projectId: null, tenantId: 'tenant', ownerSub: null, tags: {}, metadata: {}, canManage: true, status: 'complete', lastError: null, retryCount: 0, registeredBy: 'owner', createdAt: '2026-11-01T00:00:00Z', updatedAt: '2026-11-16T23:00:00Z', lastIndexedAt: '2026-11-16T21:31:59Z' };
const listing = { items: [asset], total: 1, page: 1, pageSize: 20, hasMore: false, quota: null };
describe('simple Product Knowledge inventory', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(api.listAssets).mockResolvedValue(listing);
    vi.mocked(api.listProductKnowledgeSources).mockResolvedValue({ product_id: 'coach', items: [{ binding_id: 'binding', name: asset.displayName!, eligible: true, included: true, can_manage: true, asset_id: asset.id, provider: 'gitlab', profile_managed: true, last_refreshed_at: asset.lastIndexedAt }], after: null });
    vi.mocked(api.getProductContextConfiguration).mockResolvedValue(config);
    vi.mocked(api.setProductContextConfiguration).mockResolvedValue(config);
  });
  it('shows each source once, with real indexing time and only the three requested columns', async () => {
    render(<Knowledge productId="coach" />);
    const table = screen.getByRole('table', { name: 'Knowledge sources' });
    expect(await within(table).findByRole('button', { name: 'coach' })).toBeInTheDocument();
    expect(within(table).getAllByRole('row')).toHaveLength(2);
    expect(within(table).getAllByRole('columnheader').map(el => el.textContent)).toEqual(['Source', 'Indexing status', 'Last indexed']);
    expect(table.querySelector('time')).toHaveAttribute('datetime', asset.lastIndexedAt);
    expect(screen.queryByText('Product Context Setup')).not.toBeInTheDocument();
    expect(screen.queryByRole('searchbox')).not.toBeInTheDocument();
    expect(screen.queryByText('Explore Product architecture')).not.toBeInTheDocument();
    expect(screen.getByText('Choose profile sources').closest('details')).not.toHaveAttribute('open');
  });
  it('does not present updatedAt as an indexing date when no successful run is known', async () => {
    vi.mocked(api.listAssets).mockResolvedValue({ ...listing, items: [{ ...asset, lastIndexedAt: null }] });
    render(<Knowledge productId="coach" />);
    expect(await screen.findByText('Date unavailable')).toBeInTheDocument();
    expect(screen.getByRole('table').querySelector('time')).toBeNull();
  });
  it('offers document upload under Add source without storage configuration clutter', async () => {
    vi.mocked(getContextStorage).mockResolvedValue({ can_upload: true, can_configure: true, location: 'private-location', kms_key_arn: 'private-key', encryption: 'shared', extensions: ['.md'], max_upload_bytes: 1000000 } as Awaited<ReturnType<typeof getContextStorage>>);
    render(<Knowledge productId="coach" />);
    await userEvent.click(screen.getByRole('button', { name: 'Add source' }));
    await userEvent.click(screen.getByRole('button', { name: 'Upload document' }));
    expect(await screen.findByLabelText('Document')).toBeInTheDocument();
    expect(screen.queryByText('Product location')).not.toBeInTheDocument();
    expect(screen.queryByText('Current encryption key')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Save encryption' })).not.toBeInTheDocument();
    expect(getContextStorage).toHaveBeenCalledWith('coach', expect.any(AbortSignal));
  });
  it('hides source management when the server denies it', async () => {
    vi.mocked(api.listAssets).mockResolvedValue({ ...listing, items: [{ ...asset, canManage: false }] });
    render(<Knowledge productId="coach" />);
    await userEvent.click(await within(screen.getByRole('table')).findByText('coach'));
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).queryByRole('button', { name: 'Remove source' })).not.toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: 'Reindex' })).not.toBeInTheDocument();
  });
  it('preserves prior success while a refresh has failed', async () => {
    vi.mocked(api.listAssets).mockResolvedValue({ ...listing, items: [{ ...asset, status: 'failed' }] });
    render(<Knowledge productId="coach" />);
    expect(await screen.findByText('Failed')).toBeInTheDocument();
    expect(screen.getByRole('table').querySelector('time')).toHaveAttribute('datetime', asset.lastIndexedAt);
  });
  it('changes only profile ingestion and preserves unrelated configuration and exclusions', async () => {
    render(<Knowledge productId="coach" />);
    await waitFor(() => expect(screen.getByRole('switch')).toBeEnabled());
    await userEvent.click(screen.getByRole('switch'));
    expect(api.setProductContextConfiguration).toHaveBeenCalledWith('coach', 4, { ...requested, profile_sources: { ...requested.profile_sources, enabled: true } });
  });
  it('keeps sources visible if settings fail, with mutations disabled', async () => {
    vi.mocked(api.getProductContextConfiguration).mockRejectedValue(new Error('unavailable'));
    render(<Knowledge productId="coach" />);
    expect(await within(screen.getByRole('table')).findByText('coach')).toBeInTheDocument();
    expect(screen.getByRole('switch')).toBeDisabled();
    expect(screen.getByRole('alert')).toHaveTextContent('settings are unavailable');
  });
  it('ignores an old Product response and clears source details when switching Products', async () => {
    let resolve!: (result: typeof listing) => void;
    vi.mocked(api.listAssets).mockImplementationOnce(() => new Promise(done => { resolve = done; }));
    const view = render(<Knowledge productId="old" />);
    vi.mocked(api.listAssets).mockResolvedValue({ ...listing, items: [{ ...asset, displayName: 'Current source' }] });
    view.rerender(<Knowledge productId="current" />);
    await screen.findByText('Current source');
    await act(async () => resolve(listing));
    expect(within(screen.getByRole('table')).queryByText('coach')).not.toBeInTheDocument();
  });
  it('allows reconnecting a source while preserving its refresh preference', async () => {
    vi.mocked(api.listProductKnowledgeSources).mockResolvedValue({ product_id: 'coach', after: null, items: [{ binding_id: 'binding', eligible: true, included: true, can_manage: true, asset_id: asset.id, source_ref: asset.sourceRef, needs_reconnect: true, keep_updated: true }] });
    render(<Knowledge productId="coach" />);
    expect(await within(screen.getByRole('table')).findByText('Connection needs attention')).toBeVisible();
    expect(within(screen.getByRole('table')).getByText(/last successful index date is retained/)).toBeVisible();
    await userEvent.click(await within(screen.getByRole('table')).findByText('coach'));
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByRole('button', { name: 'Reindex' })).toBeDisabled();
    await userEvent.click(within(dialog).getByRole('button', { name: 'Reconnect source' }));
    await waitFor(() => expect(api.includeProductKnowledgeSource).toHaveBeenCalledWith('coach', 'binding', asset.sourceRef, true));
  });
  it('excludes a managed source before removing it so automatic ingestion cannot recreate it', async () => {
    vi.mocked(api.getProductContextConfiguration).mockResolvedValue({ ...config, requested: { ...requested, profile_sources: { enabled: true, excluded_binding_ids: [] } } });
    render(<Knowledge productId="coach" />);
    await userEvent.click(await within(screen.getByRole('table')).findByText('coach'));
    await userEvent.click(screen.getByRole('button', { name: 'Remove source' }));
    await waitFor(() => expect(api.deleteAsset).toHaveBeenCalledWith('repo'));
    expect(api.setProductContextConfiguration).toHaveBeenCalledWith('coach', 4, expect.objectContaining({ profile_sources: { enabled: true, excluded_binding_ids: ['binding'] } }));
    expect(vi.mocked(api.setProductContextConfiguration).mock.invocationCallOrder[0]).toBeLessThan(vi.mocked(api.deleteAsset).mock.invocationCallOrder[0]);
  });
});

it('queues configured guides through versioned indexing and displays the native operation state', async () => {
  vi.mocked(api.listAssets).mockResolvedValue(listing);
  vi.mocked(api.getProductContextConfiguration).mockResolvedValue(config);
  vi.mocked(api.listProductKnowledgeSources).mockResolvedValue({ product_id: 'coach', items: [], after: null });
  const receipt = { operation_id: 'index-operation', configuration_revision: 4, state: 'queued' };
  vi.mocked(api.indexProductSource).mockResolvedValue(receipt);
  vi.mocked(api.getProductIndexRequest).mockResolvedValue(receipt);
  render(<Knowledge productId="coach" />);
  await userEvent.click(await within(screen.getByRole('table')).findByRole('button', { name: 'coach' }));
  await userEvent.click(screen.getByRole('button', { name: 'Reindex' }));
  await waitFor(() => expect(api.indexProductSource).toHaveBeenCalledWith('coach', 'repo', 4, expect.any(String)));
  expect(api.reindexAsset).not.toHaveBeenCalled();
  expect(await within(screen.getByRole('table')).findByText('Queued')).toBeVisible();
  expect(screen.getByRole('table').querySelector('time')).toHaveAttribute('datetime', asset.lastIndexedAt);
  expect(screen.getByRole('button', { name: 'Reindex' })).toBeDisabled();
});
