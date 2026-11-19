import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import PersonalKnowledge from '@/pages/Knowledge';
import { ProductSourcesPanel } from '@/components/knowledge/ProductSourcesPanel';
import { ProductStoragePanel } from '@/components/knowledge/ProductStoragePanel';
import { ProductContextSetup } from '@/components/knowledge/ProductContextSetup';
function Knowledge({ productId }: { productId?: string }) {
  return productId ? <div key={productId}><ProductContextSetup productId={productId} /><ProductSourcesPanel productId={productId} onChanged={() => {}} /><ProductStoragePanel productId={productId} onChanged={() => {}} /></div> : <PersonalKnowledge />;
}
import {
  getProductContextConfiguration, setProductContextConfiguration, listProductKnowledgeSources, listAssets,
  listProductGuides, getProductMap,
  type ProductContextConfigurationView,
} from '@/services/knowledge';
import { getContextStorage } from '@/services/contextStorage';

vi.mock('@/hooks/useAuth', () => ({ useAuth: () => ({ user: { id: 'owner', orgId: 'tenant' } }) }));
vi.mock('@/contexts/ToastContext', () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock('@/services/knowledge', () => ({
  getProductContextConfiguration: vi.fn(), setProductContextConfiguration: vi.fn(),
  listProductKnowledgeSources: vi.fn(), listAssets: vi.fn(),
  listProductGuides: vi.fn(), getProductMap: vi.fn(),
}));
vi.mock('@/services/contextStorage', () => ({ getContextStorage: vi.fn() }));

const requested: ProductContextConfigurationView['requested'] = {
  schema_version: 1, sources: [],
  capabilities: { search: true, structure: false, documentation: false, impact: false },
  engines: { search: 'search-v1', structure: 'scip-v1', documentation: 'markdown-v1' },
  refresh: { enabled: false, interval_minutes: 1440 },
  limits: { compute_seconds: 300, model_tokens: 8192, concurrency: 1 },
};

function configuration(productId: string, overrides: Partial<ProductContextConfigurationView> = {}): ProductContextConfigurationView {
  return {
    product_id: productId, revision: 0, requested, effective: requested,
    availability: { search: true, structure: true, documentation: true, impact: true },
    reasons: {}, source_availability: [], coverage: 'complete', can_configure: true, ...overrides,
  };
}

function renderKnowledge(productId?: string) {
  return render(<MemoryRouter><Knowledge productId={productId} /></MemoryRouter>);
}

describe('Product Context Setup (AC-04 / SCN-04)', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(listProductGuides).mockResolvedValue({ guides: [] });
    vi.mocked(getProductMap).mockImplementation(async productId => ({ schema_version: 1, product_id: productId,
      groups: [], components: [], edges: [], coverage: { status: 'partial', omissions: ['no_current_publications'],
        analyzed_revisions: [], source_count: 0, max_nodes: 200, truncated: false } }));
    vi.mocked(getProductContextConfiguration).mockImplementation(async productId => configuration(productId));
    vi.mocked(listProductKnowledgeSources).mockImplementation(async productId => ({ product_id: productId, items: [{
      binding_id: '11111111-1111-1111-1111-111111111111', name: 'Delivery repository',
      included: false, eligible: true, can_manage: true,
    }], after: null }));
    vi.mocked(listAssets).mockImplementation(async ({ productId }) => ({ items: productId ? [{
      id: '22222222-2222-2222-2222-222222222222', assetType: 'doc', displayName: 'Runbook', sourceRef: 'runbook',
      status: 'registered', productId,
    }, { id: '33333333-3333-3333-3333-333333333333', assetType: 'url', displayName: 'Guide', sourceRef: 'https://example.test/guide', status: 'registered', productId }] : [],
    total: 2, page: 1, pageSize: 100, hasMore: false, quota: null,
    }) as Awaited<ReturnType<typeof listAssets>>);
    vi.mocked(setProductContextConfiguration).mockImplementation(async (productId, revision, next) => configuration(productId, {
      revision: revision + 1, requested: next,
      effective: { ...next, capabilities: { ...next.capabilities, structure: next.capabilities.structure || next.capabilities.impact } },
      reasons: next.capabilities.impact && !next.capabilities.structure ? { structure: 'required_by_impact' } : {},
    }));
    vi.mocked(getContextStorage).mockImplementation(async productId => ({ product_id: productId, bucket: 'fixture',
      prefix: `products/${productId}/`, location: `s3://fixture/products/${productId}/`, revision: 1, encryption: 'shared',
      kms_key_arn: 'fixture', can_configure: false, can_upload: true, max_upload_bytes: 1024, extensions: ['.md'],
    }));
  });

  it('uses keyboard controls to select sources and save a single revision in the standalone configuration components', async () => {
    const user = userEvent.setup();
    renderKnowledge('product-one');
    const setup = await screen.findByRole('region', { name: 'Product Context Setup' });
    const repository = await within(setup).findByRole('checkbox', { name: /Delivery repository \(repository\)/ });
    repository.focus();
    await user.keyboard(' ');
    expect(repository).toBeChecked();
    expect(repository.closest('label')?.querySelector('svg[aria-hidden="true"]')).toBeInTheDocument();
    const document = within(setup).getByRole('checkbox', { name: /Runbook \(doc\)/ });
    expect(document.closest('label')?.querySelector('svg[aria-hidden="true"]')).toBeInTheDocument();
    document.focus();
    await user.keyboard(' ');
    const url = within(setup).getByRole('checkbox', { name: /Guide \(url\)/ });
    url.focus();
    await user.keyboard(' ');
    const impact = within(setup).getByRole('checkbox', { name: 'Impact analysis' });
    impact.focus();
    await user.keyboard(' ');
    expect(within(setup).getByText('(includes Architecture maps automatically)')).toBeInTheDocument();
    expect(within(setup).getByRole('checkbox', { name: 'Architecture maps' })).not.toBeChecked();
    await user.tab();
    expect(document).toBeChecked();
    expect(url).toBeChecked();
    const save = within(setup).getByRole('button', { name: 'Save Context settings' });
    save.focus();
    await user.keyboard('{Enter}');
    await waitFor(() => expect(setProductContextConfiguration).toHaveBeenCalledWith('product-one', 0, expect.objectContaining({
      sources: [
        { kind: 'binding', id: '11111111-1111-1111-1111-111111111111' },
        { kind: 'asset', id: '22222222-2222-2222-2222-222222222222' },
        { kind: 'asset', id: '33333333-3333-3333-3333-333333333333' },
      ], capabilities: expect.objectContaining({ impact: true }),
    }), expect.any(AbortSignal)));
    expect(await within(setup).findByText(/Settings saved at revision 1/)).toBeInTheDocument();
    expect(within(setup).getByRole('checkbox', { name: /Architecture maps\s*\(included for Impact analysis\)/ })).not.toBeChecked();
    expect(within(setup).queryByText(/Some requested capabilities cannot run yet/)).not.toBeInTheDocument();
    expect(screen.getByRole('region', { name: 'Product repositories' })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh sources' })).toBeEnabled());
    const previousReads = vi.mocked(listProductKnowledgeSources).mock.calls.length;
    await user.click(screen.getByRole('button', { name: 'Refresh sources' }));
    await waitFor(() => expect(listProductKnowledgeSources).toHaveBeenCalledTimes(previousReads + 1));
    expect(screen.getByRole('button', { name: 'Open storage' })).toBeEnabled();
    await user.click(screen.getByRole('button', { name: 'Open storage' }));
    expect(await screen.findByText('s3://fixture/products/product-one/')).toBeInTheDocument();
  });

  it('defaults automatic ingestion off and saves an explicit opt-in with exclusions', async () => {
    const user = userEvent.setup();
    renderKnowledge('product-one');
    const setup = await screen.findByRole('region', { name: 'Product Context Setup' });
    const toggle = await within(setup).findByRole('switch', { name: 'Automatically ingest product profile sources' });
    expect(toggle).not.toBeChecked();
    expect(setProductContextConfiguration).not.toHaveBeenCalled();
    await user.click(toggle);
    const repository = await within(setup).findByRole('checkbox', { name: /Delivery repository/ });
    expect(repository).toBeChecked();
    await user.click(repository);
    await user.click(within(setup).getByRole('button', { name: 'Save Context settings' }));
    await waitFor(() => expect(setProductContextConfiguration).toHaveBeenCalledWith('product-one', 0,
      expect.objectContaining({ profile_sources: { enabled: true, excluded_binding_ids: ['11111111-1111-1111-1111-111111111111'] } }), expect.any(AbortSignal)));
  });

  it('retains requested Impact when its Structure engine is unavailable', async () => {
    vi.mocked(getProductContextConfiguration).mockResolvedValue(configuration('product-one', {
      requested: { ...requested, capabilities: { ...requested.capabilities, impact: true } },
      effective: requested,
      availability: { search: true, structure: false, documentation: true, impact: false },
      reasons: { structure: 'engine_unavailable', impact: 'requires_structure' },
    }));
    renderKnowledge('product-one');
    const setup = await screen.findByRole('region', { name: 'Product Context Setup' });
    expect(await within(setup).findByRole('checkbox', { name: /Impact analysis/ })).toBeChecked();
    expect(within(setup).getByRole('checkbox', { name: /^Architecture maps/ })).not.toBeChecked();
    expect(within(setup).getByText('(requires Architecture maps; engine unavailable)')).toBeInTheDocument();
    expect(within(setup).getByText(/Some requested capabilities cannot run yet/)).toBeInTheDocument();
    expect(within(setup).queryByText('(includes Architecture maps automatically)')).not.toBeInTheDocument();
  });

  it('cancels a stale Product request and never carries the previous Product draft into the next view', async () => {
    let finish!: (view: ProductContextConfigurationView) => void;
    vi.mocked(getProductContextConfiguration).mockImplementation(productId => productId === 'product-one'
      ? new Promise(resolve => { finish = resolve; }) : Promise.resolve(configuration(productId)));
    const view = renderKnowledge('product-one');
    expect(within(screen.getByRole('region', { name: 'Product Context Setup' })).getByRole('status')).toHaveTextContent('Loading Context settings');
    await waitFor(() => expect(getProductContextConfiguration).toHaveBeenCalledWith('product-one', expect.any(AbortSignal)));
    const signal = vi.mocked(getProductContextConfiguration).mock.calls[0][1];
    view.rerender(<MemoryRouter><Knowledge productId="product-two" /></MemoryRouter>);
    expect(signal?.aborted).toBe(true);
    finish(configuration('product-one', { requested: { ...requested, capabilities: { ...requested.capabilities, impact: true } } }));
    const setup = await screen.findByRole('region', { name: 'Product Context Setup' });
    expect(await within(setup).findByText('Configuration revision 0')).toBeInTheDocument();
    expect(within(setup).getByRole('checkbox', { name: 'Impact analysis' })).not.toBeChecked();
    expect(getProductContextConfiguration).toHaveBeenCalledWith('product-two', expect.any(AbortSignal));
  });

  it('keeps personal Knowledge unchanged and shows partial, conflict and unavailable states separately', async () => {
    const view = renderKnowledge();
    expect(await screen.findByRole('heading', { name: 'Context' })).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Product Context Setup' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Open storage' })).not.toBeInTheDocument();
    vi.mocked(getProductContextConfiguration).mockResolvedValue(configuration('product-one', {
      coverage: 'partial', source_availability: [{ kind: 'binding', id: '11111111-1111-1111-1111-111111111111', state: 'connection_unavailable' }],
      reasons: { impact: 'requires_structure' },
    }));
    vi.mocked(setProductContextConfiguration).mockRejectedValueOnce({ status: 409 });
    view.rerender(<MemoryRouter><Knowledge productId="product-one" /></MemoryRouter>);
    const setup = await screen.findByRole('region', { name: 'Product Context Setup' });
    expect(await within(setup).findByText(/Partial coverage/)).toBeInTheDocument();
    expect(within(setup).getByText(/connection unavailable/)).toBeInTheDocument();
    await userEvent.click(within(setup).getByRole('button', { name: 'Save Context settings' }));
    expect(await within(setup).findByRole('alert')).toHaveTextContent('Settings changed elsewhere');
    expect(within(setup).getByRole('button', { name: 'Save Context settings' })).toBeDisabled();
    vi.mocked(getProductContextConfiguration).mockRejectedValueOnce({ status: 503 });
    await userEvent.click(within(setup).getByRole('button', { name: 'Reload settings' }));
    expect(await within(setup).findByRole('alert')).toHaveTextContent('Settings unavailable');
  });
});
