import { useCallback, useEffect, useRef, useState } from 'react';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { Modal } from '@/components/ui/Modal';
import { sourceLabel as sourceName } from './sourceLabel';
import { AddAssetDialog } from './AddAssetDialog';
import {
  listAssets, listProductKnowledgeSources, getProductContextConfiguration,
  setProductContextConfiguration, includeProductKnowledgeSource, reindexAsset, deleteAsset, indexProductSource, getProductIndexRequest, updateKnowledgeRefresh,
  type ProductKnowledgeSource, type ProductContextConfigurationView, type ProductIndexReceipt,
} from '@/services/knowledge';
import type { KnowledgeAsset } from '@/types';

const indexing = new Set(['registered', 'queued', 'indexing']);
const successful = new Set(['indexed', 'complete', 'completed']);

function message(error: unknown) {
  const detail = (error as { detail?: string | { message?: string } })?.detail;
  return typeof detail === 'string' ? detail : detail?.message || (error instanceof Error ? error.message : 'Could not update sources. Please refresh and try again.');
}
function status(asset: KnowledgeAsset) {
  if (successful.has(asset.status)) return 'Indexed';
  return ({ registered: 'Queued', queued: 'Queued', indexing: 'Indexing', partial: 'Partially indexed', failed: 'Failed' } as Record<string, string>)[asset.status] || asset.status;
}
function date(value?: string | null) {
  if (!value || Number.isNaN(new Date(value).getTime())) return 'Not yet indexed';
  return new Date(value).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

/** Product Knowledge is a source inventory. Source configuration stays behind one disclosure. */
export function ProductKnowledge({ productId }: { productId: string }) {
  const [assets, setAssets] = useState<KnowledgeAsset[]>([]);
  const [sources, setSources] = useState<ProductKnowledgeSource[]>([]);
  const [configuration, setConfiguration] = useState<ProductContextConfigurationView | null>(null);
  const [pages, setPages] = useState(1);
  const [more, setMore] = useState(false);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [profileError, setProfileError] = useState('');
  const [busy, setBusy] = useState(false);
  const [add, setAdd] = useState(false);
  const [indexRequests, setIndexRequests] = useState<Record<string, ProductIndexReceipt>>({});
  const indexRequestsRef = useRef<Record<string, ProductIndexReceipt>>({});
  const indexKeys = useRef<Record<string, string>>({});
  const [selected, setSelected] = useState<string | null>(null);
  const currentProduct = useRef(productId);
  currentProduct.current = productId;
  useEffect(() => {
    indexRequestsRef.current = {}; indexKeys.current = {}; setIndexRequests({});
  }, [productId]);
  const alive = useRef(true);
  const version = useRef(0);
  const saving = useRef(false);
  const currentAsset = assets.find(asset => asset.id === selected);

  const load = useCallback(async () => {
    const attempt = ++version.current;
    const current = () => alive.current && attempt === version.current;
    setLoading(true);
    const [inventory, profile, settings, operations] = await Promise.allSettled([
      (async () => {
        const items: KnowledgeAsset[] = [];
        let result;
        for (let page = 1; page <= pages; page++) {
          result = await listAssets({ scope: 'product', productId, page, pageSize: 20 });
          items.push(...result.items);
          if (!result.hasMore || !current()) break;
        }
        return { items: [...new Map(items.map(asset => [asset.id, asset])).values()], more: !!result?.hasMore, total: result?.total ?? 0 };
      })(),
      (async () => {
        const items: ProductKnowledgeSource[] = [];
        let after: string | undefined;
        do {
          const result = await listProductKnowledgeSources(productId, after);
          items.push(...result.items);
          after = result.after || undefined;
        } while (after && current());
        return items;
      })(),
      getProductContextConfiguration(productId),
      Promise.all(Object.entries(indexRequestsRef.current).map(async ([assetId, receipt]) => [assetId,
        ['queued', 'running'].includes(receipt.state) ? await getProductIndexRequest(productId, receipt.operation_id) : receipt] as const)),
    ]);
    if (!current()) return;
    if (inventory.status === 'fulfilled') {
      setAssets(inventory.value.items); setMore(inventory.value.more); setTotal(inventory.value.total); setError('');
    } else { setAssets([]); setMore(false); setTotal(0); setError(message(inventory.reason)); }
    setSources(profile.status === 'fulfilled' ? profile.value : []);
    setConfiguration(settings.status === 'fulfilled' ? settings.value : null);
    setProfileError(profile.status === 'rejected' || settings.status === 'rejected' ? 'Automatic ingestion settings are unavailable. Refresh to retry.' : '');
    if (operations.status === 'fulfilled') {
      indexRequestsRef.current = Object.fromEntries(operations.value);
      setIndexRequests(indexRequestsRef.current);
    } else setError('Indexing progress could not be checked. Refresh to try again.');
    setLoading(false);
  }, [productId, pages]);

  const invalidate = useCallback(() => { version.current++; }, []);

  useEffect(() => {
    alive.current = true;
    void load();
    const timer = window.setInterval(() => { if (!document.hidden && !saving.current) void load(); }, 15000);
    return () => { alive.current = false; invalidate(); window.clearInterval(timer); };
  }, [load, invalidate]);

  async function mutate(work: () => Promise<unknown>) {
    if (saving.current) return;
    saving.current = true; setBusy(true); setError('');
    // A response started before a write must not restore an obsolete switch or inventory.
    version.current++;
    try {
      await work();
      if (alive.current) await load();
    } catch (failure) {
      if (alive.current) {
        setError((failure as { status?: number }).status === 409
          ? (typeof (failure as { detail?: unknown }).detail === 'string' ? message(failure) : 'This source or its settings changed. Refresh before trying again.') : message(failure));
      }
    } finally { saving.current = false; if (alive.current) { setBusy(false); setLoading(false); } }
  }

  async function saveProfile(enabled: boolean, excluded: string[]) {
    if (!configuration?.can_configure) throw new Error('You cannot change automatic ingestion settings.');
    return setProductContextConfiguration(productId, configuration.revision, {
      ...configuration.requested, profile_sources: { enabled, excluded_binding_ids: excluded },
    });
  }
  async function reindex(asset: KnowledgeAsset) {
    if (!configuration) throw new Error('Indexing settings are unavailable. Refresh to try again.');
    const enriched = configuration.effective.capabilities.documentation || configuration.effective.capabilities.structure;
    if (!enriched || asset.assetType !== 'repo') {
      const result = await reindexAsset(asset.id);
      if (alive.current && currentProduct.current === productId) {
        delete indexRequestsRef.current[asset.id];
        setIndexRequests({ ...indexRequestsRef.current });
      }
      return result;
    }
    const current = indexRequestsRef.current[asset.id];
    if (current && ['queued', 'running'].includes(current.state)) return;
    const requestKey = `${asset.id}:${configuration.revision}`;
    const key = indexKeys.current[requestKey] ??= crypto.randomUUID();
    const receipt = await indexProductSource(productId, asset.id, configuration.revision, key);
    if (!alive.current || currentProduct.current !== productId) return;
    indexRequestsRef.current = { ...indexRequestsRef.current, [asset.id]: receipt };
    setIndexRequests(indexRequestsRef.current);
    delete indexKeys.current[requestKey];
  }
  const automatic = configuration?.requested.profile_sources?.enabled ?? false;
  const exclusions = configuration?.requested.profile_sources?.excluded_binding_ids ?? [];
  const editable = !!configuration?.can_configure && !busy && !loading && !profileError;
  const profileFor = (asset: KnowledgeAsset) => sources.find(source => source.asset_id === asset.id);
  const selectedProfile = currentAsset ? profileFor(currentAsset) : undefined;
  const reconnect = (source: ProductKnowledgeSource) => mutate(() => includeProductKnowledgeSource(productId, source.binding_id, source.source_ref!, source.keep_updated ?? false));

  return <div className="space-y-5">
    <header className="flex flex-wrap items-center justify-between gap-3">
      <div>
        <h2 className="text-xl font-semibold text-gray-900 dark:text-white">Knowledge</h2>
        <p className="mt-1 text-sm text-gray-600 dark:text-gray-400">Sources available to your product’s team and agents.</p>
      </div>
      <div className="flex gap-2">
        <Button variant="secondary" disabled={loading || busy} onClick={() => void load()}>Refresh</Button>
        <Button onClick={() => setAdd(true)}>Add source</Button>
      </div>
    </header>

    <div className="flex flex-wrap items-center justify-between gap-3 text-sm">
      <label className="flex items-center gap-2 text-gray-800 dark:text-gray-200">
        <input type="checkbox" role="switch" checked={automatic} disabled={!editable}
          onChange={event => void mutate(() => saveProfile(event.target.checked, exclusions))} />
        Automatically ingest profile sources
      </label>
      <span className="text-gray-500 dark:text-gray-400">{automatic ? 'Daily updates enabled' : 'Automatic ingestion off'}</span>
    </div>
    {profileError && <p role="alert" className="text-sm text-amber-700 dark:text-amber-300">{profileError}</p>}
    {error && <p role="alert" className="text-sm text-red-700 dark:text-red-300">{error}</p>}

    <Card padding="none" className="overflow-hidden">
      <div className="overflow-x-auto">
        <table className="block w-full text-left text-sm sm:table" aria-label="Knowledge sources">
          <thead className="hidden sm:table-header-group border-b border-gray-200 bg-gray-50 text-gray-600 dark:border-gray-700 dark:bg-gray-800 dark:text-gray-300">
            <tr><th scope="col" className="px-5 py-3 font-medium">Source</th><th scope="col" className="px-5 py-3 font-medium">Indexing status</th><th scope="col" className="px-5 py-3 font-medium">Last indexed</th></tr>
          </thead>
          <tbody className="block sm:table-row-group divide-y divide-gray-100 dark:divide-gray-700">
            {assets.map(asset => {
              const profile = profileFor(asset);
              const name = sourceName(asset.displayName || asset.sourceRef, asset.assetType);
              const indexedAt = asset.lastIndexedAt;
              const operation = indexRequests[asset.id];
              const operationStatus = operation ? ({ queued: 'Queued', running: 'Indexing', failed: 'Indexing failed', partial: 'Partially indexed' } as Record<string, string>)[operation.state] : undefined;
              return <tr key={asset.id} className="grid grid-cols-[auto_minmax(0,1fr)] sm:table-row">
                <td className="col-span-2 min-w-0 px-5 py-4 sm:max-w-xs">
                  <button className="block max-w-full truncate text-left font-medium text-gray-900 underline-offset-4 hover:underline focus-visible:underline dark:text-white" title={asset.displayName || asset.sourceRef} onClick={() => setSelected(asset.id)}>{name}</button>
                  <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">{profile?.provider === 'gitlab' ? 'GitLab repository' : profile?.provider === 'github' || asset.sourceRef.startsWith('https://github.com/') ? 'GitHub repository' : asset.assetType === 'doc' ? 'Document' : asset.assetType === 'url' ? 'Website' : 'Repository'}</p>
                </td>
                <td className="px-5 pb-4 sm:py-4">
                  <Badge variant={profile?.needs_reconnect ? 'warning' : operationStatus ? (operation?.state === 'failed' ? 'danger' : 'info') : successful.has(asset.status) ? 'success' : asset.status === 'failed' ? 'danger' : asset.status === 'partial' ? 'warning' : 'info'}>{profile?.needs_reconnect ? 'Connection needs attention' : operationStatus || status(asset)}</Badge>
                  {profile?.needs_reconnect && <p className="mt-1 text-xs text-gray-500">Open the source to reconnect. The last successful index date is retained.</p>}
                </td>
                <td className="px-5 pb-4 text-gray-600 dark:text-gray-300 sm:whitespace-nowrap sm:py-4"><span className="block text-xs text-gray-500 sm:hidden">Last indexed</span>{indexedAt ? <time dateTime={indexedAt}>{date(indexedAt)}</time> : successful.has(asset.status) ? 'Date unavailable' : 'Not yet indexed'}</td>
              </tr>;
            })}
          </tbody>
        </table>
      </div>
      {loading && <p role="status" className="px-5 py-4 text-sm text-gray-500">Updating sources…</p>}
      {!loading && !error && !assets.length && <p className="px-5 py-8 text-center text-sm text-gray-500">No sources yet. Add a source or enable automatic profile ingestion.</p>}
      <div className="flex items-center justify-between border-t border-gray-200 px-5 py-3 text-sm text-gray-500 dark:border-gray-700">
        <span>{total} source{total === 1 ? '' : 's'}</span>
        {more && <Button variant="ghost" size="sm" disabled={loading || busy} onClick={() => setPages(value => value + 1)}>Load more</Button>}
      </div>
    </Card>

    <details className="text-sm text-gray-700 dark:text-gray-300">
      <summary className="w-fit cursor-pointer font-medium">Choose profile sources</summary>
      <p className="mt-3 text-gray-500">Choose which connected sources to index. Turning automatic ingestion off keeps existing knowledge.</p>
      <ul className="mt-3 space-y-3">
        {sources.map(source => <li key={source.binding_id} className="flex flex-wrap items-center justify-between gap-2">
          <label className="flex min-w-0 items-center gap-2">
            <input type="checkbox" checked={automatic && source.eligible && !exclusions.includes(source.binding_id)} disabled={!editable || !automatic || !source.eligible}
              aria-label={`Automatically ingest ${sourceName(source.name || 'Saved source')}`}
              onChange={event => void mutate(() => saveProfile(automatic, event.target.checked ? exclusions.filter(id => id !== source.binding_id) : [...new Set([...exclusions, source.binding_id])] ))} />
            <span className="break-all">{sourceName(source.name || 'Saved source')}</span>
          </label>
          {source.included && source.needs_reconnect && source.can_manage && <Button size="sm" variant="secondary" disabled={busy || loading || !source.source_ref} onClick={() => void reconnect(source)}>Reconnect source</Button>}
          {!source.eligible ? <span className="text-xs text-amber-700 dark:text-amber-300">{source.error || 'Source unavailable'}</span>
            : !source.included && !automatic && <Button size="sm" variant="secondary" disabled={busy || !source.source_ref} onClick={() => void mutate(() => includeProductKnowledgeSource(productId, source.binding_id, source.source_ref!, false))}>Add source</Button>}
        </li>)}
        {!sources.length && <li>No connected profile sources available.</li>}
      </ul>
    </details>

    <Modal isOpen={!!currentAsset} onClose={() => setSelected(null)} title={currentAsset ? sourceName(currentAsset.displayName || currentAsset.sourceRef, currentAsset.assetType) : 'Source'}>
      {currentAsset && <div className="space-y-4">
        <p className="break-all text-sm text-gray-600 dark:text-gray-400">{currentAsset.sourceRef}</p>
        <dl className="space-y-2 text-sm"><div><dt className="text-gray-500">Indexing status</dt><dd>{status(currentAsset)}</dd></div><div><dt className="text-gray-500">Last indexed</dt><dd>{currentAsset.lastIndexedAt ? date(currentAsset.lastIndexedAt) : successful.has(currentAsset.status) ? 'Date unavailable' : 'Not yet indexed'}</dd></div></dl>
        {(currentAsset.lastError || profileFor(currentAsset)?.error) && <p role="alert" className="text-sm text-red-700 dark:text-red-300">{currentAsset.lastError || profileFor(currentAsset)?.error}</p>}
        {error && <p role="alert" className="text-sm text-red-700 dark:text-red-300">{error}</p>}
        {currentAsset.canManage && <div className="flex flex-wrap gap-2">
          {selectedProfile?.needs_reconnect && selectedProfile.can_manage && <Button variant="secondary" disabled={busy || loading || !selectedProfile.source_ref} onClick={() => void reconnect(selectedProfile)}>Reconnect source</Button>}
          {selectedProfile && !selectedProfile.profile_managed && selectedProfile.keep_updated === false && selectedProfile.revision &&
            (configuration?.effective.capabilities.documentation || configuration?.effective.capabilities.structure) &&
            <Button variant="secondary" disabled={busy || loading || !!selectedProfile.needs_reconnect}
              onClick={() => void mutate(() => updateKnowledgeRefresh(currentAsset.id, true, selectedProfile.revision!))}>Enable source updates</Button>}
          <Button variant="secondary" disabled={busy || loading || !configuration || !!selectedProfile?.needs_reconnect || indexing.has(currentAsset.status) || ['queued', 'running'].includes(indexRequests[currentAsset.id]?.state)} onClick={() => void mutate(() => reindex(currentAsset))}>Reindex</Button>
          <Button variant="danger" disabled={busy || loading || !!profileError} onClick={() => void mutate(async () => {
            const profile = profileFor(currentAsset);
            if (profile?.profile_managed && automatic && !exclusions.includes(profile.binding_id)) await saveProfile(automatic, [...exclusions, profile.binding_id]);
            await deleteAsset(currentAsset.id);
            if (alive.current) setSelected(null);
          })}>Remove source</Button>
        </div>}
      </div>}
    </Modal>
    <AddAssetDialog isOpen={add} onClose={() => setAdd(false)} onAssetAdded={() => void load()} scope="product" productId={productId} />
  </div>;
}
